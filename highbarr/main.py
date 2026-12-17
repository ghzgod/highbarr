"""FastAPI app: JSON API for the UI, the feeds Radarr and Sonarr read, and the static page."""
import json
import logging
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import __version__, auth, notify, sources
from .arr import Arr, ArrError
from .config import CONFIG_DIR, new_key, valid_folder
from .db import DB
from .engine import Engine, NeedsConfirm
from .jobs import Jobs, setup_logging

STATIC = Path(__file__).parent.parent / "static"
OPEN = ("/login", "/api/auth/login", "/api/auth/status", "/api/auth/setup", "/favicon.ico", "/oauth.html")
MAX_UPLOAD = 200 * 1024 * 1024
PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip", "cf-connecting-ip")
BASE_RE = re.compile(r"(/[A-Za-z0-9._~-]+)+")
SECRET_QS = re.compile(r"(?i)([?&](?:apikey|key)=)[^&\s\"]*")


class HideKeys(logging.Filter):
    """Keeps ?key= and ?apikey= values out of the uvicorn access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(SECRET_QS.sub(r"\1redacted", a) if isinstance(a, str) else a for a in record.args)
        return True


def secure_request(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"


def create_app(config_dir: Path | None = None, transports: dict | None = None, start_jobs: bool = True) -> FastAPI:
    cfg = Path(config_dir or CONFIG_DIR)
    cfg.mkdir(parents=True, exist_ok=True)
    setup_logging(cfg)
    db = DB(cfg / "highbarr.db")
    eng = Engine(db, transports)
    jobs = Jobs(eng, cfg)

    @asynccontextmanager
    async def life(app):
        if start_jobs:
            jobs.start()
        yield
        await jobs.stop()

    app = FastAPI(title="Highbarr", version=__version__, lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.eng, app.state.jobs, app.state.db = eng, jobs, db

    # ---------- auth ----------
    throttle = auth.Throttle()

    def setup_required() -> bool:
        return not eng.s["password_hash"] and eng.s["auth_method"] != "external"

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else ""

    def is_local(request: Request) -> bool:
        # a proxy or tunnel on the LAN makes internet clients look local, so any proxy header means not local
        return not any(h in request.headers for h in PROXY_HEADERS) and auth.local_ip(client_ip(request))

    def url_base() -> str:
        b = (eng.s.get("url_base") or "").rstrip("/")
        return b if BASE_RE.fullmatch(b) else ""

    def start_session(request: Request, days: int, body: dict | None = None) -> JSONResponse:
        r = JSONResponse(body or {"ok": True})
        r.set_cookie("highbarr_session", auth.new_session(db, days), max_age=days * 86400, httponly=True, samesite="lax", secure=secure_request(request))
        return r

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path, s = request.url.path, eng.s
        if path in OPEN or path.startswith("/feed/") or s["auth_method"] == "external":
            return await call_next(request)
        if not s["password_hash"]:
            if path.startswith("/api"):
                return JSONResponse({"setup_required": True}, status_code=401)
            return await call_next(request)
        ip = client_ip(request)
        if s["auth_required"] == "local_disabled" and is_local(request):
            return await call_next(request)
        st = db.get("settings", {})
        key = request.headers.get("x-api-key") or request.query_params.get("apikey")
        if path.startswith("/api") and key and auth.same(key, st["api_key"]):
            return await call_next(request)
        if auth.valid_session(db, request.cookies.get("highbarr_session")):
            return await call_next(request)
        if s["auth_method"] == "basic":
            c = auth.basic_creds(request.headers.get("authorization", ""))
            if c:
                if throttle.locked(ip):
                    return JSONResponse({"error": "Too many failed sign-ins. Try again in a minute."}, status_code=429, headers={"Retry-After": "60"})
                user_ok, pw_ok = auth.same(c[0], s["username"]), auth.check_pw(c[1], s["password_hash"])  # always both, no username timing oracle
                if user_ok and pw_ok:
                    throttle.ok(ip)
                    return await call_next(request)
                throttle.fail(ip)
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Highbarr"'})
        if path.startswith("/api"):
            return JSONResponse({"error": "Not signed in"}, status_code=401)
        return RedirectResponse(url_base() + "/login")

    @app.middleware("http")
    async def csrf(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.url.path.startswith("/api/"):
            h = request.headers
            if h.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"error": "Cross-site request blocked"}, status_code=403)
            origin = h.get("origin")
            if origin is not None:
                hosts = {x.strip().lower() for x in (h.get("host", ""), *h.get("x-forwarded-host", "").split(",")) if x.strip()}
                if urlsplit(origin).netloc.lower() not in hosts:
                    return JSONResponse({"error": "Cross-origin request blocked"}, status_code=403)
            if not (h.get("x-api-key") or request.query_params.get("apikey")):
                ct = h.get("content-type", "").lower()
                if not (ct.startswith("application/json") or (request.url.path == "/api/backups/restore" and ct.startswith("multipart/form-data"))):
                    return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
        return await call_next(request)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        r = await call_next(request)
        r.headers["X-Frame-Options"] = "DENY"
        r.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "same-origin"
        return r

    @app.exception_handler(ArrError)
    async def arr_err(request, exc):
        eng.event("err", "Arr", str(exc))
        return JSONResponse({"error": str(exc)}, status_code=502)

    @app.exception_handler(KeyError)
    async def key_err(request, exc):
        return JSONResponse({"error": "Title not found. Check the lists first."}, status_code=404)

    # ---------- pages ----------
    def index() -> HTMLResponse:
        html = (STATIC / "index.html").read_text()
        return HTMLResponse(html.replace("__HB_BASE__", url_base()))

    @app.get("/oauth.html")
    async def oauth_page():
        return FileResponse(STATIC / "oauth.html")

    @app.get("/")
    @app.get("/login")
    @app.get("/profiles")
    @app.get("/rejected")
    @app.get("/history")
    @app.get("/list/{slug}")
    @app.get("/settings/{page}")
    @app.get("/system/{page}")
    async def page():
        return index()

    @app.get("/api/auth/status")
    async def auth_status():
        return {"setup_required": setup_required(), "auth_method": eng.s["auth_method"]}

    @app.post("/api/auth/setup")
    async def auth_setup(request: Request):
        b = await request.json()
        if eng.s["password_hash"]:
            raise HTTPException(403, "Authentication is already set up")
        method, req = b.get("auth_method"), b.get("auth_required")
        user, pw = str(b.get("username") or "").strip(), str(b.get("password") or "")
        if method not in ("forms", "basic") or req not in ("enabled", "local_disabled"):
            raise HTTPException(400, "Choose an authentication method")
        if not user:
            raise HTTPException(400, "Enter a new username")
        if not pw:
            raise HTTPException(400, "Enter a new password")
        if pw != b.get("password_confirmation"):
            raise HTTPException(400, "Passwords do not match")
        eng.save_settings({"auth_method": method, "auth_required": req, "username": user, "password_hash": auth.hash_pw(pw)})
        db.x("DELETE FROM sessions")
        return start_session(request, 1)

    @app.post("/api/auth/login")
    async def login(request: Request):
        b = await request.json()
        s, ip = eng.s, client_ip(request)
        if not s["password_hash"]:
            return JSONResponse({"setup_required": True}, status_code=401)
        if throttle.locked(ip):
            return JSONResponse({"error": "Too many failed sign-ins. Try again in a minute."}, status_code=429, headers={"Retry-After": "60"})
        user_ok, pw_ok = auth.same(b.get("username"), s["username"]), auth.check_pw(str(b.get("password") or ""), s["password_hash"])
        if user_ok and pw_ok:
            throttle.ok(ip)
            return start_session(request, 30 if b.get("remember") else 1)
        throttle.fail(ip)
        return JSONResponse({"error": "Incorrect username or password"}, status_code=401)

    @app.post("/api/auth/logout")
    async def logout(request: Request):
        db.x("DELETE FROM sessions WHERE token=?", (request.cookies.get("highbarr_session"),))
        r = JSONResponse({"ok": True})
        r.delete_cookie("highbarr_session")
        return r

    # ---------- feeds ----------
    @app.get("/feed/{slug}")
    async def feed(slug: str, request: Request, key: str = ""):
        if not auth.same(key, db.get("settings", {})["feed_key"]):
            raise HTTPException(401, "Wrong key")
        row = db.one("SELECT * FROM lists WHERE slug=?", (slug,))
        if not row:
            raise HTTPException(404, "No such list")
        out = []
        for uid, m in eng.titles.items():
            if row["uid"] in m["lists"] and eng.vd.get((row["uid"], uid), ("w",))[0] == "c":
                if row["app"] == "radarr":
                    out.append({"id": m["tid"], "title": m["t"], **({"imdb_id": m["imdbId"]} if m["imdbId"] else {})})
                else:
                    out.append({"tvdbId": m["tid"], "title": m["t"]})
        ua = request.headers.get("user-agent", "").lower()
        if "radarr" in ua or "sonarr" in ua:
            db.x("UPDATE lists SET last_read=?, last_read_n=? WHERE uid=?", (time.time(), len(out), row["uid"]))
        return JSONResponse(out)

    # ---------- state ----------
    @app.get("/api/state")
    async def state():
        return {**eng.state(), "config_dir": str(cfg), "mode": "Docker" if Path("/.dockerenv").exists() else "Native"}

    def whole(v, what: str, floor: int = 1) -> int:
        try:
            if isinstance(v, bool):
                raise TypeError
            return max(floor, int(v))
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(400, f"{what} must be a whole number") from None

    @app.post("/api/settings")
    async def settings(request: Request):
        p = await request.json()
        if not isinstance(p, dict):
            raise HTTPException(400, "Settings must be a JSON object")
        cur = db.get("settings", {})
        p.pop("password_hash", None)
        pw_changed = False
        if "password" in p:
            pw = p.pop("password")
            if pw and not isinstance(pw, str):
                raise HTTPException(400, "Password must be text")
            if pw:
                p["password_hash"] = auth.hash_pw(pw)
                pw_changed = True
        if "backup_folder" in p and not valid_folder(p["backup_folder"]):
            raise HTTPException(400, "Backup folder must be a single folder name")
        if "auth_method" in p and p["auth_method"] not in ("forms", "basic", "external"):
            raise HTTPException(400, "Unknown authentication method")
        if "auth_required" in p and p["auth_required"] not in ("enabled", "local_disabled"):
            raise HTTPException(400, "Unknown authentication requirement")
        if "proxy" in p and not isinstance(p["proxy"], dict):
            raise HTTPException(400, "Proxy settings must be an object")
        if "feed_key" in p and not (isinstance(p["feed_key"], str) and p["feed_key"].strip()):
            raise HTTPException(400, "Feed key cannot be empty")
        if "url_base" in p:
            ub = p["url_base"]
            ub = ub.rstrip("/") if isinstance(ub, str) else None
            if ub is None or (ub and not BASE_RE.fullmatch(ub)):
                raise HTTPException(400, "URL base must be empty or look like /highbarr")
            p["url_base"] = ub
        if "backup_folder" in p and (p["backup_folder"].lower() == "logs" or (cfg / p["backup_folder"]).is_file()):
            raise HTTPException(400, "That backup folder name is taken")
        for k in ("check_hours", "confidence", "stop_wait_days", "backup_interval", "backup_retention"):
            if k in p:
                p[k] = whole(p[k], k)
        if "weights" in p:
            if not isinstance(p["weights"], dict):
                raise HTTPException(400, "Weights must be an object")
            p["weights"] = {k: whole(v, "weights", 0) for k, v in p["weights"].items()}
        if "proxy" in p and not p["proxy"].get("password") and not p["proxy"].get("clear_password"):
            p["proxy"].pop("password", None)
        if p.pop("regenerate_api_key", False):
            p["api_key"] = new_key()
        if p.pop("regenerate_feed_key", False):
            p["feed_key"] = new_key()
        old_dir = jobs.backup_dir
        eng.save_settings(p)
        if jobs.backup_dir != old_dir:
            for f in old_dir.glob("highbarr_backup_*.zip"):
                if not (jobs.backup_dir / f.name).exists():
                    shutil.move(str(f), str(jobs.backup_dir / f.name))
        if "feed_key" in p and p["feed_key"] != cur.get("feed_key"):
            eng.event("warn", "Settings", "Feed key changed. Turn filtering off and on again for each list so Radarr and Sonarr get the new link.")
        if pw_changed:
            db.x("DELETE FROM sessions")
            return start_session(request, 1, eng.state()["settings"])
        return eng.state()["settings"]

    @app.post("/api/customs")
    async def customs(request: Request):
        cur = db.get("settings", {})
        cur["customs"] = await request.json()
        db.put("settings", cur)
        return {"ok": True}

    @app.post("/api/connections/test")
    async def conn_test(request: Request):
        b = await request.json()
        if b.get("app") not in ("radarr", "sonarr"):
            raise HTTPException(400, "Unknown app")

        def norm(u) -> str:
            return str(u or "").strip().rstrip("/")

        url = norm(b.get("url")) or norm(eng.s[f"{b['app']}_url"])
        key = b.get("key") or (eng.s[f"{b['app']}_key"] if url == norm(eng.s[f"{b['app']}_url"]) else "")
        if not key:
            raise HTTPException(400, "API Key is required")
        a = Arr(b["app"], url, key, transports.get(b["app"]) if transports else None)
        st = await a.status()
        return {"ok": True, "version": st.get("version"), "lists": len(await a.lists())}

    # ---------- titles ----------
    @app.post("/api/title/{uid}/{action}")
    async def title_action(uid: int, action: str):
        if action == "allow":
            await eng.allow(uid)
        elif action == "block":
            await eng.block(uid)
        elif action == "recheck":
            await eng.recheck([uid])
        else:
            raise HTTPException(404)
        return {"ok": True}

    @app.post("/api/titles/remove")
    async def remove_titles(request: Request):
        b = await request.json()
        ids = [int(i) for i in b.get("ids") or []]
        if not ids:
            raise HTTPException(400, "Select titles first")
        files, excl = bool(b.get("delete_files")), bool(b.get("exclude", True))
        done, gone, errs = 0, 0, []
        for i in ids:
            try:
                if await eng.remove_from_library(i, files, excl):
                    done += 1
                else:
                    gone += 1
            except (ValueError, ArrError) as e:
                errs.append(str(e))
        return {"ok": not errs, "n": done, "gone": gone, "errors": errs}

    @app.post("/api/titles/in-library")
    async def in_library(request: Request):
        b = await request.json()
        ids = [int(i) for i in b.get("ids") or []]
        try:
            return {"present": await eng.verify_library(ids)}
        except ArrError as e:
            raise HTTPException(502, str(e))

    @app.post("/api/titles/bulk")
    async def bulk(request: Request):
        b = await request.json()
        ids = [int(i) for i in b["ids"]]
        if b["action"] == "recheck":
            await eng.recheck(ids)
        else:
            for i in ids:
                await (eng.allow(i) if b["action"] == "allow" else eng.block(i))
        return {"ok": True, "n": len(ids)}

    @app.get("/api/title/{uid}/history")
    async def title_hist(uid: int):
        return [{"e": r["e"], "ts": r["ts"], "rule": r["rule"], "list": r["list_uid"]} for r in db.q("SELECT * FROM history WHERE uid=? ORDER BY id DESC LIMIT 30", (uid,))]

    @app.get("/api/history")
    async def history(filter: str = "all", page: int = 0, size: int = 20):
        w, a = "", ()
        if filter != "all":
            w, a = ("WHERE e IN ('b','x')", ()) if filter == "b" else ("WHERE e=?", (filter,))
        total = db.one(f"SELECT COUNT(*) c FROM history {w}", a)["c"]
        rows = db.q(f"SELECT * FROM history {w} ORDER BY id DESC LIMIT ? OFFSET ?", (*a, size, page * size))
        return {"total": total, "rows": [dict(r) for r in rows]}

    # ---------- lists ----------
    @app.post("/api/check")
    async def check(request: Request):
        await _bg(jobs.run, "Check Lists")
        return {"ok": True}

    async def _bg(fn, *a):
        import asyncio
        asyncio.create_task(fn(*a))

    @app.post("/api/lists/pick")
    async def pick(request: Request):
        b = await request.json()
        ids = [int(i) for i in b["ids"]]
        if any(not eng.rl_body("radarr" if i > 0 else "sonarr", abs(i)) for i in ids):
            await eng.refresh_meta("radarr")
            await eng.refresh_meta("sonarr")
        await eng.enable_reading(ids)
        added = eng.pick(ids, b.get("bar") or "Default")
        await eng.refresh_meta("radarr")
        await eng.refresh_meta("sonarr")
        if added:
            await _bg(jobs.run, "Check Lists")
        return {"ok": True, "added": added}

    @app.post("/api/lists/{uid}/bar")
    async def list_bar(uid: int, request: Request):
        b = await request.json()
        if b["bar"] not in eng.bars:
            raise HTTPException(400, "No such rating profile")
        eng.set_bar(uid, b["bar"])
        return {"ok": True}

    @app.post("/api/lists/{uid}/remove")
    async def list_remove(uid: int):
        row = eng.row(uid)
        if row and row["hb_id"]:
            raise HTTPException(409, "Give this list back to Radarr or Sonarr first")
        eng.unpick(uid)
        return {"ok": True}

    @app.post("/api/lists/handover")
    async def handover(request: Request):
        b = await request.json()
        try:
            await eng.handover([int(i) for i in b["ids"]], bool(b.get("confirm")))
        except NeedsConfirm as e:
            return JSONResponse({"confirm": str(e)}, status_code=409)
        return {"ok": True}

    @app.post("/api/lists/giveback")
    async def giveback(request: Request):
        await eng.giveback([int(i) for i in (await request.json())["ids"]])
        return {"ok": True}

    @app.get("/api/schema")
    async def schema():
        out = {}
        for app_name in ("radarr", "sonarr"):
            a = eng.arr(app_name)
            if not a.configured:
                continue
            try:
                out[app_name] = [{"implementation": s["implementation"], "name": s["implementationName"], "listType": s.get("listType"),
                                  "fields": [{"name": f["name"], "label": f.get("label", f["name"]), "type": f.get("type", "textbox"), "value": f.get("value"),
                                              "hidden": f.get("hidden"), "advanced": f.get("advanced"), "help": f.get("helpText", ""),
                                              "options": [{"value": o.get("value"), "name": o.get("name") or str(o.get("value"))} for o in f.get("selectOptions", [])]}
                                             for f in s.get("fields", [])]} for s in await a.schema()]
            except ArrError:
                pass
        return out

    LIST_KEYS = {"radarr": ("monitor", "minimumAvailability", "searchOnAdd"), "sonarr": ("shouldMonitor", "searchForMissingEpisodes")}

    def _tag_labels(b) -> list[str]:
        t = b.get("tags") or []
        t = t.split(",") if isinstance(t, str) else t
        return [x.strip() for x in t if str(x).strip()]

    async def _extra(b) -> dict:
        extra = {"qualityProfileId": b.get("qualityProfileId"), "rootFolderPath": b.get("rootFolderPath")}
        extra.update({k: b[k] for k in LIST_KEYS[b["app"]] if k in b})
        labels = _tag_labels(b)
        if labels:
            extra["tags"] = await eng.arr(b["app"]).tag_ids(labels)
        return extra

    @app.get("/api/lists/options")
    async def list_options():
        out = {}
        for app_name in ("radarr", "sonarr"):
            a = eng.arr(app_name)
            if a.configured:
                try:
                    out[app_name] = {"rootFolders": await a.root_folders()}
                except ArrError:
                    out[app_name] = {"rootFolders": []}
        return out

    @app.post("/api/lists/add")
    async def add_list(request: Request):
        b = await request.json()
        created = await eng.add_and_filter(b["app"], b["implementation"], b["name"], b.get("fields", {}), await _extra(b), b.get("bar") or "Default")
        await _bg(jobs.run, "Check Lists")
        return created

    @app.post("/api/lists/test")
    async def test_list(request: Request):
        b = await request.json()
        if b.get("app") not in ("radarr", "sonarr") or not eng.arr(b["app"]).configured:
            raise HTTPException(400, "Connect that app first")
        if b.get("kind"):
            cfg = {"url": b.get("url", ""), "kind": b["kind"], "mapping": {k: (b.get("mapping") or {}).get(k, "") for k in ("path", "id", "title", "year")}}
            try:
                return {"ok": True, "message": await sources.test_source(eng.s["proxy"], b["app"], cfg)}
            except ValueError as e:
                return {"ok": False, "messages": [str(e)]}
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                hint = " The site may block automated readers." if code in (401, 403, 429) else ""
                return {"ok": False, "messages": [f"The URL answered {code} {e.response.reason_phrase}.{hint}"]}
            except Exception as e:
                return {"ok": False, "messages": [f"The URL did not load: {type(e).__name__}"]}
        body = await eng.list_body(b["app"], b["implementation"], b.get("name") or "Test", b.get("fields", {}), await _extra(b))
        msgs = await eng.arr(b["app"]).test_list(body)
        return {"ok": not msgs, "messages": msgs}

    @app.post("/api/lists/oauth/start")
    async def oauth_start(request: Request):
        b = await request.json()
        body = await eng.list_body(b["app"], b["implementation"], b.get("name") or "Test", b.get("fields", {}), {})
        return await eng.arr(b["app"]).list_action("startOAuth", body, {"callbackUrl": b["callbackUrl"]})

    @app.post("/api/lists/oauth/token")
    async def oauth_token(request: Request):
        b = await request.json()
        body = await eng.list_body(b["app"], b["implementation"], b.get("name") or "Test", b.get("fields", {}), {})
        return await eng.arr(b["app"]).list_action("getOAuthToken", body, b.get("queryParams") or {})

    @app.post("/api/sources/add")
    async def add_source(request: Request):
        b = await request.json()
        if b.get("app") not in ("radarr", "sonarr") or not eng.arr(b["app"]).configured:
            raise HTTPException(400, "Connect that app first")
        if not (b.get("name") or "").strip():
            raise HTTPException(400, "Give the list a name")
        cfg = {"url": b.get("url", ""), "kind": b.get("kind", "auto"), "mapping": {k: (b.get("mapping") or {}).get(k, "") for k in ("path", "id", "title", "year")},
               "qualityProfileId": b.get("qualityProfileId"), "rootFolderPath": b.get("rootFolderPath", "")}
        cfg.update({k: b[k] for k in LIST_KEYS[b["app"]] if k in b})
        labels = _tag_labels(b)
        if labels:
            cfg["tags"] = await eng.arr(b["app"]).tag_ids(labels)
        try:
            uid = await eng.add_source(b["app"], b["name"].strip(), cfg, b.get("bar") or "Default")
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        await _bg(jobs.run, "Check Lists")
        return {"ok": True, "uid": uid}

    # ---------- bars ----------
    def clean_bar(b: dict) -> dict:
        out = {"min": float(b.get("min", 5)), "votes": int(b.get("votes", 0))}
        for k in ("year", "runtime", "rt"):
            if b.get(k):
                out[k] = int(b[k])
        for k in ("never", "nevertitle", "allowg", "cert"):
            v = [x.strip() for x in b.get(k, []) if str(x).strip()]
            if v:
                out[k] = v
        if b.get("lang"):
            out["lang"] = str(b["lang"])
        if b.get("shows"):
            out["shows"] = 1
        return out

    @app.post("/api/bars")
    async def save_bar(request: Request):
        b = await request.json()
        name, old = (b.get("name") or "").strip(), b.get("old")
        if not name:
            raise HTTPException(400, "A rating profile needs a name")
        if name != old and name in eng.bars:
            raise HTTPException(409, "A rating profile with that name exists")
        body = json.dumps(clean_bar(b))
        if old and old in eng.bars:
            db.x("UPDATE bars SET name=?, body=? WHERE name=?", (name, body, old))
            db.x("UPDATE lists SET bar=? WHERE bar=?", (name, old))
        else:
            db.x("INSERT INTO bars(name,body,pos) VALUES(?,?,?)", (name, body, len(eng.bars)))
        eng.reload()
        eng.evaluate("bar")
        return {"ok": True}

    @app.delete("/api/bars/{name:path}")
    async def del_bar(name: str):
        if db.one("SELECT 1 FROM lists WHERE bar=?", (name,)):
            raise HTTPException(409, "A list uses this rating profile. Pick another rating profile for it first.")
        db.x("DELETE FROM bars WHERE name=?", (name,))
        eng.reload()
        return {"ok": True}

    # ---------- exclusions ----------
    @app.get("/api/exclusions")
    async def exclusions(page: int = 0, size: int = 10):
        you = {r["uid"] for r in db.q("SELECT uid FROM overrides WHERE action='block'")}
        allx = [{"app": a, "id": x["id"], "title": x["title"], "year": x["year"], "ext": x["ext"], "you": (x["ext"] if a == "radarr" else -x["ext"]) in you}
                for a in ("radarr", "sonarr") for x in eng.excl[a]]
        allx.sort(key=lambda x: (not x["you"], -x["id"]))
        return {"total": len(allx), "rows": allx[page * size:(page + 1) * size], "counts": {a: len(v) for a, v in eng.excl.items()}}

    @app.delete("/api/exclusions/{app_name}/{xid}")
    async def del_excl(app_name: str, xid: int):
        await eng.remove_exclusion(app_name, xid)
        return {"ok": True}

    # ---------- system ----------
    @app.get("/api/tasks")
    async def tasks():
        return jobs.tasks()

    @app.post("/api/tasks/{name}/run")
    async def run_task(name: str):
        if name not in jobs.defs:
            raise HTTPException(404)
        await _bg(jobs.run, name)
        return {"ok": True}

    @app.get("/api/health")
    async def health():
        await jobs.t_health()
        return {"health": eng.health()}

    @app.get("/api/events")
    async def events(level: str = "all"):
        w = "" if level == "all" else "WHERE level=?"
        rows = db.q(f"SELECT * FROM events {w} ORDER BY id DESC LIMIT 200", (level,) if w else ())
        return [dict(r) for r in rows]

    @app.get("/api/backups")
    async def backups():
        return jobs.list_backups()

    @app.post("/api/backups")
    async def backup_now():
        import asyncio
        name = await asyncio.to_thread(jobs.make_backup, "Manual")
        eng.event("info", "Backup", f"Backup written: {name}")
        return {"name": name}

    @app.get("/api/backups/{name}")
    async def backup_get(name: str):
        if not re.fullmatch(r"highbarr_backup_[\w.]+\.zip", name) or not (jobs.backup_dir / name).exists():
            raise HTTPException(404)
        return FileResponse(jobs.backup_dir / name, filename=name)

    @app.delete("/api/backups/{name}")
    async def backup_del(name: str):
        if not re.fullmatch(r"highbarr_backup_[\w.]+\.zip", name):
            raise HTTPException(404)
        (jobs.backup_dir / name).unlink(missing_ok=True)
        db.x("DELETE FROM backups WHERE name=?", (name,))
        return {"ok": True}

    @app.post("/api/backups/restore")
    async def restore(file: UploadFile = File(...)):
        data = await file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "Backup is larger than 200 MB")
        try:
            r = await jobs.restore(data)
            resp = JSONResponse(r)
            resp.delete_cookie("highbarr_session")
            return resp
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/logs")
    async def logs():
        return jobs.log_files()

    @app.get("/api/logs/{name}")
    async def log_get(name: str):
        if not re.fullmatch(r"highbarr(\.\d+)?\.txt", name) or not (cfg / "logs" / name).exists():
            raise HTTPException(404)
        return FileResponse(cfg / "logs" / name, filename=name, media_type="text/plain")

    # ---------- notifications ----------
    def _stored_cfg(nid, kind) -> dict:
        r = db.one("SELECT kind,config FROM notifications WHERE id=?", (nid,)) if nid else None
        return json.loads(r["config"]) if r and r["kind"] == kind else {}

    def _merge_secrets(kind: str, cfg: dict, nid) -> dict:
        old = _stored_cfg(nid, kind)
        out = {k: v for k, v in cfg.items() if not k.startswith("has_")}
        for f in notify.secret_fields(kind):
            if not out.get(f) and old.get(f):
                out[f] = old[f]
        return out

    @app.get("/api/notifications")
    async def notes():
        out = []
        for r in db.q("SELECT * FROM notifications"):
            c = json.loads(r["config"])
            for f in notify.secret_fields(r["kind"]):
                if c.get(f):
                    c[f], c["has_" + f] = "", True
            out.append({"id": r["id"], "kind": r["kind"], "name": r["name"], "config": c, "on_held": r["on_held"], "on_cleared": r["on_cleared"], "weekly": r["weekly"]})
        return out

    @app.post("/api/notifications")
    async def note_save(request: Request):
        b = await request.json()
        cfg = _merge_secrets(b["kind"], b.get("config", {}), b.get("id"))
        args = (b["kind"], b.get("name") or b["kind"], json.dumps(cfg), int(bool(b.get("on_held"))), int(bool(b.get("on_cleared"))), int(bool(b.get("weekly"))))
        if b.get("id"):
            db.x("UPDATE notifications SET kind=?,name=?,config=?,on_held=?,on_cleared=?,weekly=? WHERE id=?", (*args, b["id"]))
        else:
            db.x("INSERT INTO notifications(kind,name,config,on_held,on_cleared,weekly) VALUES(?,?,?,?,?,?)", args)
        return {"ok": True}

    @app.delete("/api/notifications/{nid}")
    async def note_del(nid: int):
        db.x("DELETE FROM notifications WHERE id=?", (nid,))
        return {"ok": True}

    @app.post("/api/notifications/test")
    async def note_test(request: Request):
        b = await request.json()
        cfg = _merge_secrets(b["kind"], b.get("config", {}), b.get("id"))
        try:
            await notify.send(b["kind"], cfg, "Highbarr test", "This is a test message from Highbarr.", eng.s["proxy"])
        except Exception as e:
            return JSONResponse({"error": notify.redact(f"{type(e).__name__}: {e}", b["kind"], cfg)}, status_code=502)
        return {"ok": True}

    return app


def get_app() -> FastAPI:
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, HideKeys) for f in lg.filters):
        lg.addFilter(HideKeys())
    return create_app()



"""Reads lists, scores titles, decides verdicts, and acts on Radarr and Sonarr."""
import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime

from . import __version__, notify, ratings, sources
from .arr import Arr, ArrError, auto_key, is_custom, list_status, list_url, make_highbarr_list
from .config import DEFAULTS, env_defaults, new_key
from .db import DB
from .net import polite_get
from .score import STARTER_BARS, allowed_reason, bar_desc, score, verdict

log = logging.getLogger("highbarr")

NATIVE_BASE = 1_000_000   # list uids at or above this (by magnitude) are Highbarr-native sources, not Radarr or Sonarr lists
_DATE_FORMATS = {"MMM D YYYY": "%b {d}, %Y", "D MMM YYYY": "{d} %b %Y", "MM/DD/YYYY": "%m/%d/%Y", "YYYY-MM-DD": "%Y-%m-%d"}


def fmt_date(iso: str, style: str | None = None) -> str:
    """Format an ISO date (YYYY-MM-DD) the way the date_format setting asks, for example Nov 30, 2020."""
    try:
        d = datetime.strptime(iso[:10], "%Y-%m-%d")
    except ValueError:
        return iso
    return d.strftime(_DATE_FORMATS.get(style or "", _DATE_FORMATS["MMM D YYYY"])).replace("{d}", str(d.day))


STMAP = {"released": "r", "inCinemas": "c", "announced": "a", "tba": "a", "deleted": "r", "continuing": "r", "ended": "r", "upcoming": "a"}
SERIES_TTL = 3 * 86400


class NeedsConfirm(Exception):
    pass


def tmdb_img(url: str | None, size: str) -> str:
    if not url:
        return ""
    return re.sub(r"/t/p/(original|w\d+)/", f"/t/p/{size}/", url)


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "list"


def short(n: str) -> str:
    return re.sub(r" Movies$", "", re.sub(r"^MDBList ", "", n))


def norm_movie(mv: dict, lists: list[int]) -> dict:
    r = mv.get("ratings") or {}
    val = lambda k: (r.get(k) or {}).get("value") or 0  # noqa: E731
    imgs = {i.get("coverType"): (i.get("remoteUrl") or i.get("url")) for i in mv.get("images") or []}
    poster = mv.get("remotePoster") or imgs.get("poster") or ""
    return {
        "id": mv["tmdbId"], "tid": mv["tmdbId"], "app": "radarr", "t": mv.get("title", ""), "y": mv.get("year") or 0, "run": mv.get("runtime") or 0,
        "cert": mv.get("certification") or "", "g": mv.get("genres") or [], "ov": mv.get("overview") or "",
        "imdb": val("imdb"), "iv": (r.get("imdb") or {}).get("votes") or 0, "tmdb": val("tmdb"), "tv": (r.get("tmdb") or {}).get("votes") or 0,
        "mc": val("metacritic"), "rt": val("rottenTomatoes"), "st": STMAP.get(mv.get("status"), "r"), "lists": lists,
        "imdbId": mv.get("imdbId") or "", "lang": (mv.get("originalLanguage") or {}).get("name") or "", "studio": mv.get("studio") or "",
        "poster": poster, "bg": imgs.get("fanart") or "", "exist": bool(mv.get("isExisting")),
    }


def norm_series(sv: dict, lists: list[int], tvdb: int) -> dict:
    r = sv.get("ratings") or {}
    imgs = {i.get("coverType"): (i.get("remoteUrl") or i.get("url")) for i in sv.get("images") or []}
    return {
        "id": -tvdb, "tid": tvdb, "app": "sonarr", "t": sv.get("title", ""), "y": sv.get("year") or 0, "run": sv.get("runtime") or 0,
        "cert": sv.get("certification") or "", "g": sv.get("genres") or [], "ov": sv.get("overview") or "",
        "imdb": r.get("value") or 0, "iv": r.get("votes") or 0, "tmdb": 0, "tv": 0, "mc": 0, "rt": 0, "st": STMAP.get(sv.get("status"), "r"),
        "lists": lists, "imdbId": sv.get("imdbId") or "", "lang": (sv.get("originalLanguage") or {}).get("name") or "",
        "studio": sv.get("network") or "", "poster": sv.get("remotePoster") or imgs.get("poster") or "", "bg": imgs.get("fanart") or "",
        "exist": bool(sv.get("id")),
    }


def parse_custom(data) -> list[tuple[int, str]]:
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [])
    out = []
    for it in data if isinstance(data, list) else []:
        if isinstance(it, int):
            out.append((it, ""))
        elif isinstance(it, dict):
            k = next((k for k in it if k.lower() in ("tvdbid", "tvdb_id", "tvdb")), None)
            if k and str(it[k]).isdigit():
                out.append((int(it[k]), str(it.get("title") or it.get("Title") or "")))
    return out


LIST_OPTS = ("monitor", "minimumAvailability", "searchOnAdd", "shouldMonitor", "searchForMissingEpisodes")


class Engine:
    def __init__(self, db: DB, transports: dict | None = None):
        self.db = db
        self.transports = transports or {}
        self.started = time.time()
        self.busy: set[str] = set()
        self.exist_pending: dict[int, bool] = {}
        self.lock = asyncio.Lock()  # one check or recheck at a time: both rewrite self.raw
        self.err: dict[str, str | None] = {"radarr": None, "sonarr": None}
        self.raw: dict[int, dict] = {}
        self.excl: dict[str, list[dict]] = {"radarr": [], "sonarr": []}
        self.vd: dict[tuple[int, int], tuple[str, str, str]] = {}
        self.titles: dict[int, dict] = {}
        self.meta: dict = self.db.get("meta", {"rl": {"radarr": [], "sonarr": []}, "profiles": {"radarr": {}, "sonarr": {}},
                                              "version": {}, "clean": {}, "trakt": []})
        self.prev = {(r["list_uid"], r["uid"]): (r["v"], r["first_seen"]) for r in self.db.q("SELECT * FROM verdicts")}
        for r in self.db.get("cache_titles", []):
            self.raw[r["id"]] = r
        self.excl = self.db.get("cache_excl", self.excl)
        self.seed()
        self.reload()
        self.evaluate("load", record=False)

    # ---------- settings ----------
    def seed(self):
        if not self.db.q("SELECT name FROM bars LIMIT 1"):
            for i, (n, b) in enumerate(STARTER_BARS.items()):
                self.db.x("INSERT INTO bars(name,body,pos) VALUES(?,?,?)", (n, json.dumps(b), i))
        st = self.db.get("settings", None)
        if st is None:
            st = {"api_key": new_key(), "feed_key": new_key()}
            self.db.put("settings", st)
        for k in ("api_key", "feed_key"):
            if not st.get(k):
                st[k] = new_key()
        self.db.put("settings", st)

    def reload(self):
        d = {**DEFAULTS, **self.db.get("settings", {})}
        e = env_defaults()
        conn = self.db.get("connections", {})
        for a in ("radarr", "sonarr"):
            for f in ("url", "key"):
                d[f"{a}_{f}"] = conn.get(f"{a}_{f}") or e[f"{a}_{f}"]
        d["public_url"] = conn.get("public_url") or e["public_url"]
        d["proxy"] = {**DEFAULTS["proxy"], **(d.get("proxy") or {})}
        self.s = d
        self.bars = {r["name"]: json.loads(r["body"]) for r in self.db.q("SELECT * FROM bars ORDER BY pos")}
        log.setLevel({"Debug": logging.DEBUG, "Trace": logging.DEBUG}.get(d["log_level"], logging.INFO))

    def save_settings(self, patch: dict):
        cur = self.db.get("settings", {})
        conn = self.db.get("connections", {})
        for k, v in patch.items():
            if k in ("radarr_url", "radarr_key", "sonarr_url", "sonarr_key", "public_url"):
                conn[k] = v
            elif k == "proxy":
                px = {**DEFAULTS["proxy"], **cur.get("proxy", {}), **v}
                cur["proxy"] = px
            elif k in DEFAULTS or k in ("api_key", "feed_key"):
                cur[k] = v
        self.db.put("settings", cur)
        self.db.put("connections", conn)
        self.reload()
        self.evaluate("settings", record=False)

    def arr(self, app: str) -> Arr:
        return Arr(app, self.s[f"{app}_url"], self.s[f"{app}_key"], self.transports.get(app))

    def event(self, level: str, component: str, message: str):
        self.db.x("INSERT INTO events(ts,level,component,message) VALUES(?,?,?,?)", (time.time(), level, component, message))
        getattr(log, {"info": "info", "warn": "warning", "err": "error"}[level])("%s: %s", component, message)

    # ---------- managed lists ----------
    def rows(self) -> list:
        return self.db.q("SELECT * FROM lists ORDER BY app, ext_id")

    def row(self, uid: int):
        return self.db.one("SELECT * FROM lists WHERE uid=?", (uid,))

    def hb_uids(self, app: str) -> set[int]:
        return {r["hb_id"] for r in self.rows() if r["app"] == app and r["hb_id"]}

    def rl_body(self, app: str, ext: int) -> dict | None:
        return next((x for x in self.meta["rl"][app] if x["id"] == ext), None)

    def pick(self, uids: list[int], bar: str) -> list[int]:
        out = []
        for uid in uids:
            app, ext = ("radarr", uid) if uid > 0 else ("sonarr", -uid)
            b = self.rl_body(app, ext)
            if not b or self.row(uid):
                continue
            slug = self.free_slug(b["name"])
            self.db.x("INSERT INTO lists(uid,app,ext_id,slug,bar) VALUES(?,?,?,?,?)", (uid, app, ext, slug, bar))
            out.append(uid)
        self.reload()
        return out

    def free_slug(self, name: str) -> str:
        slug, i = slugify(short(name)), 1
        while self.db.one("SELECT 1 FROM lists WHERE slug=?", (slug,)):
            i += 1
            slug = f"{slugify(short(name))}-{i}"
        return slug

    def source(self, uid: int):
        return self.db.one("SELECT * FROM sources WHERE uid=?", (uid,))

    def native_body(self, src) -> dict:
        """A stand-in for the Radarr/Sonarr list body of a Highbarr-native source."""
        cfg = json.loads(src["config"])
        label = {"rss": "Highbarr RSS Feed", "text": "Highbarr Text or CSV", "json": "Highbarr JSON Feed"}.get(cfg.get("kind"), "Highbarr Feed")
        return {"name": src["name"], "implementationName": label, "fields": [], "enabled": True,
                "qualityProfileId": cfg.get("qualityProfileId"), "rootFolderPath": cfg.get("rootFolderPath", ""), "tags": list(cfg.get("tags") or []),
                **{k: cfg[k] for k in LIST_OPTS if cfg.get(k) not in (None, "")}}

    async def enable_reading(self, uids: list[int]):
        for uid in uids:
            app, ext = ("radarr", uid) if uid > 0 else ("sonarr", -uid)
            b = self.rl_body(app, ext)
            if b and not b.get("enabled"):
                nb = {**b, "enabled": True, auto_key(app): False}
                await self.arr(app).put_list(nb)
                self.event("info", "Lists", f"Turned on reading for {b['name']} in {app.title()}, add automatically stays off")

    def set_bar(self, uid: int, bar: str):
        self.db.x("UPDATE lists SET bar=? WHERE uid=?", (bar, uid))
        self.evaluate("bar")

    def unpick(self, uid: int):
        self.db.x("DELETE FROM lists WHERE uid=?", (uid,))
        self.db.x("DELETE FROM sources WHERE uid=?", (uid,))
        self.db.x("DELETE FROM verdicts WHERE list_uid=?", (uid,))
        self.prev = {k: v for k, v in self.prev.items() if k[0] != uid}
        self.evaluate("bar")

    # ---------- reading ----------
    async def refresh_meta(self, app: str):
        a = self.arr(app)
        if not a.configured:
            self.err[app] = None
            self.meta["rl"][app] = []
            return False
        try:
            self.meta["version"][app] = (await a.status()).get("version", "")
            self.meta["rl"][app] = await a.lists()
            self.meta["profiles"][app] = {str(p["id"]): p["name"] for p in await a.profiles()}
            self.meta["clean"][app] = await a.clean_level()
            self.err[app] = None
        except ArrError as e:
            self.err[app] = str(e)
            self.event("err", app.title(), str(e))
            return False
        finally:
            self.db.put("meta", self.meta)
        return True

    async def check(self, trigger: str = "check"):
        """Read both apps, rescore, record verdict changes."""
        async with self.lock:
            await self._check(trigger)

    async def _check(self, trigger: str):
        raw = {k: v for k, v in self.raw.items()}
        read_apps: set[str] = set()
        for app in ("radarr", "sonarr"):
            ok = await self.refresh_meta(app)
            if not ok:
                continue
            hb = self.hb_uids(app)
            native = {r["uid"] for r in self.db.q("SELECT uid FROM sources")}
            managed = {r["ext_id"]: r["uid"] for r in self.rows() if r["app"] == app and r["uid"] not in native}
            if app == "radarr":
                if not managed:
                    raw = {k: v for k, v in raw.items() if v["app"] != "radarr"}
                    read_apps.add(app)
                    await self.sync_exclusions(app)
                    continue
                try:
                    movies = await self.arr("radarr").list_movies()
                except ArrError as e:
                    self.err[app] = str(e)
                    self.event("err", "Radarr", str(e))
                    continue
                raw = {k: v for k, v in raw.items() if v["app"] != "radarr"}
                for mv in movies:
                    if not mv.get("tmdbId"):
                        continue
                    lids = [i for i in mv.get("lists", []) if i not in hb]
                    if lids:
                        raw[mv["tmdbId"]] = norm_movie(mv, lids)
                self.event("info", "ListCheck", f"Read {len(movies)} titles through Radarr")
            else:
                got = await self.read_sonarr(managed)
                raw = {k: v for k, v in raw.items() if v["app"] != "sonarr"}
                raw.update(got)
            read_apps.add(app)
            await self.sync_exclusions(app)
        read_native = await self.read_sources(raw)
        for uid, on in self.exist_pending.items():
            if uid in raw:
                raw[uid] = {**raw[uid], "exist": on}
        self.exist_pending = {}
        self.raw = raw
        self.db.put("cache_titles", list(raw.values()))
        now = time.time()
        first = {r["uid"] for r in self.rows() if r["last_checked"] is None}
        self.evaluate(trigger, notify_skip=first)
        native = {r["uid"] for r in self.db.q("SELECT uid FROM sources")}
        for r in self.rows():
            if r["uid"] in read_native or (r["uid"] not in native and r["app"] in read_apps):
                self.db.x("UPDATE lists SET last_checked=? WHERE uid=?", (now, r["uid"]))
        for r in self.rows():
            n = sum(1 for m in self.titles.values() if r["uid"] in m["lists"])
            vs = [self.vd[(r["uid"], m["id"])][0] for m in self.titles.values() if r["uid"] in m["lists"] and (r["uid"], m["id"]) in self.vd]
            b = self.rl_body(r["app"], r["ext_id"]) or {}
            self.event("info", "ListCheck", f"Checked {b.get('name', r['slug'])}: {vs.count('c')} accepted, {vs.count('h')} rejected, {vs.count('w')} pending of {n}")
        await self.flush_notifications()

    async def read_sources(self, raw: dict[int, dict]) -> set[int]:
        """Merge Highbarr-native sources into raw. Fetch at most every 6 hours; resolve new titles under one shared lookup cap.
        Returns the uids of the sources that were actually read this run."""
        budget = {"left": sources.LOOKUP_CAP}
        read: set[int] = set()
        for src in self.db.q("SELECT * FROM sources ORDER BY uid"):
            uid, app = src["uid"], src["app"]
            a = self.arr(app)
            if not a.configured or not self.row(uid):
                continue
            cfg = json.loads(src["config"])
            entries = json.loads(src["entries"]) if src["entries"] else None
            failed = False
            if entries is None or not src["next_fetch"] or time.time() >= src["next_fetch"]:
                try:
                    got = await sources.fetch_entries(self.s["proxy"], self.db, uid, app, cfg)
                    if got is not None:
                        entries = got
                    self.db.x("UPDATE sources SET entries=?, last_fetch=?, next_fetch=? WHERE uid=?",
                              (json.dumps(entries), time.time(), sources.next_fetch(), uid))
                except Exception as e:  # source offline: keep serving the last good entries
                    failed = True
                    self.event("warn", "ListCheck", f"Could not read source for {src['name']}: {type(e).__name__}")
            if not entries:
                if not failed:
                    read.add(uid)
                continue
            try:
                found = await sources.resolve(self.db, a, entries, budget)
            except ArrError as e:
                self.event("err", app.title(), str(e))
                continue
            read.add(uid)
            for rec in found:
                rec = {**rec, "isExisting": bool(rec.get("id"))}
                tid = rec["tmdbId"] if app == "radarr" else rec["tvdbId"]
                key = tid if app == "radarr" else -tid
                cur = raw.get(key)
                if cur:
                    if uid not in cur["lists"]:
                        cur["lists"] = [*cur["lists"], uid]
                else:
                    raw[key] = norm_movie(rec, [uid]) if app == "radarr" else norm_series(rec, [uid], tid)
            self.event("info", "ListCheck", f"Read {len(found)} of {len(entries)} entries from {src['name']}")
        if budget.get("deferred"):
            self.event("info", "ListCheck", f"Lookup cap reached, {budget['deferred']} titles wait for the next check")
        return read

    async def read_sonarr(self, managed: dict[int, int]) -> dict[int, dict]:
        a = self.arr("sonarr")
        out: dict[int, dict] = {}
        sem = asyncio.Semaphore(4)
        for ext, uid in managed.items():
            def add(key, make, uid=uid):
                cur = out.get(key)
                if cur is None:
                    out[key] = make()
                elif uid not in cur["lists"]:
                    cur["lists"] = [*cur["lists"], uid]
            body = self.rl_body("sonarr", ext)
            if not body or not is_custom("sonarr", body) or not list_url(body):
                continue
            try:
                r = await polite_get(self.s["proxy"], list_url(body), timeout=60)
                r.raise_for_status()
                items = parse_custom(r.json())
            except Exception as e:  # source offline: keep serving the last good result
                self.event("warn", "ListCheck", f"Could not read source for {body['name']}: {type(e).__name__}")
                for k, v in self.raw.items():
                    if v["app"] == "sonarr" and uid in v["lists"]:
                        add(k, lambda v=v: {**v, "lists": [uid]})  # a copy, so later appends never touch self.raw
                continue

            async def one(tvdb: int, fallback: str):
                async with sem:
                    meta = self.db.one("SELECT body, ts FROM series_meta WHERE tvdb_id=?", (tvdb,))
                    if meta and time.time() - meta["ts"] < SERIES_TTL:
                        return tvdb, json.loads(meta["body"])
                    try:
                        sv = await a.lookup_series(tvdb)
                    except ArrError:
                        sv = json.loads(meta["body"]) if meta else None
                    if sv:
                        self.db.x("INSERT OR REPLACE INTO series_meta VALUES(?,?,?)", (tvdb, json.dumps(sv), time.time()))
                    return tvdb, sv or {"title": fallback}
            for tvdb, sv in await asyncio.gather(*[one(t, n) for t, n in items]):
                add(-tvdb, lambda sv=sv, tvdb=tvdb: norm_series(sv, [uid], tvdb))
        return out

    async def sync_exclusions(self, app: str):
        try:
            self.excl[app] = await self.arr(app).exclusions()
        except ArrError as e:
            self.event("err", app.title(), str(e))
            return
        ids = {(x["ext"] if app == "radarr" else -x["ext"]) for x in self.excl[app]}
        for r in self.db.q("SELECT uid FROM overrides WHERE action='block'"):
            if (r["uid"] > 0) == (app == "radarr") and r["uid"] not in ids:
                self.db.x("DELETE FROM overrides WHERE uid=?", (r["uid"],))
        self.db.put("cache_excl", self.excl)
        self.event("info", "Exclusions", f"Synced with {app.title()}: {len(self.excl[app])} exclusions")

    # ---------- scoring ----------
    def imdb_map(self, ids: list[str]) -> dict[str, tuple[float, int]]:
        out = {}
        for i in range(0, len(ids), 500):
            ch = ids[i:i + 500]
            for r in self.db.q(f"SELECT * FROM imdb_ratings WHERE tconst IN ({','.join('?' * len(ch))})", tuple(ch)):
                out[r["tconst"]] = (r["rating"], r["votes"])
        return out

    def blocked_map(self) -> dict[int, str]:
        you = {r["uid"] for r in self.db.q("SELECT uid FROM overrides WHERE action='block'")}
        out = {}
        for app in ("radarr", "sonarr"):
            for x in self.excl.get(app, []):
                uid = x["ext"] if app == "radarr" else -x["ext"]
                out[uid] = "you" if uid in you else "ext"
        return out

    def evaluate(self, trigger: str = "check", record: bool = True, notify_skip: set | None = None):
        s = self.s
        use_file = s["imdb_file"]
        ids = [m["imdbId"] for m in self.raw.values() if m.get("imdbId")]
        fm = self.imdb_map(ids) if use_file and ids else {}
        xm = ratings.ext_map(self.db, ratings.wanted_ids(self.raw.values())) if s["wikidata_ratings"] else {}
        titles = {}
        for uid, r in self.raw.items():
            m = dict(r)
            if m["imdbId"] in fm:
                m["imdb"], m["iv"] = fm[m["imdbId"]]
            if m["imdbId"] in xm:
                ratings.merge(m, xm[m["imdbId"]])
            m["s"], m["raw"] = score(m, s["weights"], s["confidence"])
            titles[uid] = m
        self.titles = titles
        allowed = {r["uid"] for r in self.db.q("SELECT uid FROM overrides WHERE action='allow'")}
        blocked = self.blocked_map()
        now = time.time()
        new_vd, hist, notes = {}, [], []
        was = self.db.get("exist_ids")
        was = set(was) if was is not None else None
        for lr in self.rows():
            B = self.bars.get(lr["bar"]) or next(iter(self.bars.values()))
            for uid, m in titles.items():
                if lr["uid"] not in m["lists"]:
                    continue
                key = (lr["uid"], uid)
                prev = self.prev.get(key)
                if prev and trigger != "recheck-all" and prev[0] == "h" and not s["recheck"] and trigger in ("check", "recheck"):  # recheck-user (explicit uids) always gets a fresh verdict
                    new_vd[key] = (prev[0], "Rejected, re-check is off", "")
                    continue
                v, why, kind = verdict(m, B, s, uid in allowed, blocked.get(uid), prev[1] if prev else None, now=now)
                new_vd[key] = (v, why, kind)
                if record and was is not None and prev and lr["hb_id"] and m.get("exist") and uid not in was and not (notify_skip and lr["uid"] in notify_skip):
                    hist.append((now, "n", uid, m["t"], m["y"], lr["uid"], "Added to the library", lr["app"].title()))
                if prev and prev[0] == v:
                    continue
                # a title already in the library is never added again, so its verdict is moot: keep it out of History and notifications
                if record and not m.get("exist") and not why.startswith(("Allowed by you", "Excluded by you")):
                    ev = "r" if prev and prev[0] in ("h", "w") and v == "c" else ("x" if v == "b" else v)
                    if not (notify_skip and lr["uid"] in notify_skip):
                        hist.append((now, ev, uid, m["t"], m["y"], lr["uid"], why, lr["app"].title() if v == "c" else None))
                    if not (notify_skip and lr["uid"] in notify_skip) and trigger in ("check", "recheck", "recheck-user"):
                        if v == "h":
                            notes.append(("held", m, why))
                        elif ev == "r":
                            notes.append(("cleared", m, why))
        if record:
            self.db.put("exist_ids", sorted(uid for uid, m in titles.items() if m.get("exist")))
            self.db.many("INSERT INTO history(ts,e,uid,title,year,list_uid,rule,sent_to) VALUES(?,?,?,?,?,?,?,?)", hist)
            self.db.many("INSERT OR REPLACE INTO verdicts(list_uid,uid,v,reason,first_seen,ts) VALUES(?,?,?,?,?,?)",
                         [(k[0], k[1], v[0], v[1], (self.prev.get(k) or (0, now))[1] or now, now) for k, v in new_vd.items()])
            # a managed list that read 0 titles (expired token, outage) keeps its last verdicts instead of losing them
            empty = {lr["uid"] for lr in self.rows() if not any(lr["uid"] in m["lists"] for m in titles.values())}
            kept = {k for k in self.prev if k not in new_vd and k[0] in empty}
            if trigger == "check":
                for lu in sorted({k[0] for k in kept}):
                    lr = self.row(lu)
                    nm = (self.rl_body(lr["app"], lr["ext_id"]) or {}).get("name") or lr["slug"]
                    self.event("warn", "ListCheck", f"{nm} read 0 titles, keeping its previous verdicts")
            gone = [k for k in self.prev if k not in new_vd and k not in kept]
            self.db.many("DELETE FROM verdicts WHERE list_uid=? AND uid=?", gone)
            self.prev = {k: (v[0], (self.prev.get(k) or (0, now))[1] or now) for k, v in new_vd.items()} | {k: self.prev[k] for k in kept}
        elif trigger == "settings":
            # a changed bar must stick: the next scheduled check compares against these, not the old verdicts
            self.db.many("INSERT OR REPLACE INTO verdicts(list_uid,uid,v,reason,first_seen,ts) VALUES(?,?,?,?,?,?)",
                         [(k[0], k[1], v[0], v[1], (self.prev.get(k) or (0, now))[1] or now, now) for k, v in new_vd.items()])
            self.prev = {**self.prev, **{k: (v[0], (self.prev.get(k) or (0, now))[1] or now) for k, v in new_vd.items()}}
        self.vd = new_vd
        self.pending_notes = getattr(self, "pending_notes", []) + notes

    # ---------- user actions ----------
    def title_of(self, uid: int) -> dict:
        m = self.titles.get(uid)
        if not m:
            raise KeyError(uid)
        return m

    def log_action(self, e: str, m: dict, why: str, sent: str | None, list_uid: int | None = None):
        L = list_uid if list_uid is not None else next((x for x in m["lists"]), None)
        self.db.x("INSERT INTO history(ts,e,uid,title,year,list_uid,rule,sent_to) VALUES(?,?,?,?,?,?,?,?)",
                  (time.time(), e, m["id"], m["t"], m["y"], L, why, sent))

    async def allow(self, uid: int):
        m = self.title_of(uid)
        app = m["app"]
        for x in self.excl[app]:
            if (x["ext"] if app == "radarr" else -x["ext"]) == uid:
                await self.arr(app).remove_exclusion(x["id"])
                self.excl[app] = [y for y in self.excl[app] if y["id"] != x["id"]]
        for lu in m["lists"] or [None]:
            cur = self.vd.get((lu, uid))
            self.log_action("a", m, allowed_reason(cur[0], cur[1]) if cur else "Allowed by you", app.title(), lu)
        self.db.x("INSERT OR REPLACE INTO overrides VALUES(?,?,?)", (uid, "allow", time.time()))
        self.evaluate("allow")

    async def block(self, uid: int):
        m = self.title_of(uid)
        app = m["app"]
        if not any(x["ext"] == m["tid"] for x in self.excl.get(app) or []):
            try:
                await self.arr(app).add_exclusion(m["tid"], m["t"], m["y"])
            except ArrError as e:
                if "ExclusionExists" not in e.body:
                    raise
        self.db.x("INSERT OR REPLACE INTO overrides VALUES(?,?,?)", (uid, "block", time.time()))
        self.log_action("b", m, f"Excluded by you, added to {app.title()}'s Import List Exclusions", None)
        await self.sync_exclusions(app)
        self.evaluate("block")

    async def remove_from_library(self, uid: int, delete_files: bool = False, exclude: bool = True):
        """Delete a title from Radarr or Sonarr, optionally with its files and an import list exclusion."""
        m = self.title_of(uid)
        app = m["app"]
        if not m.get("exist"):
            return False
        a = self.arr(app)
        lib = await a.library_id(m["tid"])
        if lib is None:  # already gone from the app: correct the cached flag instead of failing
            self.set_exist({uid: False})
            return False
        await a.delete_from_library(lib, delete_files, exclude)
        if exclude:
            self.db.x("INSERT OR REPLACE INTO overrides VALUES(?,?,?)", (uid, "block", time.time()))
        how = [x for x, on in (("with its files", delete_files), ("added to exclusions", exclude)) if on]
        self.log_action("d", m, ", ".join([f"Deleted from {app.title()}", *how]), None)
        if exclude:
            await self.sync_exclusions(app)
        self.set_exist({uid: False})
        return True

    def set_exist(self, flags: dict[int, bool]):
        """Record whether titles are in the app's library and persist it, so a restart never brings back a stale flag."""
        for uid, on in flags.items():
            if uid in self.raw:
                self.raw[uid]["exist"] = on
        if self.lock.locked():  # a running check holds an older copy of raw: replay these when it saves
            self.exist_pending.update(flags)
        self.db.put("cache_titles", list(self.raw.values()))
        self.evaluate("remove")

    async def verify_library(self, uids: list[int]) -> list[int]:
        """Ask Radarr or Sonarr which of these titles are in the library right now; fix the cached flag for any that differ."""
        sem, found = asyncio.Semaphore(4), {}

        async def one(uid: int):
            m = self.raw.get(uid)
            if not m:
                return
            async with sem:
                found[uid] = await self.arr(m["app"]).library_id(m["tid"]) is not None

        await asyncio.gather(*(one(u) for u in uids))
        changed = {u: on for u, on in found.items() if bool(self.raw[u].get("exist")) != on}
        if changed:
            self.set_exist(changed)
        return [u for u in uids if found.get(u)]

    async def remove_exclusion(self, app: str, xid: int):
        await self.arr(app).remove_exclusion(xid)
        self.excl[app] = [y for y in self.excl[app] if y["id"] != xid]
        await self.sync_exclusions(app)
        self.evaluate("block")

    async def recheck(self, uids: list[int] | None = None, trigger: str = "recheck"):
        """Refresh ratings for titles from the app's lookup, then rescore."""
        async with self.lock:
            await self._recheck(uids, trigger)

    async def _recheck(self, uids: list[int] | None, trigger: str):
        stamps = self.db.get("recheck_ts", {})
        if uids is None:
            cand = {k[1] for k, v in self.vd.items() if v[0] in ("h", "w")}
            uids = sorted(cand, key=lambda u: (stamps.get(str(u), 0), random.random()))[:100]
        elif trigger == "recheck":
            trigger = "recheck-user"
        sem = asyncio.Semaphore(4)

        async def one(uid: int):
            m = self.raw.get(uid)
            if not m:
                return
            async with sem:
                try:
                    if m["app"] == "radarr":
                        mv = await self.arr("radarr").lookup_movie(m["tid"])
                        if mv:
                            self.raw[uid] = norm_movie(mv, m["lists"]) | {"exist": m["exist"]}
                    else:
                        sv = await self.arr("sonarr").lookup_series(m["tid"])
                        if sv:
                            self.raw[uid] = norm_series(sv, m["lists"], m["tid"])
                except ArrError as e:
                    self.event("warn", "ReCheck", str(e))
        await asyncio.gather(*[one(u) for u in uids])
        now = time.time()
        self.db.put("recheck_ts", {**{k: t for k, t in stamps.items() if int(k) in self.raw}, **{str(u): now for u in uids}})
        self.db.put("cache_titles", list(self.raw.values()))
        self.evaluate(trigger)
        self.event("info", "ReCheck", f"Re-checked {len(uids)} titles")
        await self.flush_notifications()

    # ---------- filtering on / off ----------
    def feed_url(self, slug: str) -> str:
        return f"{self.s['public_url'].rstrip('/')}/feed/{slug}?key={self.db.get('settings', {})['feed_key']}"

    async def handover(self, uids: list[int], confirm: bool = False):
        for app in ("radarr", "sonarr"):
            sel = [u for u in uids if (u > 0) == (app == "radarr")]
            if not sel:
                continue
            a = self.arr(app)
            if (await a.clean_level()) != "disabled" and not confirm:
                raise NeedsConfirm(f"{app.title()} List Clean Library is on. A rejected title leaving a list would leave your library.")
            schema = await a.schema()
            for uid in sel:
                row = self.row(uid)
                if not row or row["hb_id"]:
                    continue
                src = self.source(uid)
                orig = self.native_body(src) if src else await a.get_list(row["ext_id"])
                hb = make_highbarr_list(app, schema, orig, self.feed_url(row["slug"]))
                created = await a.post_list(hb)
                if not src:  # a native source has no Radarr or Sonarr list to quiet
                    try:
                        await a.put_list({**orig, "enabled": True, auto_key(app): False})
                    except ArrError:
                        await a.delete_list(created["id"])
                        raise
                self.db.x("UPDATE lists SET hb_id=?, orig=?, hb_body=? WHERE uid=?", (created["id"], json.dumps(orig), json.dumps(created), uid))
                self.event("info", "Filtering", f"Turned on filtering for {orig['name']} in {app.title()}")
        await self.refresh_meta("radarr")
        await self.refresh_meta("sonarr")

    async def giveback(self, uids: list[int]):
        for uid in uids:
            row = self.row(uid)
            if not row or not row["hb_id"]:
                continue
            a = self.arr(row["app"])
            try:
                await a.delete_list(row["hb_id"])
            except ArrError as e:
                self.event("warn", "Filtering", f"Highbarr list already gone: {e}")
            src = self.source(uid)
            if src:
                name = src["name"]
            else:
                cur = await a.get_list(row["ext_id"])
                orig = json.loads(row["orig"]) if row["orig"] else {}
                ak = auto_key(row["app"])
                await a.put_list({**cur, "enabled": orig.get("enabled", cur.get("enabled")), ak: orig.get(ak, cur.get(ak))})
                name = cur["name"]
            self.db.x("UPDATE lists SET hb_id=NULL, hb_body=NULL WHERE uid=?", (uid,))
            self.event("info", "Filtering", f"Turned off filtering for {name} in {row['app'].title()}")
        await self.refresh_meta("radarr")
        await self.refresh_meta("sonarr")

    async def list_body(self, app: str, implementation: str, name: str, fields: dict, extra: dict) -> dict:
        a = self.arr(app)
        tpl = next((x for x in await a.schema() if x["implementation"] == implementation), None)
        if not tpl:
            raise ArrError("Unknown list type")
        for f in tpl["fields"]:
            if f["name"] in fields:
                f["value"] = fields[f["name"]]
        tpl.update({k: v for k, v in extra.items() if v not in (None, "")})
        tpl.update({"name": f"{name} (Highbarr source)", "enabled": True, auto_key(app): False})
        return tpl

    async def add_list(self, app: str, implementation: str, name: str, fields: dict, extra: dict) -> dict:
        a = self.arr(app)
        tpl = await self.list_body(app, implementation, name, fields, extra)
        created = await a.post_list(tpl)
        await self.refresh_meta(app)
        self.event("info", "Lists", f"Added list {tpl['name']} in {app.title()} with add automatically off")
        return created

    async def add_and_filter(self, app: str, implementation: str, name: str, fields: dict, extra: dict, bar: str = "Default") -> dict:
        """Create a Radarr/Sonarr list of any type, then run the normal take-over: pick it, read it, publish the filtered copy."""
        created = await self.add_list(app, implementation, name, fields, extra)
        uid = created["id"] if app == "radarr" else -created["id"]
        await self.take_over([uid], bar)
        return created

    async def take_over(self, uids: list[int], bar: str):
        """The same steps the list picker runs: turn reading on, pick, handover. Nothing was in the library through a brand new list, so clean is not a risk."""
        await self.enable_reading(uids)
        added = self.pick(uids, bar)
        await self.refresh_meta("radarr")
        await self.refresh_meta("sonarr")
        if added:
            await self.handover(added, confirm=True)
        return added

    async def add_source(self, app: str, name: str, cfg: dict, bar: str = "Default") -> int:
        """A Highbarr-native URL source. It becomes a list the same way a taken-over list does."""
        if cfg.get("kind", "auto") not in sources.KINDS:
            raise ValueError("Unknown source type")
        url = (cfg.get("url") or "").strip()
        if not re.match(r"https?://", url):
            raise ValueError("The URL must start with http:// or https://")
        used = self.db.q("SELECT uid FROM lists UNION SELECT uid FROM sources UNION SELECT list_uid FROM history UNION SELECT list_uid FROM verdicts")
        n = max([abs(r[0]) for r in used if r[0] is not None and abs(r[0]) >= NATIVE_BASE] + [NATIVE_BASE - 1]) + 1  # never reuse a deleted list's uid
        uid = n if app == "radarr" else -n
        cfg = {**cfg, "url": url}
        self.db.x("INSERT INTO sources(uid,app,name,config) VALUES(?,?,?,?)", (uid, app, name, json.dumps(cfg)))
        self.db.x("INSERT INTO lists(uid,app,ext_id,slug,bar) VALUES(?,?,?,?,?)", (uid, app, n, self.free_slug(name), bar))
        self.reload()
        try:
            await self.handover([uid], confirm=True)
        except Exception:
            self.unpick(uid)
            raise
        self.event("info", "Lists", f"Added Highbarr source {name} for {app.title()}")
        return uid

    # ---------- notifications ----------
    async def flush_notifications(self):
        notes, self.pending_notes = getattr(self, "pending_notes", []), []
        for key, label in (("held", "Rejected"), ("cleared", "Accepted on re-check")):
            sel = [n for n in notes if n[0] == key]
            if not sel:
                continue
            body = "\n".join(f"{m['t']} ({m['y']}): {why}" for _, m, why in sel[:15]) + (f"\n+{len(sel) - 15} more" if len(sel) > 15 else "")
            await self.notify(key, f"Highbarr: {len(sel)} {label.lower()}", body)

    async def notify(self, trigger: str, title: str, body: str):
        col = {"held": "on_held", "cleared": "on_cleared", "weekly": "weekly"}[trigger]
        for n in self.db.q(f"SELECT * FROM notifications WHERE {col}=1"):
            cfg = json.loads(n["config"])
            try:
                await notify.send(n["kind"], cfg, title, body, self.s["proxy"])
            except Exception as e:
                self.event("warn", "Notification", notify.redact(f"{n['name']} failed: {type(e).__name__}: {e}", n["kind"], cfg))

    async def weekly(self):
        c = h = w = 0
        for v in self.vd.values():
            c += v[0] == "c"
            h += v[0] == "h"
            w += v[0] == "w"
        await self.notify("weekly", "Highbarr weekly summary", f"{c} accepted, {h} rejected, {w} pending across {len(self.rows())} lists.")

    # ---------- state for the UI ----------
    def health(self) -> list[dict]:
        out = []
        for app in ("radarr", "sonarr"):
            if self.err[app]:
                out.append({"level": "err", "app": app, "msg": f"{app.title()} at {self.s[app + '_url']} isn't answering. Lists keep serving their last good result."})
            elif not self.arr(app).configured and app == "radarr":
                out.append({"level": "warn", "app": app, "msg": "Radarr has no API key yet. Add it in Settings, Apps."})
        # a disabled list Highbarr doesn't read is dead weight in Radarr, not a problem to nag about
        used = {r["ext_id"] for r in self.rows() if r["app"] == "radarr"}
        bad = [b for b in self.meta["rl"]["radarr"] if list_status(b)[1] == "Trakt sign-in expired" and (b.get("enabled") or b["id"] in used)]
        exp = [b["name"] for b in bad]
        if exp:
            exp_dates = sorted({f.get("value", "")[:10] for b in bad for f in b.get("fields", []) if f["name"] == "expires" and f.get("value")})
            since = f" on {fmt_date(exp_dates[0], self.s.get('date_format'))}" if len(exp_dates) == 1 else ""
            msg = f"Radarr reports {len(exp)} Trakt lists whose Trakt sign-in expired{since}. Highbarr can read them again once you sign in to Trakt in Radarr."
            out.append({"level": "warn", "app": "radarr", "msg": msg})
        for app in ("radarr", "sonarr"):
            lvl = self.meta["clean"].get(app)
            if lvl and lvl != "disabled":
                out.append({"level": "warn", "app": app, "msg": f"{app.title()} List Clean Library is set to {lvl}. A rejected title leaving a list would leave your library."})
        return out

    def state(self) -> dict:
        s = self.s
        rows = {r["uid"]: r for r in self.rows()}
        lists, lorder = {}, []
        for uid, r in rows.items():
            src = self.source(uid)
            b = self.native_body(src) if src else self.rl_body(r["app"], r["ext_id"]) or {"name": f"{r['app'].title()} list {r['ext_id']}", "fields": []}
            lists[str(uid)] = {
                "n": b["name"], "bar": r["bar"], "slug": r["slug"], "app": r["app"], "type": b.get("implementationName", ""), "url": json.loads(src["config"])["url"] if src else list_url(b),
                "profile": self.meta["profiles"][r["app"]].get(str(b.get("qualityProfileId")), ""), "root": b.get("rootFolderPath", ""),
                "monitor": b.get("monitor") or b.get("shouldMonitor") or "", "minav": b.get("minimumAvailability", ""),
                "last": r["last_checked"], "last_read": r["last_read"], "last_read_n": r["last_read_n"],
                "added_n": self.db.one("SELECT COUNT(*) c FROM history WHERE e='n' AND list_uid=?", (uid,))["c"],
                "hb": {"id": r["hb_id"], "name": "Highbarr: " + b["name"], "url": self.feed_url(r["slug"])} if r["hb_id"] else None,
                "status": ["success", "Read by Highbarr"] if src else list(list_status(b))}
            lorder.append(uid)
        titles = []
        for uid, m in self.titles.items():
            ls = [L for L in m["lists"] if L in rows]
            if not ls:
                continue
            t = {k: v for k, v in m.items() if k not in ("poster", "bg")}
            t["lists"] = ls
            t["poster"] = tmdb_img(m["poster"], "w185") if "tmdb" in m["poster"] else m["poster"]
            t["bg"] = (tmdb_img(m["bg"], "w780") if "tmdb" in m["bg"] else m["bg"]) or (tmdb_img(m["poster"], "w780") if "tmdb" in m["poster"] else m["poster"])
            t["vd"] = {str(L): list(self.vd.get((L, uid), ("w", "Not checked yet", ""))) for L in ls}
            t["sort"] = re.sub(r"^(the|a|an) ", "", m["t"], flags=re.I)
            titles.append(t)
        rl = []
        for app in ("radarr", "sonarr"):
            for b in self.meta["rl"][app]:
                uid = b["id"] if app == "radarr" else -b["id"]
                if b["id"] in self.hb_uids(app):
                    continue
                r = rows.get(uid)
                c, t = list_status(b)
                readable = app == "radarr" or is_custom("sonarr", b)
                rl.append({"uid": uid, "app": app, "name": b["name"], "type": b.get("implementationName", ""), "enabled": b.get("enabled"), "auto": b.get(auto_key(app)),
                           "profile": self.meta["profiles"][app].get(str(b.get("qualityProfileId")), ""), "monitor": b.get("monitor") or b.get("shouldMonitor") or "",
                           "status": [c, t], "expired": t == "Trakt sign-in expired", "managed": bool(r), "handed": bool(r and r["hb_id"]), "readable": readable,
                           "n": sum(1 for m in self.titles.values() if uid in m["lists"]) if r else None,
                           "bar": r["bar"] if r else None, "url": list_url(b), "expires": next((f.get("value", "")[:10] for f in b.get("fields", []) if f["name"] == "expires"), "")})
        bars = {}
        pool = [m for m in self.titles.values() if any(L in rows for L in m["lists"])]
        for n, B in self.bars.items():
            use = [uid for uid, r in rows.items() if r["bar"] == n]
            c = t = 0
            for uid in use:
                for m in self.titles.values():
                    if uid in m["lists"]:
                        t += 1
                        c += self.vd.get((uid, m["id"]), ("w",))[0] == "c"
            pc = sum(1 for m in pool if (not B.get("shows")) == (m["app"] == "radarr") and verdict(m, B, s)[0] == "c")
            pn = sum(1 for m in pool if (not B.get("shows")) == (m["app"] == "radarr"))
            bars[n] = {**B, "desc": bar_desc(B), "lists": use, "c": c, "n": t, "pc": pc, "pn": pn}
        px = {k: v for k, v in s["proxy"].items() if k != "password"} | {"has_password": bool(s["proxy"].get("password"))}
        public = {k: s[k] for k in ("weights", "confidence", "unreleased", "stop_wait_days", "missing", "imdb_file", "wikidata_ratings", "check_hours", "recheck", "theme", "date_format",
                                    "relative_dates", "log_level", "backup_folder", "backup_interval", "backup_retention", "auth_method", "auth_required",
                                    "username", "url_base", "public_url")}
        st = self.db.get("settings", {})
        public |= {"proxy": px, "api_key": st["api_key"], "feed_key": st["feed_key"], "has_password": bool(s["password_hash"]), "customs": st.get("customs", [])}
        conns = {}
        for app in ("radarr", "sonarr"):
            conns[app] = {"url": s[f"{app}_url"], "key_set": bool(s[f"{app}_key"]), "ok": bool(self.arr(app).configured and not self.err[app] and self.meta["version"].get(app)),
                          "error": self.err[app], "version": self.meta["version"].get(app, ""), "lists": len(self.meta["rl"][app]), "configured": self.arr(app).configured}
        n_imdb = self.db.one("SELECT COUNT(*) c FROM imdb_ratings")["c"]
        state = "ok"
        if not rows:
            state = "empty"
        elif any(self.err.values()):
            state = "err"
        h = self.health()
        return {"state": state, "busy": sorted(self.busy), "settings": public, "conns": conns, "titles": titles, "lists": lists, "lorder": lorder, "rl": rl, "bars": bars,
                "profiles": self.meta["profiles"], "clean": self.meta["clean"], "health": h, "health_n": sum(1 for x in h if x["level"] == "err") or len(h),
                "version": __version__, "uptime": time.time() - self.started, "imdb_count": n_imdb, "imdb_ts": self.db.get("imdb_ts"),
                "errapp": next((a.title() for a, e in self.err.items() if e), ""), "excl_counts": {a: len(v) for a, v in self.excl.items()},
                "ntypes": {k: [list(f) for f in v] for k, v in notify.FIELDS.items()}}

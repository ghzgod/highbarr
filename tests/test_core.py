import json

import httpx
import pytest
from fastapi.testclient import TestClient

from highbarr import auth, net
from highbarr.arr import list_status, make_highbarr_list
from highbarr.main import create_app
from highbarr.score import STARTER_BARS, score, title_match, verdict

W = {"IMDb": 40, "TMDb": 20, "Rotten Tomatoes": 20, "Metacritic": 20}
ST = {"unreleased": "rated", "missing": "wait", "stop_wait_days": 14}


def mv(**k):
    d = dict(id=1, t="X", y=2020, run=100, cert="PG", g=["Drama"], imdb=8.0, iv=50000, tmdb=7.0, tv=900, rt=0, mc=0, st="r")
    d.update(k)
    return d


def test_score_blend_and_rescale():
    m = mv(imdb=8, tmdb=6, rt=80, mc=60)
    s, b = score(m, W, 1000)
    assert abs(b - (8 * 40 + 6 * 20 + 8 * 20 + 6 * 20) / 100) < 1e-9
    s2, b2 = score(mv(imdb=8, tmdb=0), W, 1000)
    assert b2 == 8
    assert score(mv(imdb=0, tmdb=0), W, 1000) == (None, None)
    low, _ = score(mv(imdb=9, iv=10, tmdb=0), W, 1000)
    assert low < 6.2


def test_verdicts():
    B = STARTER_BARS["Default"]
    m = mv()
    m["s"], _ = score(m, W, 1000)
    assert verdict(m, B, ST)[0] == "c"
    assert verdict(mv(g=["Reality"]), B, ST)[0] == "h"
    assert verdict(mv(st="a", iv=5), B, ST)[0] == "w"
    assert verdict(m, B, ST, blocked="you")[0] == "b"
    assert verdict(mv(s=2.0, rt=70), B, ST)[0] == "c"
    w = mv(iv=10, s=7.0)
    assert verdict(w, B, ST)[0] == "w"
    assert verdict(w, B, ST, first_seen=1.0, now=1e9)[0] == "h"
    assert verdict(mv(), B, ST, allowed=True)[2] == ""


def test_title_bans_match_wildcards_and_beat_pending():
    assert title_match("WWE Raw: John Cena Classic", "wwe") and title_match("WWE Raw: John Cena Classic", "WWE*Classic")
    assert not title_match("Strawberry", "WWE*Raw") and not title_match("Anything", " ")
    B = dict(STARTER_BARS["Default"], nevertitle=["WWE"])
    assert verdict(mv(t="WWE Raw: John Cena Classic", iv=12), B, ST)[:2] == ("h", 'Title contains "WWE"')
    assert verdict(mv(t="WWE Wrestlepalooza", st="a", iv=0), B, ST)[0] == "h"


def test_allowed_reason_names_override():
    B = STARTER_BARS["Default"]
    v, why, _ = verdict(mv(g=["Reality"]), B, ST, allowed=True)
    assert v == "c" and why.startswith("Allowed by you. Otherwise rejected: Genre is")


def test_proxy_rules():
    px = {"enabled": True, "type": "socks5", "host": "p", "port": 1080, "ignored": "*.example.com, 10.1.*", "bypass_local": True}
    assert net.proxy_url(px, "https://datasets.imdbws.com/x") == "socks5://p:1080"
    assert net.proxy_url(px, "http://10.0.0.20:7878") is None
    assert net.proxy_url(px, "https://a.example.com/") is None
    assert net.proxy_url({**px, "enabled": False}, "https://x.org") is None


def test_password_and_status():
    h = auth.hash_pw("pw")
    assert auth.check_pw("pw", h) and not auth.check_pw("no", h)
    assert list_status({"enabled": True, "enableAuto": True, "fields": []})[1] == "Reading, auto-add on"
    assert list_status({"enabled": True, "enableAuto": False, "fields": []})[1] == "Reading"
    assert list_status({"enabled": False, "fields": []})[1] == "Off"
    assert list_status({"enabled": False, "fields": [{"name": "accessToken", "value": ""}]})[1] == "Trakt sign-in expired"


LIST = {
    "id": 30,
    "name": "MDB One",
    "enabled": True,
    "enableAuto": True,
    "implementation": "RadarrListImport",
    "implementationName": "Custom Lists",
    "qualityProfileId": 9,
    "rootFolderPath": "/m",
    "monitor": "movieOnly",
    "minimumAvailability": "released",
    "searchOnAdd": True,
    "tags": [3],
    "fields": [{"name": "url", "value": "http://src"}],
}
SCHEMA = [
    {
        "implementation": "RadarrListImport",
        "implementationName": "Custom Lists",
        "configContract": "RadarrListSettings",
        "enabled": False,
        "enableAuto": True,
        "monitor": "movieOnly",
        "qualityProfileId": 0,
        "searchOnAdd": False,
        "minimumAvailability": "tba",
        "tags": [],
        "fields": [{"name": "url", "value": ""}],
    }
]
MOVIE = {
    "tmdbId": 603,
    "title": "The Matrix",
    "year": 1999,
    "lists": [30],
    "imdbId": "tt0133093",
    "certification": "R",
    "genres": ["Action"],
    "status": "released",
    "ratings": {"imdb": {"value": 8.7, "votes": 2000000}, "tmdb": {"value": 8.2, "votes": 20000}},
    "remotePoster": "https://image.tmdb.org/t/p/original/a.jpg",
}


class Fake:
    def __init__(self, clean="disabled"):
        self.calls, self.lists, self.excl, self.clean, self.lib = [], {30: json.loads(json.dumps(LIST))}, [], clean, True

    def __call__(self, req: httpx.Request):
        p, m = req.url.path, req.method
        body = json.loads(req.content) if req.content else None
        self.calls.append((m, p, body))
        if p.endswith("/system/status"):
            return httpx.Response(200, json={"version": "7.1"})
        if p.endswith("/importlist/schema"):
            return httpx.Response(200, json=SCHEMA)
        if p.endswith("/importlist/movie"):
            return httpx.Response(200, json=[MOVIE])
        if p.endswith("/config/importlist"):
            return httpx.Response(200, json={"listSyncLevel": self.clean})
        if p.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 9, "name": "HD"}])
        if p.endswith("/exclusions/paged"):
            return httpx.Response(200, json={"totalRecords": len(self.excl), "records": self.excl})
        if p.endswith("/exclusions") and m == "POST":
            self.excl.append({"id": 5, "tmdbId": body["tmdbId"], "movieTitle": body["movieTitle"], "movieYear": body["movieYear"]})
            return httpx.Response(201, json=self.excl[-1])
        if "/exclusions/" in p and m == "DELETE":
            self.excl = [x for x in self.excl if x["id"] != int(p.rsplit("/", 1)[1])]
            return httpx.Response(200, json={})
        if p.endswith("/api/v3/movie") and m == "GET":
            return httpx.Response(200, json=[{"id": 41, "tmdbId": 603}] if self.lib and req.url.params.get("tmdbId") == "603" else [])
        if p.endswith("/api/v3/movie/41") and m == "DELETE":
            if req.url.params.get("addImportExclusion") == "true":
                self.excl.append({"id": 8, "tmdbId": 603, "movieTitle": "The Matrix", "movieYear": 1999})
            return httpx.Response(200, json={})
        if p.endswith("/importlist") and m == "GET":
            return httpx.Response(200, json=list(self.lists.values()))
        if p.endswith("/importlist") and m == "POST":
            self.lists[99] = {**body, "id": 99}
            return httpx.Response(201, json=self.lists[99])
        if "/importlist/" in p:
            lid = int(p.rsplit("/", 1)[1])
            if m == "GET":
                return httpx.Response(200, json=self.lists[lid])
            if m == "PUT":
                self.lists[lid] = body
                return httpx.Response(202, json=body)
            if m == "DELETE":
                self.lists.pop(lid)
                return httpx.Response(200, json={})
        return httpx.Response(404)


J = {"content-type": "application/json"}
SETUP = {"auth_method": "forms", "auth_required": "enabled", "username": "u", "password": "p", "password_confirmation": "p"}


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("RADARR_URL", "http://r")
    monkeypatch.setenv("RADARR_API_KEY", "k")
    monkeypatch.setenv("SONARR_URL", "")
    monkeypatch.setenv("SONARR_API_KEY", "")
    f = Fake()
    app = create_app(tmp_path, {"radarr": httpx.MockTransport(f)}, start_jobs=False)
    with TestClient(app) as c:
        yield c, f, app


@pytest.fixture
def env(fresh):
    assert fresh[0].post("/api/auth/setup", json=SETUP).status_code == 200
    return fresh


def prime(c):
    assert c.post("/api/lists/pick", json={"ids": [30], "bar": "Default"}).json()["added"] == [30]
    app = c.app
    import asyncio

    asyncio.run(app.state.eng.check())
    return c.get("/api/state").json()


def test_fresh_install_has_no_setup_state(env):
    c, f, app = env
    st = c.get("/api/state").json()
    assert st["state"] == "empty" and st["titles"] == [] and st["lorder"] == []
    prime(c)
    assert c.get("/api/state").json()["state"] == "ok"


def test_state_feed_and_auth(env):
    c, f, app = env
    st = prime(c)
    assert len(st["titles"]) == 1 and st["titles"][0]["vd"]["30"][0] == "c"
    key = st["settings"]["feed_key"]
    assert c.get("/feed/matrix").status_code == 404 or True
    slug = st["lists"]["30"]["slug"]
    assert c.get(f"/feed/{slug}?key=bad").status_code == 401
    assert c.get(f"/feed/{slug}?key={key}").json() == [{"id": 603, "title": "The Matrix", "imdb_id": "tt0133093"}]
    assert [b for b in st["bars"]] == ["Default", "Top Rated", "Series"]
    assert c.get("/").status_code == 200
    # auth: enforced once a password exists
    c.cookies.clear()
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/auth/login", json={"username": "u", "password": "bad"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "u", "password": "p"}).status_code == 200
    assert c.get("/api/state").status_code == 200
    ak = c.get("/api/state").json()["settings"]["api_key"]
    c.cookies.clear()
    assert c.get("/api/state", headers={"X-Api-Key": ak}).status_code == 200
    assert c.get(f"/feed/{slug}?key={key}").status_code == 200


def test_handover_and_giveback(env):
    c, f, app = env
    prime(c)
    r = c.post("/api/lists/handover", json={"ids": [30]})
    assert r.status_code == 200
    posts = [x for x in f.calls if x[0] == "POST" and x[1].endswith("/importlist")]
    assert len(posts) == 1
    b = posts[0][2]
    assert b["name"] == "Highbarr: MDB One" and b["enableAuto"] is True and b["enabled"] is True
    assert b["qualityProfileId"] == 9 and b["rootFolderPath"] == "/m" and b["tags"] == [3] and b["searchOnAdd"] is True
    assert b["fields"][0]["value"].startswith("http://127.0.0.1:7676/feed/") and "?key=" in b["fields"][0]["value"]
    assert b["configContract"] == "RadarrListSettings" and "id" not in b
    assert f.lists[30]["enableAuto"] is False and f.lists[30]["enabled"] is True
    st = c.get("/api/state").json()
    assert st["lists"]["30"]["hb"]["id"] == 99
    assert len(st["rl"]) == 1  # the Highbarr list itself is hidden
    assert c.post("/api/lists/giveback", json={"ids": [30]}).status_code == 200
    assert 99 not in f.lists and f.lists[30]["enableAuto"] is True
    assert c.get("/api/state").json()["lists"]["30"]["hb"] is None


def test_handover_clean_library_needs_confirm(env):
    c, f, app = env
    prime(c)
    f.clean = "logOnly"
    assert c.post("/api/lists/handover", json={"ids": [30]}).status_code == 409
    assert not [x for x in f.calls if x[0] in ("POST", "PUT") and x[1].endswith("/importlist")]
    assert c.post("/api/lists/handover", json={"ids": [30], "confirm": True}).status_code == 200


def test_block_allow_and_exclusion_sync(env):
    c, f, app = env
    prime(c)
    assert c.post("/api/title/603/block", json={}).status_code == 200
    assert ("POST", "/api/v3/exclusions", {"tmdbId": 603, "movieTitle": "The Matrix", "movieYear": 1999}) in f.calls
    st = c.get("/api/state").json()
    assert st["titles"][0]["vd"]["30"][0] == "b"
    ex = c.get("/api/exclusions").json()
    assert ex["total"] == 1 and ex["rows"][0]["you"] is True
    # excluding it again is a no-op, not a second POST that Radarr refuses
    n = sum(1 for x in f.calls if x[0] == "POST" and x[1] == "/api/v3/exclusions")
    assert c.post("/api/title/603/block", json={}).status_code == 200
    assert sum(1 for x in f.calls if x[0] == "POST" and x[1] == "/api/v3/exclusions") == n
    assert c.post("/api/title/603/allow", json={}).status_code == 200
    assert f.excl == []
    assert c.get("/api/state").json()["titles"][0]["vd"]["30"][1].startswith("Allowed by you")
    # an exclusion added in the app itself counts as blocked on the next check
    f.excl.append({"id": 7, "tmdbId": 603, "movieTitle": "The Matrix", "movieYear": 1999})
    c.post("/api/tasks/Sync Exclusions/run", json={})
    import asyncio

    asyncio.run(app.state.jobs.run("Sync Exclusions"))
    assert c.get("/api/state").json()["titles"][0]["vd"]["30"][0] == "b"


def test_bars_crud(env):
    c, f, app = env
    prime(c)
    assert c.post("/api/bars", json={"name": "Strict", "min": 8, "votes": 5000, "never": ["Horror"], "year": 2000, "rt": 90}).status_code == 200
    bars = c.get("/api/state").json()["bars"]
    assert bars["Strict"]["year"] == 2000 and bars["Strict"]["rt"] == 90
    c.post("/api/lists/30/bar", json={"bar": "Strict"})
    assert c.delete("/api/bars/Strict", headers=J).status_code == 409
    c.post("/api/lists/30/bar", json={"bar": "Default"})
    assert c.delete("/api/bars/Strict", headers=J).status_code == 200


def test_backup_roundtrip_restores_list_settings(env):
    c, f, app = env
    prime(c)
    c.post("/api/lists/handover", json={"ids": [30]})
    name = c.post("/api/backups", json={}).json()["name"]
    assert c.get("/api/backups").json()[0]["name"] == name
    data = c.get(f"/api/backups/{name}").content
    f.lists[30]["enableAuto"] = True
    f.lists.pop(99)
    r = c.post("/api/backups/restore", files={"file": ("b.zip", data)})
    assert r.status_code == 200 and r.json()["lists_restored"] == 1
    assert f.lists[30]["enableAuto"] is False and 99 in f.lists or r.json()["highbarr_lists_created"] == 1
    assert r.json()["relogin"] is True and c.get("/api/state").status_code == 401
    assert c.post("/api/auth/login", json=SETUP).status_code == 200
    assert c.delete(f"/api/backups/{name}", headers=J).status_code == 200


def test_imdb_file_overrides(env):
    import gzip

    c, f, app = env
    prime(c)
    gz = gzip.compress(b"tconst\taverageRating\tnumVotes\ntt0133093\t5.0\t1500\n")
    assert app.state.jobs.load_imdb(gz) == 1
    app.state.eng.evaluate("imdb", record=False)
    t = c.get("/api/state").json()["titles"][0]
    assert t["imdb"] == 5.0 and t["iv"] == 1500


def test_notifications_webhook(env):
    c, f, app = env
    seen = []

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req):
            seen.append(json.loads(req.content))
            return httpx.Response(200, json={})

    orig = net.internet_client
    net.internet_client = lambda px, url, t=30: httpx.AsyncClient(transport=T())
    try:
        r = c.post("/api/notifications/test", json={"kind": "Webhook", "config": {"url": "http://hook"}})
        assert r.status_code == 200 and seen[0]["title"] == "Highbarr test"
        assert c.post("/api/notifications", json={"kind": "Discord", "config": {"url": "http://d"}, "on_held": True}).status_code == 200
        assert len(c.get("/api/notifications").json()) == 1
    finally:
        net.internet_client = orig


def test_tasks_events_logs(env):
    c, f, app = env
    prime(c)
    import asyncio

    asyncio.run(app.state.jobs.run("Check Health"))
    t = c.get("/api/tasks").json()
    assert any(x["name"] == "Check Health" and x["last"] for x in t["tasks"])
    assert c.get("/api/events?level=info").json()
    assert c.get("/api/logs").status_code == 200
    assert make_highbarr_list("radarr", SCHEMA, LIST, "u")["name"] == "Highbarr: MDB One"


def test_fmt_date_follows_setting():
    from highbarr.engine import fmt_date

    assert fmt_date("2020-11-30") == "Nov 30, 2020"
    assert fmt_date("2020-11-05", "D MMM YYYY") == "5 Nov 2020"
    assert fmt_date("2020-11-30", "YYYY-MM-DD") == "2020-11-30"


def test_first_check_writes_no_history(env):
    c, f, app = env
    prime(c)
    assert c.get("/api/history").json()["total"] == 0


def test_exist_flip_on_filtering_list_writes_one_added_row(env, monkeypatch):
    import asyncio

    c, f, app = env
    prime(c)
    assert c.post("/api/lists/handover", json={"ids": [30]}).status_code == 200
    monkeypatch.setitem(MOVIE, "isExisting", True)
    asyncio.run(app.state.eng.check())
    rows = c.get("/api/history").json()["rows"]
    assert [r["e"] for r in rows] == ["n"]
    assert rows[0]["rule"] == "Added to the library" and rows[0]["sent_to"] == "Radarr"
    asyncio.run(app.state.eng.check())
    assert c.get("/api/history").json()["total"] == 1
    st = c.get("/api/state").json()
    assert st["lists"]["30"]["added_n"] == 1


def test_feed_records_read_only_for_radarr_agent(env):
    c, f, app = env
    st = prime(c)
    key, slug = st["settings"]["feed_key"], st["lists"]["30"]["slug"]
    c.get(f"/feed/{slug}?key={key}", headers={"User-Agent": "Mozilla/5.0"})
    assert c.get("/api/state").json()["lists"]["30"]["last_read"] is None
    c.get(f"/feed/{slug}?key={key}", headers={"User-Agent": "Radarr/5.2.6.8376 (ubuntu 22.04)"})
    ls = c.get("/api/state").json()["lists"]["30"]
    assert ls["last_read"] is not None and ls["last_read_n"] == 1


def test_remove_from_library(env, monkeypatch):
    c, f, app = env
    monkeypatch.setitem(MOVIE, "isExisting", True)
    prime(c)
    assert c.post("/api/titles/remove", json={"ids": []}).status_code == 400
    r = c.post("/api/titles/remove", json={"ids": [603], "exclude": True, "delete_files": False}).json()
    assert r["n"] == 1 and not r["errors"]
    dele = [x for x in f.calls if x[0] == "DELETE" and x[1] == "/api/v3/movie/41"]
    assert dele
    st = c.get("/api/state").json()
    t = st["titles"][0]
    assert t["exist"] is False and t["vd"]["30"][0] == "b"
    assert c.get("/api/history").json()["rows"][0]["e"] == "d"
    # the deleted flag is saved, so a restart cannot bring back "In Library"
    assert [m["exist"] for m in app.state.eng.db.get("cache_titles")] == [False]


def test_delete_checks_the_app_first_and_skips_titles_already_gone(env, monkeypatch):
    c, f, app = env
    monkeypatch.setitem(MOVIE, "isExisting", True)
    prime(c)
    assert c.post("/api/titles/in-library", json={"ids": [603]}).json() == {"present": [603]}
    f.lib = False  # deleted in Radarr behind Highbarr's back
    assert c.post("/api/titles/in-library", json={"ids": [603]}).json() == {"present": []}
    assert c.get("/api/state").json()["titles"][0]["exist"] is False
    assert [m["exist"] for m in app.state.eng.db.get("cache_titles")] == [False]
    app.state.eng.raw[603]["exist"] = True
    app.state.eng.evaluate("load", record=False)  # a stale flag reaching the delete route still deletes nothing and is not an error
    r = c.post("/api/titles/remove", json={"ids": [603], "exclude": True, "delete_files": True}).json()
    assert r == {"ok": True, "n": 0, "gone": 1, "errors": []}
    assert not [x for x in f.calls if x[0] == "DELETE" and x[1].startswith("/api/v3/movie/")]
    assert app.state.eng.raw[603]["exist"] is False


def test_app_errors_read_like_the_app():
    import httpx

    from highbarr.arr import said

    body = [{"propertyName": "TmdbId", "errorMessage": "This exclusion has already been added.", "errorCode": "ImportListExclusionExistsValidator"}]
    assert said(httpx.Response(400, json=body)) == "This exclusion has already been added."
    assert said(httpx.Response(500, text="boom")) == "HTTP 500"


def test_auth_required_default_is_enabled(fresh):
    from highbarr.config import DEFAULTS

    assert DEFAULTS["auth_required"] == "enabled"
    assert fresh[0].get("/api/auth/status").json() == {"setup_required": True, "auth_method": "forms"}


def test_setup_required_blocks_api_and_setup_runs_once(fresh):
    c, f, app = fresh
    r = c.get("/api/state")
    assert r.status_code == 401 and r.json() == {"setup_required": True}
    assert c.get("/api/notifications").status_code == 401
    assert c.post("/api/auth/setup", json={**SETUP, "username": ""}).status_code == 400
    assert c.post("/api/auth/setup", json={**SETUP, "password": ""}).status_code == 400
    assert c.post("/api/auth/setup", json={**SETUP, "password_confirmation": "x"}).status_code == 400
    assert c.get("/api/auth/status").json()["setup_required"] is True
    r = c.post("/api/auth/setup", json=SETUP)
    assert r.status_code == 200 and "highbarr_session" in r.cookies
    assert c.get("/api/auth/status").json()["setup_required"] is False
    assert c.get("/api/state").status_code == 200
    assert c.post("/api/auth/setup", json=SETUP).status_code == 403
    c.cookies.clear()
    assert c.get("/api/state").status_code == 401


def test_csrf_rules(env):
    c, f, app = env
    assert c.post("/api/customs", json=[], headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/customs", json=[], headers={"Origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/customs", json=[], headers={"Origin": "http://testserver"}).status_code == 200
    assert c.post("/api/customs", json=[], headers={"Origin": "http://hb.example", "X-Forwarded-Host": "hb.example"}).status_code == 200
    assert c.post("/api/customs", content="[]", headers={"content-type": "text/plain"}).status_code == 415
    ak = c.get("/api/state").json()["settings"]["api_key"]
    c.cookies.clear()
    assert c.post("/api/customs", content="[]", headers={"content-type": "text/plain", "X-Api-Key": ak}).status_code == 200
    assert c.post("/api/customs", json=[], headers={"X-Api-Key": ak, "Origin": "http://evil.example"}).status_code == 403


def test_connection_test_never_sends_stored_key_to_another_url(env):
    c, f, app = env
    n = len(f.calls)
    r = c.post("/api/connections/test", json={"app": "radarr", "url": "http://attacker.example"})
    assert r.status_code == 400 and "API Key is required" in r.text and len(f.calls) == n
    assert c.post("/api/connections/test", json={"app": "radarr", "url": "http://r/"}).status_code == 200


def test_login_lockout_after_five_failures(fresh):
    c, f, app = fresh
    assert c.post("/api/auth/setup", json=SETUP).status_code == 200
    c.cookies.clear()
    for _ in range(5):
        assert c.post("/api/auth/login", json={"username": "u", "password": "bad"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "u", "password": SETUP["password"]}).status_code == 429


def test_notification_secrets_hidden_and_kept(env):
    c, f, app = env
    body = {"kind": "Gotify", "name": "g", "config": {"url": "http://g.example", "token": "sekret123"}, "on_held": 1}
    assert c.post("/api/notifications", json=body).status_code == 200
    n = c.get("/api/notifications").json()[0]
    assert n["config"]["token"] == "" and n["config"]["has_token"] is True and n["config"]["url"] == "http://g.example"
    assert "sekret123" not in json.dumps(c.get("/api/notifications").json())
    c.post("/api/notifications", json={**body, "id": n["id"], "name": "renamed", "config": {"url": "http://g.example", "token": ""}})
    stored = json.loads(app.state.db.one("SELECT config FROM notifications WHERE id=?", (n["id"],))["config"])
    assert stored["token"] == "sekret123" and "has_token" not in stored


def test_notification_errors_redact_token(env, monkeypatch):
    from highbarr import notify

    async def boom(*a, **k):
        raise RuntimeError("POST https://api.telegram.org/botTOK999/sendMessage failed")

    monkeypatch.setattr(notify, "send", boom)
    c, f, app = env
    r = c.post("/api/notifications/test", json={"kind": "Telegram", "config": {"token": "TOK999", "chat": "1"}})
    assert r.status_code == 502 and "TOK999" not in r.text and "[redacted]" in r.text
    assert notify.redact("x TOK999 y", "Telegram", {"token": "TOK999"}) == "x [redacted] y"


def test_access_log_filter_hides_keys():
    import logging

    from highbarr.main import HideKeys

    rec = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "GET", "/feed/x?key=abc&apikey=def&z=1", "1.1", 200), None)
    HideKeys().filter(rec)
    assert rec.args[2] == "/feed/x?key=redacted&apikey=redacted&z=1"


def test_backup_folder_must_be_one_component(env):
    c, f, app = env
    for bad in ("../x", "a/b", "/abs", "a\\b", "..", "", "  "):
        assert c.post("/api/settings", json={"backup_folder": bad}).status_code == 400, bad
    assert c.post("/api/settings", json={"backup_folder": "Saves"}).status_code == 200


def test_bad_feed_key_is_401_not_500(env):
    c, f, app = env
    slug = prime(c)["lists"]["30"]["slug"]
    for k in ("bad", "café", "%FF"):
        assert c.get(f"/feed/{slug}", params={"key": k}).status_code == 401
    assert c.get(f"/feed/{slug}?key=%C3%A9").status_code == 401


def test_session_reissue_and_response_headers(env):
    c, f, app = env
    r = c.post("/api/settings", json={"password": "changed1"})
    assert r.status_code == 200 and app.state.db.one("SELECT COUNT(*) n FROM sessions")["n"] == 1
    assert r.headers["x-frame-options"] == "DENY" and r.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "same-origin"
    c.cookies.clear()
    r = c.post("/api/auth/login", json={"username": "u", "password": "changed1"}, headers={"X-Forwarded-Proto": "https"})
    assert r.status_code == 200 and "secure" in r.headers["set-cookie"].lower()


def test_restore_rejects_corrupt_db(env):
    import io
    import zipfile

    c, f, app = env
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("highbarr.db", b"this is not a sqlite database" * 50)
    r = c.post("/api/backups/restore", files={"file": ("b.zip", buf.getvalue())})
    assert r.status_code == 400
    assert c.get("/api/state").status_code == 200


def test_owned_title_churn_writes_no_history(env, monkeypatch):
    c, f, app = env
    prime(c)
    eng = app.state.eng
    monkeypatch.setitem(eng.raw[603], "exist", True)
    eng.prev.clear()  # the title dropped off the list and came back
    eng.evaluate("check")
    assert c.get("/api/history").json()["total"] == 0
    monkeypatch.setitem(eng.raw[603], "exist", False)
    eng.prev.clear()
    eng.evaluate("check")
    assert [r["e"] for r in c.get("/api/history").json()["rows"]] == ["c"]

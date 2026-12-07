import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from highbarr import net, sources
from highbarr.arr import Arr
from highbarr.db import DB
from highbarr.main import create_app

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>The Matrix (1999)</title><link>https://www.imdb.com/title/tt0133093/</link><guid>x1</guid></item>
<item><title>Dune</title><description><![CDATA[<a href="https://www.themoviedb.org/movie/438631-dune">tmdb</a>]]></description></item>
<item><title>Heat (1995)</title><description>no ids here</description></item>
<item><title>Some Show</title><description>tvdb_id: 81189 and https://thetvdb.com/?tab=series&amp;id=81189</description></item>
</channel></rss>"""
ATOM = """<feed><entry><title>Alien (1979)</title><link href="https://www.imdb.com/title/tt0078748/"/></entry></feed>"""


def test_rss_id_extraction():
    got = sources.parse_rss(RSS)
    assert got[0] == {"imdb": "tt0133093", "title": "The Matrix", "year": 1999}
    assert got[1]["tmdb"] == 438631 and got[1]["title"] == "Dune"
    assert got[2] == {"title": "Heat", "year": 1995}
    assert got[3]["tvdb"] == 81189
    assert sources.parse_rss(ATOM)[0]["imdb"] == "tt0078748"
    assert sources.parse_any(RSS, "auto", "radarr")[0]["imdb"] == "tt0133093"


def test_text_and_csv_parsing():
    txt = "# my list\ntt0133093\n603\nhttps://www.themoviedb.org/movie/438631\nHeat (1995)\nBlade Runner,1982\n\n"
    got = sources.parse_text(txt, "radarr")
    assert got[0] == {"imdb": "tt0133093"}
    assert got[1] == {"tmdb": 603}
    assert got[2] == {"tmdb": 438631}
    assert got[3] == {"title": "Heat", "year": 1995}
    assert got[4] == {"title": "Blade Runner", "year": 1982}
    assert sources.parse_text("603", "sonarr") == [{"tvdb": 603}]
    csv_text = 'Const,Title,Year\ntt0133093,"The Matrix, Reloaded",2003\ntt0078748,Alien,1979\n'
    got = sources.parse_text(csv_text, "radarr")
    assert [g["imdb"] for g in got] == ["tt0133093", "tt0078748"]
    assert got[0]["title"] == "The Matrix, Reloaded" and got[0]["year"] == 2003


def test_stevenlu_json_autodetected():
    data = [{"title": "Heat", "imdb_id": "tt0113277", "poster_url": "https://x/p.jpg"}, {"title": "Bad", "imdb_id": "nope", "poster_url": ""}]
    assert sources.parse_json(data) == [{"imdb": "tt0113277", "title": "Heat"}]
    assert sources.parse_any(json.dumps(data), "auto", "radarr") == [{"imdb": "tt0113277", "title": "Heat"}]


def test_field_mapped_json():
    data = {"data": {"results": [{"ids": {"tmdb": 603}, "name": "The Matrix", "released": "1999-03-31"},
                                  {"ids": {"imdb": "tt0113277"}, "name": "Heat", "released": "1995-12-15"},
                                  {"name": "Alien (1979)"}]}}
    m = {"path": "data.results", "id": "ids.tmdb", "title": "name", "year": "released"}
    got = sources.parse_json(data, "radarr", m)
    assert got[0] == {"tmdb": 603, "title": "The Matrix", "year": 1999}
    assert got[2] == {"title": "Alien", "year": 1979}
    got = sources.parse_json(data, "radarr", {**m, "id": "ids.imdb"})
    assert got[1]["imdb"] == "tt0113277"
    assert sources.parse_json(data, "sonarr", {"path": "data.results", "id": "ids.tmdb"})[0] == {"tvdb": 603}
    with pytest.raises(ValueError):
        sources.parse_json(data, "radarr", {"path": "data.nothing"})


def lookup_transport(calls, miss=()):
    def h(req: httpx.Request):
        term = req.url.params["term"]
        calls.append(term)
        if term in miss:
            return httpx.Response(200, json=[])
        n = abs(hash(term)) % 100000 + 1
        return httpx.Response(200, json=[{"tmdbId": n, "title": term, "year": 2000, "id": 0}])
    return httpx.MockTransport(h)


def test_title_resolution_cache_and_cap(tmp_path):
    db = DB(tmp_path / "t.db")
    calls: list[str] = []
    a = Arr("radarr", "http://r", "k", lookup_transport(calls, miss=("Nothing 2001",)))
    ents = [{"title": "Alpha", "year": 2000}, {"title": "Beta", "year": 2000}, {"title": "Nothing", "year": 2001}, {"tmdb": 5}]

    async def run():
        b1 = {"left": 2}
        first = await sources.resolve(db, a, ents, b1)
        b2 = {"left": 2}
        second = await sources.resolve(db, a, ents, b2)
        b3 = {"left": 2}
        third = await sources.resolve(db, a, ents, b3)
        return first, second, third, b1, b2, b3

    first, second, third, b1, b2, b3 = asyncio.run(run())
    assert len(calls) == 4  # each distinct term looked up exactly once, the miss included
    assert calls[:2] == ["Alpha 2000", "Beta 2000"] and b1["left"] == 0 and b1["deferred"] == 2
    assert len(first) == 2 and len(second) == 3 and len(third) == 3  # Nothing 2001 stays unresolved, never looked up again
    assert b3["left"] == 2


def test_default_cap_is_fifty():
    assert sources.LOOKUP_CAP == 50 and sources.MIN_INTERVAL == 6 * 3600
    assert sources.MIN_INTERVAL <= sources.next_fetch(0) <= sources.MIN_INTERVAL + 1800


SCHEMA = [{"implementation": "RadarrListImport", "implementationName": "Custom Lists", "listType": "advanced", "configContract": "RadarrListSettings", "enabled": False,
           "enableAuto": True, "monitor": "movieOnly", "qualityProfileId": 0, "searchOnAdd": False, "minimumAvailability": "tba", "tags": [],
           "fields": [{"name": "url", "value": ""}]},
          {"implementation": "TMDbPopularImport", "implementationName": "TMDb Popular", "listType": "tmdb", "configContract": "TMDbPopularSettings",
           "enabled": False, "enableAuto": True, "tags": [],
           "fields": [{"name": "minVoteAverage", "label": "Minimum Vote Average", "helpText": "Filter by vote average", "type": "textbox", "value": "5"}]}]


class FakeRadarr:
    def __init__(self):
        self.calls, self.lists, self.lookups = [], {}, []
        self.actions, self.test_errors, self.tags = [], None, {}

    def __call__(self, req: httpx.Request):
        p, m = req.url.path, req.method
        body = json.loads(req.content) if req.content else None
        self.calls.append((m, p, body))
        if p.endswith("/system/status"):
            return httpx.Response(200, json={"version": "7.1"})
        if p.endswith("/rootfolder"):
            return httpx.Response(200, json=[{"path": "/movies"}, {"path": "/more"}])
        if p.endswith("/tag"):
            if m == "POST":
                self.tags[body["label"]] = 70 + len(self.tags)
                return httpx.Response(201, json={"id": self.tags[body["label"]], "label": body["label"]})
            return httpx.Response(200, json=[{"id": v, "label": k} for k, v in self.tags.items()])
        if p.endswith("/importlist/test"):
            if self.test_errors:
                return httpx.Response(400, json=[{"propertyName": "Url", "errorMessage": e} for e in self.test_errors])
            return httpx.Response(200, json={})
        if "/importlist/action/" in p:
            name = p.rsplit("/", 1)[1]
            self.actions.append((name, dict(req.url.params)))
            if name == "startOAuth":
                return httpx.Response(200, json={"oauthUrl": "https://trakt.example.org/authorize", "state": "s1"})
            return httpx.Response(200, json={"accessToken": "tok", "refreshToken": "ref", "expires": "2030-01-01T00:00:00Z", "authUser": "someone"})
        if p.endswith("/importlist/schema"):
            return httpx.Response(200, json=json.loads(json.dumps(SCHEMA)))
        if p.endswith("/importlist/movie"):
            return httpx.Response(200, json=[])
        if p.endswith("/config/importlist"):
            return httpx.Response(200, json={"listSyncLevel": "disabled"})
        if p.endswith("/qualityprofile"):
            return httpx.Response(200, json=[{"id": 9, "name": "HD"}])
        if p.endswith("/exclusions/paged"):
            return httpx.Response(200, json={"totalRecords": 0, "records": []})
        if p.endswith("/movie/lookup"):
            term = req.url.params["term"]
            self.lookups.append(term)
            if term.startswith("tmdb:"):
                n = int(term[5:])
                return httpx.Response(200, json=[{"tmdbId": n, "title": f"Movie {n}", "year": 2001, "imdbId": f"tt{n:07d}", "status": "released", "genres": ["Drama"],
                                                  "certification": "PG-13", "runtime": 100, "ratings": {"imdb": {"value": 8.0, "votes": 90000}, "tmdb": {"value": 8.0, "votes": 9000}}}])
            return httpx.Response(200, json=[])
        if p.endswith("/importlist") and m == "GET":
            return httpx.Response(200, json=list(self.lists.values()))
        if p.endswith("/importlist") and m == "POST":
            lid = 40 + len(self.lists)
            self.lists[lid] = {**body, "id": lid}
            return httpx.Response(201, json=self.lists[lid])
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


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RADARR_URL", "http://r")
    monkeypatch.setenv("RADARR_API_KEY", "k")
    monkeypatch.setenv("SONARR_URL", "")
    monkeypatch.setenv("SONARR_API_KEY", "")
    monkeypatch.setattr(net, "_last", {})
    monkeypatch.setattr(net, "_cool", {})
    monkeypatch.setattr(net, "_locks", {})

    async def fake_sleep(s):
        return None
    monkeypatch.setattr(net, "_sleep", fake_sleep)
    f = FakeRadarr()
    app = create_app(tmp_path, {"radarr": httpx.MockTransport(f)}, start_jobs=False)
    with TestClient(app) as c:
        assert c.post("/api/auth/setup", json={"auth_method": "forms", "auth_required": "enabled", "username": "u", "password": "p", "password_confirmation": "p"}).status_code == 200
        yield c, f, app


def test_native_type_post_body_has_auto_add_off(env):
    c, f, app = env
    sch = c.get("/api/schema").json()["radarr"]
    pop = next(s for s in sch if s["name"] == "TMDb Popular")
    assert pop["listType"] == "tmdb" and pop["fields"][0]["help"] == "Filter by vote average"
    r = c.post("/api/lists/add", json={"app": "radarr", "implementation": "TMDbPopularImport", "name": "Popular", "fields": {"minVoteAverage": "7"},
                                       "qualityProfileId": 9, "rootFolderPath": "/m"})
    assert r.status_code == 200, r.text
    posts = [x for x in f.calls if x[0] == "POST" and x[1].endswith("/importlist")]
    src, hb = posts[0][2], posts[1][2]
    assert src["name"] == "Popular (Highbarr source)" and src["enableAuto"] is False and src["enabled"] is True
    assert src["fields"][0]["value"] == "7" and src["qualityProfileId"] == 9
    assert hb["name"] == "Highbarr: Popular (Highbarr source)" and hb["enableAuto"] is True and "/feed/" in hb["fields"][0]["value"]
    st = c.get("/api/state").json()
    assert len(st["lists"]) == 1 and next(iter(st["lists"].values()))["hb"]["id"] == 41  # taken over like a picked list


def test_native_url_source_goes_through_polite_get(env, monkeypatch):
    c, f, app = env
    seen = []
    real = sources.polite_get

    async def spy(px, url, **kw):
        seen.append((url, kw.get("conditional_key")))
        return await real(px, url, **kw)
    monkeypatch.setattr(sources, "polite_get", spy)
    served = []

    def feed(req: httpx.Request):
        served.append(dict(req.headers))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text="603\n604\n", headers={"ETag": '"v1"', "Content-Type": "text/plain"})
    monkeypatch.setattr(net, "internet_client", lambda px, url, t=60: httpx.AsyncClient(transport=httpx.MockTransport(feed)))

    r = c.post("/api/sources/add", json={"app": "radarr", "kind": "text", "name": "My Text", "url": "https://lists.example.org/a.txt", "qualityProfileId": 9, "rootFolderPath": "/m"})
    assert r.status_code == 200, r.text
    uid = r.json()["uid"]
    hb = [x for x in f.calls if x[0] == "POST" and x[1].endswith("/importlist")][0][2]
    assert hb["name"] == "Highbarr: My Text" and hb["enableAuto"] is True and hb["qualityProfileId"] == 9 and hb["rootFolderPath"] == "/m"
    eng = app.state.eng
    asyncio.run(eng.check())
    assert seen == [("https://lists.example.org/a.txt", f"src:{uid}")]  # never raw httpx
    assert sorted(f.lookups) == ["tmdb:603", "tmdb:604"]
    st = c.get("/api/state").json()
    assert {t["t"] for t in st["titles"]} == {"Movie 603", "Movie 604"}
    slug = st["lists"][str(uid)]["slug"]
    key = st["settings"]["feed_key"]
    assert {x["id"] for x in c.get(f"/feed/{slug}?key={key}").json()} == {603, 604}
    # inside the 6 hour floor nothing is refetched or looked up again
    asyncio.run(eng.check())
    assert len(seen) == 1 and len(f.lookups) == 2
    # past the floor the fetch is conditional and a 304 keeps the cached entries
    app.state.db.x("UPDATE sources SET next_fetch=0")
    asyncio.run(eng.check())
    assert len(seen) == 2 and served[-1].get("if-none-match") == '"v1"'
    assert len(f.lookups) == 2 and len(c.get("/api/state").json()["titles"]) == 2


def test_source_add_validates(env):
    c, f, app = env
    assert c.post("/api/sources/add", json={"app": "radarr", "kind": "text", "name": "x", "url": "ftp://nope"}).status_code == 400
    assert c.post("/api/sources/add", json={"app": "sonarr", "kind": "text", "name": "x", "url": "https://a.example.org/"}).status_code == 400


def test_list_options_root_folders(env):
    c, f, app = env
    assert c.get("/api/lists/options").json() == {"radarr": {"rootFolders": ["/movies", "/more"]}}


def test_core_fields_and_rating_profile_pass_through(env, monkeypatch):
    c, f, app = env
    seen = {}
    real = app.state.eng.take_over

    async def spy(uids, bar):
        seen["bar"] = bar
        return await real(uids, bar)
    monkeypatch.setattr(app.state.eng, "take_over", spy)
    r = c.post("/api/lists/add", json={"app": "radarr", "implementation": "TMDbPopularImport", "name": "Popular", "fields": {}, "qualityProfileId": 9,
                                       "rootFolderPath": "/more", "monitor": "movieAndCollection", "minimumAvailability": "released", "searchOnAdd": True,
                                       "tags": "kids, new", "bar": "Strict"})
    assert r.status_code == 200, r.text
    src = [x for x in f.calls if x[0] == "POST" and x[1].endswith("/importlist")][0][2]
    assert src["rootFolderPath"] == "/more" and src["monitor"] == "movieAndCollection" and src["minimumAvailability"] == "released"
    assert src["searchOnAdd"] is True and src["tags"] == [70, 71]
    assert seen["bar"] == "Strict"


def test_native_source_carries_core_fields_and_bar(env, monkeypatch):
    c, f, app = env
    monkeypatch.setattr(net, "internet_client", lambda px, url, t=60: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="603\n"))))
    seen = {}
    real = app.state.eng.add_source

    async def spy(a, name, cfg, bar="Default"):
        seen["bar"] = bar
        return await real(a, name, cfg, bar)
    monkeypatch.setattr(app.state.eng, "add_source", spy)
    r = c.post("/api/sources/add", json={"app": "radarr", "kind": "text", "name": "T", "url": "https://lists.example.org/a.txt", "qualityProfileId": 9, "rootFolderPath": "/more",
                                         "monitor": "none", "minimumAvailability": "inCinemas", "searchOnAdd": True, "tags": "kids", "bar": "Strict"})
    assert r.status_code == 200, r.text
    hb = [x for x in f.calls if x[0] == "POST" and x[1].endswith("/importlist")][0][2]
    assert hb["rootFolderPath"] == "/more" and hb["monitor"] == "none" and hb["minimumAvailability"] == "inCinemas" and hb["searchOnAdd"] is True and hb["tags"] == [70]
    assert seen["bar"] == "Strict"


def test_lists_test_for_arr_type(env):
    c, f, app = env
    body = {"app": "radarr", "implementation": "TMDbPopularImport", "name": "P", "fields": {"minVoteAverage": "7"}, "rootFolderPath": "/more"}
    assert c.post("/api/lists/test", json=body).json() == {"ok": True, "messages": []}
    sent = [x for x in f.calls if x[1].endswith("/importlist/test")][0][2]
    assert sent["rootFolderPath"] == "/more" and sent["fields"][0]["value"] == "7"
    f.test_errors = ["Unable to connect"]
    assert c.post("/api/lists/test", json=body).json() == {"ok": False, "messages": ["Unable to connect"]}


def test_lists_test_for_highbarr_source(env, monkeypatch):
    c, f, app = env
    seen = []
    real = sources.polite_get

    async def spy(px, url, **kw):
        seen.append(url)
        return await real(px, url, **kw)
    monkeypatch.setattr(sources, "polite_get", spy)
    monkeypatch.setattr(net, "internet_client", lambda px, url, t=60: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="603\nHeat (1995)\n"))))
    r = c.post("/api/lists/test", json={"app": "radarr", "kind": "text", "url": "https://lists.example.org/a.txt"}).json()
    assert r["ok"] and r["message"] == "Found 2 titles, 1 with ids" and seen == ["https://lists.example.org/a.txt"]
    assert c.post("/api/lists/test", json={"app": "radarr", "kind": "text", "url": "ftp://x"}).json()["ok"] is False


def test_oauth_start_and_token_proxy(env):
    c, f, app = env
    base = {"app": "radarr", "implementation": "TMDbPopularImport", "name": "P", "fields": {}}
    st = c.post("/api/lists/oauth/start", json={**base, "callbackUrl": "http://hb/oauth.html"}).json()
    assert st["oauthUrl"].startswith("https://trakt.example.org")
    tok = c.post("/api/lists/oauth/token", json={**base, "queryParams": {**st, "code": "abc"}}).json()
    assert tok["accessToken"] == "tok" and tok["authUser"] == "someone"
    assert f.actions[0] == ("startOAuth", {"callbackUrl": "http://hb/oauth.html"})
    assert f.actions[1][0] == "getOAuthToken" and f.actions[1][1]["code"] == "abc" and f.actions[1][1]["state"] == "s1"


def test_oauth_callback_page_is_open(env):
    c, f, app = env
    r = c.get("/oauth.html")
    assert r.status_code == 200 and "postMessage" in r.text

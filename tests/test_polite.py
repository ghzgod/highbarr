import time
from email.utils import formatdate

import httpx
import pytest

from highbarr import net, ratings
from highbarr.db import DB


@pytest.fixture
def slept(monkeypatch):
    """No real waiting: record sleeps, and serve every internet call from the handler set on the fixture."""
    class Calls(list):
        serve = None

    calls = Calls()

    async def fake(secs):
        calls.append(secs)

    monkeypatch.setattr(net, "_sleep", fake)
    monkeypatch.setattr(net, "_last", {})
    monkeypatch.setattr(net, "_cool", {})
    monkeypatch.setattr(net, "_locks", {})

    def serve(handler):
        monkeypatch.setattr(net, "internet_client", lambda px, url, t=60: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    calls.serve = serve
    return calls


def sp(imdb, by, score, t=None):
    b = {"imdb": {"value": imdb}, "by": {"value": "http://www.wikidata.org/entity/" + by}, "score": {"value": score}}
    if t:
        b["t"] = {"value": t}
    return b


def test_parse_sparql_rules():
    data = {"results": {"bindings": [
        sp("tt1", ratings.RT_Q, "91%", "2020-01-01T00:00:00Z"),
        sp("tt1", ratings.RT_Q, "88%", "2023-05-01T00:00:00Z"),
        sp("tt1", ratings.RT_Q, "5.6/10", "2024-01-01T00:00:00Z"),
        sp("tt1", ratings.MC_Q, "74/100"),
        sp("tt2", ratings.RT_Q, "70%"),
        sp("tt2", ratings.RT_Q, "99%", "2001-01-01T00:00:00Z"),
        sp("tt2", ratings.MC_Q, "150/100"),
        sp("tt3", ratings.RT_Q, "5.6/10"),
    ]}}
    out = ratings.parse_sparql(data, ["tt1", "tt2", "tt3", "tt4"])
    assert out["tt1"] == {"rt": 88, "mc": 74}
    assert out["tt2"] == {"rt": 99, "mc": None}
    assert out["tt3"] == {"rt": None, "mc": None}
    assert out["tt4"] == {"rt": None, "mc": None}


def test_cache_freshness_rule(tmp_path):
    db = DB(tmp_path / "t.db")
    now = time.time()
    db.many("INSERT INTO ext_ratings(imdb,rt,mc,ts) VALUES(?,?,?,?)", [("tt1", 80, None, now - 3600), ("tt2", None, None, now - 8 * 86400)])
    assert ratings.stale_ids(db, ["tt1", "tt2", "tt3"], now) == ["tt2", "tt3"]
    ratings.store(db, ["tt3"], {}, now)  # a miss is cached with nulls
    assert ratings.stale_ids(db, ["tt1", "tt3"], now) == []
    titles = [{"app": "radarr", "imdbId": "tt1", "rt": 0, "mc": 5}, {"app": "radarr", "imdbId": "tt9", "rt": 50, "mc": 50},
              {"app": "radarr", "imdbId": "", "rt": 0, "mc": 0}, {"app": "sonarr", "imdbId": "tt8", "rt": 0, "mc": 0}]
    assert ratings.wanted_ids(titles) == ["tt1"]


def test_merge_rule():
    m = {"rt": 0, "mc": 61}
    ratings.merge(m, (90, 70))
    assert m["rt"] == 90 and m["rts"] == "Wikidata" and m["mc"] == 61 and "mcs" not in m
    m2 = {"rt": 40, "mc": 0}
    ratings.merge(m2, (90, 70))
    assert m2["rt"] == 40 and "rts" not in m2 and m2["mc"] == 70 and m2["mcs"] == "Wikidata"
    m3 = {"rt": 0, "mc": 0}
    ratings.merge(m3, (None, None))
    assert m3 == {"rt": 0, "mc": 0}


async def test_fetch_wikidata_batches_and_posts(slept):
    seen = []

    def handler(req):
        seen.append((req.method, str(req.url), req.headers["accept"], req.content.decode()))
        return httpx.Response(200, json={"results": {"bindings": [sp("tt0000001", ratings.RT_Q, "77%")]}})
    slept.serve(handler)
    ids = [f"tt{i:07d}" for i in range(1, 152)]
    out = await ratings.fetch_wikidata({}, ids)
    assert len(seen) == 2 and seen[0][0] == "POST" and seen[0][2] == "application/sparql-results+json"
    assert seen[0][1] == ratings.ENDPOINT and seen[0][3].startswith("query=")
    assert out["tt0000001"] == {"rt": 77, "mc": None} and len(out) == 151
    assert slept and slept[0] >= 1.5  # the 2 s Wikidata gap applied between the two batches


async def test_backoff_honors_retry_after(slept):
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        return httpx.Response(429, headers={"Retry-After": "7"}) if n["c"] < 3 else httpx.Response(200, text="ok")
    slept.serve(handler)
    r = await net.polite_get({}, "https://example.org/x")
    assert r.text == "ok" and n["c"] == 3
    assert [round(x) for x in slept if x > 3] == [7, 7]


async def test_backoff_exponential_then_raises(slept):
    def handler(req):
        return httpx.Response(503)
    slept.serve(handler)
    with pytest.raises(httpx.HTTPStatusError):
        await net.polite_get({}, "https://example.org/y")
    waits = [x for x in slept if x > 1.5]
    assert len(waits) == 3 and 2 <= waits[0] < 3.1 and 4 <= waits[1] < 5.1 and 8 <= waits[2] < 9.1


async def test_network_error_retried(slept):
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        if n["c"] == 1:
            raise httpx.ConnectError("down")
        return httpx.Response(200, text="up")
    slept.serve(handler)
    assert (await net.polite_get({}, "https://example.org/z")).text == "up"


def test_retry_after_parsing():
    assert net.retry_after("30") == 30
    assert net.retry_after("999999") == net.RETRY_AFTER_CAP
    assert 100 < net.retry_after(formatdate(time.time() + 120, usegmt=True)) <= 121
    assert net.retry_after("nonsense") is None


async def test_conditional_304_sentinel(slept, tmp_path):
    db = DB(tmp_path / "c.db")
    sent = []

    def handler(req):
        sent.append(dict(req.headers))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text="data", headers={"ETag": '"v1"', "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"})
    slept.serve(handler)
    first = await net.polite_get({}, "https://example.org/f", conditional_key="f", db=db)
    assert first.text == "data" and "if-none-match" not in sent[0]
    second = await net.polite_get({}, "https://example.org/f", conditional_key="f", db=db)
    assert second is net.NOT_MODIFIED
    assert sent[1]["if-modified-since"] == "Wed, 01 Jan 2025 00:00:00 GMT"


def test_user_agent_has_version():
    assert net.UA.startswith("Highbarr/") and "github.com/ghzgod/highbarr" in net.UA

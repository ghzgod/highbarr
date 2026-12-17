import asyncio

import httpx
import pytest
from test_core import MOVIE, prime

from highbarr.arr import Arr, ArrError
from highbarr.engine import NATIVE_BASE


def run(coro):
    return asyncio.run(coro)


def test_giveback_restores_original_auto_add(env):
    c, f, app = env
    f.lists[30]["enableAuto"] = False
    prime(c)
    assert c.post("/api/lists/handover", json={"ids": [30]}).status_code == 200
    assert c.post("/api/lists/giveback", json={"ids": [30]}).status_code == 200
    assert f.lists[30]["enableAuto"] is False and f.lists[30]["enabled"] is True


def test_user_recheck_bypasses_sticky_off(env, monkeypatch):
    c, f, app = env
    eng = app.state.eng
    monkeypatch.setitem(MOVIE, "genres", ["Reality"])
    prime(c)
    assert eng.vd[(30, 603)][0] == "h"
    eng.save_settings({"recheck": False})
    monkeypatch.setitem(MOVIE, "genres", ["Action"])
    run(eng.check())
    assert eng.vd[(30, 603)][1] == "Rejected, re-check is off"
    run(eng.recheck([603]))  # the fake has no lookup route; the genre already changed in raw, so only the sticky hold can keep it rejected
    assert eng.vd[(30, 603)][1] != "Rejected, re-check is off"


def test_settings_change_updates_prev_and_verdicts(env):
    c, f, app = env
    eng = app.state.eng
    prime(c)
    eng.bars["Default"] = {**eng.bars["Default"], "nevertitle": ["Matrix"]}
    eng.evaluate("settings", record=False)
    assert eng.vd[(30, 603)][0] == "h" and eng.prev[(30, 603)][0] == "h"
    assert eng.db.one("SELECT v FROM verdicts WHERE list_uid=30 AND uid=603")["v"] == "h"
    assert c.get("/api/history").json()["total"] == 0


def test_failed_refresh_does_not_stamp_last_checked(env):
    c, f, app = env
    eng = app.state.eng
    prime(c)
    first = eng.row(30)["last_checked"]
    assert first is not None
    eng.db.x("UPDATE lists SET last_checked=NULL WHERE uid=30")

    async def boom(app_name):
        return False

    eng.refresh_meta = boom
    run(eng.check())
    assert eng.row(30)["last_checked"] is None


def test_remove_without_exclude_keeps_allow_override(env, monkeypatch):
    c, f, app = env
    eng = app.state.eng
    monkeypatch.setitem(MOVIE, "isExisting", True)
    prime(c)
    eng.db.x("INSERT OR REPLACE INTO overrides VALUES(?,?,?)", (603, "allow", 1.0))
    assert run(eng.remove_from_library(603, False, False)) is True
    assert eng.db.one("SELECT action FROM overrides WHERE uid=603")["action"] == "allow"


def _arr(handler):
    return Arr("radarr", "http://r", "k", httpx.MockTransport(handler))


def test_html_and_bad_shapes_become_arr_error():
    html = _arr(lambda req: httpx.Response(200, text="<html>login</html>"))
    with pytest.raises(ArrError):
        run(html.status())
    odd = _arr(lambda req: httpx.Response(200, json={"nope": 1}))
    with pytest.raises(ArrError):
        run(odd.exclusions())
    sonarr = Arr("sonarr", "http://s", "k", httpx.MockTransport(lambda req: httpx.Response(200, json={"x": 1})))
    with pytest.raises(ArrError):
        run(sonarr.exclusions())


def test_add_source_never_reuses_uid(env):
    c, f, app = env
    eng = app.state.eng
    uid = NATIVE_BASE + 5
    eng.db.x("INSERT INTO history(ts,e,uid,title,year,list_uid,rule,sent_to) VALUES(1,'c',1,'t',2000,?,'r',NULL)", (uid,))
    eng.db.x("INSERT INTO sources(uid,app,name,config) VALUES(?,?,?,?)", (-(NATIVE_BASE + 7), "sonarr", "gone", "{}"))
    n = run(eng.add_source("radarr", "Feed", {"url": "http://feed/x"}))
    assert n == NATIVE_BASE + 8


def test_empty_read_keeps_previous_verdicts(env):
    c, f, app = env
    eng = app.state.eng
    prime(c)
    assert (30, 603) in eng.prev
    eng.raw = {}
    eng.evaluate("check")
    assert (30, 603) in eng.prev
    assert eng.db.one("SELECT 1 FROM verdicts WHERE list_uid=30 AND uid=603")
    assert eng.db.one("SELECT 1 FROM events WHERE level='warn' AND message LIKE '%read 0 titles%'")


def test_parse_failure_drops_conditional_headers(env):
    from highbarr import sources

    c, f, app = env
    eng = app.state.eng
    eng.db.put("cond:src:5", {"etag": "x", "lm": ""})
    orig = sources.polite_get

    async def fake(px, url, **kw):
        kw["db"].put(f"cond:{kw['conditional_key']}", {"etag": "y", "lm": ""})
        return httpx.Response(200, text="x", request=httpx.Request("GET", url))

    sources.polite_get = fake
    try:
        def bad(*a, **k):
            raise ValueError("nope")

        orig_parse, sources.parse_any = sources.parse_any, bad
        with pytest.raises(ValueError):
            run(sources.fetch_entries({}, eng.db, 5, "radarr", {"url": "http://x"}))
    finally:
        sources.polite_get, sources.parse_any = orig, orig_parse
    assert eng.db.get("cond:src:5") is None


def test_library_change_during_check_survives(env, monkeypatch):
    import asyncio

    c, f, app = env
    prime(c)
    eng = app.state.eng
    monkeypatch.setitem(MOVIE, "isExisting", True)  # the check's own read still says "in the library"
    real = eng.read_sources

    async def mid_check(raw):
        eng.set_exist({603: False})  # the user removes the title while the check is in flight
        return await real(raw)

    monkeypatch.setattr(eng, "read_sources", mid_check)
    asyncio.run(eng.check())
    assert eng.raw[603]["exist"] is False

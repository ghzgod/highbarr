import asyncio
import gzip
import io
import json
import sqlite3
import time
import zipfile

import pytest
from test_core import SETUP, J, prime

from highbarr import notify


def settings(c):
    return c.get("/api/state").json()["settings"]


def test_proxy_headers_are_never_local(fresh):
    c, f, app = fresh
    assert c.post("/api/auth/setup", json={**SETUP, "auth_required": "local_disabled"}).status_code == 200
    c.cookies.clear()
    assert c.get("/api/state").status_code == 200
    for h in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "CF-Connecting-IP"):
        assert c.get("/api/state", headers={h: "8.8.8.8"}).status_code == 401, h


def test_redact_hides_urls_and_any_config_value():
    c = {"url": "https://discord.com/api/webhooks/1/SECRETTOKEN", "name": "short", "extra": "abcdef123"}
    msg = "Client error '404' for url 'https://discord.com/api/webhooks/1/SECRETTOKEN' abcdef123 short"
    out = notify.redact(msg, "Discord", c)
    assert "SECRETTOKEN" not in out and "discord.com" not in out and "abcdef123" not in out
    assert "short" in out and out.count("[redacted]") >= 2
    assert "http" not in notify.redact("see http://x.test/a?b=1 now", "Webhook", {})


def test_backup_has_no_sessions_and_is_private(env):
    c, f, app = env
    assert app.state.db.one("SELECT COUNT(*) n FROM sessions")["n"] >= 1
    name = c.post("/api/backups", json={}).json()["name"]
    path = app.state.jobs.backup_dir / name
    assert path.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(path) as z:
        out = path.parent / "chk.db"
        out.write_bytes(z.read("highbarr.db"))
    con = sqlite3.connect(out)
    try:
        assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM kv").fetchone()[0] > 0
    finally:
        con.close()
    assert app.state.db.one("SELECT COUNT(*) n FROM sessions")["n"] >= 1


@pytest.mark.parametrize("body", [
    [1], "x", {"proxy": "x"}, {"proxy": [1]}, {"check_hours": "abc"}, {"confidence": None}, {"stop_wait_days": "1e3"},
    {"backup_interval": [1]}, {"backup_retention": {}}, {"weights": [1]}, {"weights": {"IMDb": "x"}}, {"weights": "x"},
    {"feed_key": ""}, {"feed_key": "   "}, {"feed_key": 5},
    {"url_base": "highbarr"}, {"url_base": "/a b"}, {"url_base": "/a//b"}, {"url_base": '/"><script>'}, {"url_base": 5},
    {"backup_folder": "logs"}, {"backup_folder": "LOGS"}, {"backup_folder": "highbarr.db"},
])
def test_settings_validation_400_and_unchanged(env, body):
    c, f, app = env
    before = app.state.db.get("settings")
    r = c.post("/api/settings", json=body)
    assert r.status_code == 400, r.text
    assert app.state.db.get("settings") == before


def test_settings_url_base_normalized(env):
    c, f, app = env
    assert c.post("/api/settings", json={"url_base": "/hb/x/"}).status_code == 200
    assert settings(c)["url_base"] == "/hb/x"
    assert c.post("/api/settings", json={"url_base": ""}).status_code == 200


def test_backup_folder_change_moves_backups(env):
    c, f, app = env
    name = c.post("/api/backups", json={}).json()["name"]
    assert c.post("/api/settings", json={"backup_folder": "Moved"}).status_code == 200
    assert (app.state.jobs.backup_dir / name).exists() and app.state.jobs.backup_dir.name == "Moved"
    assert not list((app.state.jobs.cfg / "Backups").glob("highbarr_backup_*.zip"))
    assert c.get("/api/backups").json()[0]["name"] == name
    assert c.get(f"/api/backups/{name}").status_code == 200


def test_bar_name_with_slash_deletes(env):
    c, f, app = env
    assert c.post("/api/bars", json={"name": "a/b", "body": {"IMDb": 1}}).status_code == 200
    assert c.delete("/api/bars/a/b", headers=J).status_code == 200
    assert app.state.db.one("SELECT 1 FROM bars WHERE name='a/b'") is None


def rezip(data: bytes, lists) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zi, zipfile.ZipFile(out, "w") as zo:
        zo.writestr("highbarr.db", zi.read("highbarr.db"))
        zo.writestr("lists.json", lists if isinstance(lists, str) else json.dumps(lists))
    return out.getvalue()


@pytest.mark.parametrize("bad", ["not json", "[]", '{"lists": 3}', '{"lists": [1]}', '{"lists": [{"app": "plex", "orig": {}}]}',
                                 '{"lists": [{"app": "radarr", "orig": 5}]}'])
def test_restore_bad_lists_json_leaves_db_untouched(env, bad):
    c, f, app = env
    prime(c)
    name = c.post("/api/backups", json={}).json()["name"]
    data = c.get(f"/api/backups/{name}").content
    assert c.post("/api/settings", json={"check_hours": 5}).status_code == 200
    r = c.post("/api/backups/restore", files={"file": ("b.zip", rezip(data, bad))})
    assert r.status_code == 400
    assert settings(c)["check_hours"] == 5 and c.get("/api/state").status_code == 200


def test_restore_hb_body_item_gets_auto_add_off(env):
    c, f, app = env
    prime(c)
    c.post("/api/lists/handover", json={"ids": [30]})
    name = c.post("/api/backups", json={}).json()["name"]
    data = c.get(f"/api/backups/{name}").content
    info = json.loads(zipfile.ZipFile(io.BytesIO(data)).read("lists.json"))
    item = next(i for i in info["lists"] if i["hb_body"])
    item["orig"].update(enableAuto=True, enabled=False)
    native = {"uid": 77, "app": "radarr", "ext_id": None, "hb_id": None, "orig": {"name": "native"}, "hb_body": {**item["hb_body"], "id": 123, "name": "HB native"}}
    info["lists"].append(native)
    r = c.post("/api/backups/restore", files={"file": ("b.zip", rezip(data, info))})
    assert r.status_code == 200, r.text
    assert f.lists[30]["enableAuto"] is False and f.lists[30]["enabled"] is True
    assert r.json()["lists_restored"] == 1 and r.json()["highbarr_lists_created"] >= 1


def test_unauthenticated_page_redirect_uses_url_base(env):
    c, f, app = env
    assert c.post("/api/settings", json={"url_base": "/hb"}).status_code == 200
    c.cookies.clear()
    r = c.get("/profiles", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/hb/login"
    app.state.db.put("settings", {**app.state.db.get("settings"), "url_base": '"><script>x'})
    app.state.eng.reload()
    r = c.get("/profiles", follow_redirects=False)
    assert r.headers["location"] == "/login"


def make_gz(rows):
    return gzip.compress(("tconst\taverageRating\tnumVotes\n" + "".join(f"{t}\t{r}\t{v}\n" for t, r, v in rows)).encode())


def test_corrupt_imdb_gzip_keeps_old_ratings(env):
    c, f, app = env
    jobs, db = app.state.jobs, app.state.db
    assert jobs.load_imdb(make_gz([("tt1", 8.0, 100), ("tt2", 7.0, 50)])) == 2
    good = make_gz([("tt3", 6.0, 10)] * 3)
    for bad in (good[:-12], make_gz([("tt9", 1.0, 1)]) + b"junk", gzip.compress(b"h\ntt1\tx\ty\n")):
        with pytest.raises(Exception):
            jobs.load_imdb(bad)
        assert db.one("SELECT COUNT(*) n FROM imdb_ratings")["n"] == 2
        assert not db.one("SELECT name FROM sqlite_master WHERE name='imdb_ratings_new'")
    db.x("INSERT INTO kv(key,value) VALUES('probe','1') ON CONFLICT(key) DO NOTHING")
    assert db.one("SELECT COUNT(*) n FROM imdb_ratings")["n"] == 2
    assert jobs.load_imdb(make_gz([("tt5", 5.0, 5)])) == 1
    assert db.one("SELECT tconst FROM imdb_ratings")["tconst"] == "tt5"


def test_failed_task_retries_within_fifteen_minutes(env):
    c, f, app = env
    jobs, db = app.state.jobs, app.state.db

    async def boom():
        raise RuntimeError("down")

    jobs.defs["Check Lists"] = (lambda: 86400, boom)
    asyncio.run(jobs.run("Check Lists"))
    r = db.one("SELECT * FROM tasks WHERE name='Check Lists'")
    assert r["next_run"] - r["last_run"] <= 900 + 1
    jobs.defs["Check Lists"] = (lambda: 86400, lambda: asyncio.sleep(0))
    asyncio.run(jobs.run("Check Lists"))
    r = db.one("SELECT * FROM tasks WHERE name='Check Lists'")
    assert r["next_run"] - time.time() > 80000

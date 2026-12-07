"""SQLite storage: one connection guarded by a lock, JSON blobs for settings and cache."""

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS bars(name TEXT PRIMARY KEY, body TEXT, pos INTEGER);
CREATE TABLE IF NOT EXISTS lists(
  uid INTEGER PRIMARY KEY, app TEXT, ext_id INTEGER, slug TEXT UNIQUE, bar TEXT,
  hb_id INTEGER, orig TEXT, hb_body TEXT, last_checked REAL);
CREATE TABLE IF NOT EXISTS overrides(uid INTEGER PRIMARY KEY, action TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS verdicts(list_uid INTEGER, uid INTEGER, v TEXT, reason TEXT, first_seen REAL, ts REAL,
  PRIMARY KEY(list_uid, uid));
CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, e TEXT, uid INTEGER, title TEXT, year INTEGER,
  list_uid INTEGER, rule TEXT, sent_to TEXT);
CREATE INDEX IF NOT EXISTS history_uid ON history(uid);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, component TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS task_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, queued REAL, started REAL, ended REAL, ok INTEGER);
CREATE TABLE IF NOT EXISTS tasks(name TEXT PRIMARY KEY, last_run REAL, last_duration REAL, next_run REAL);
CREATE TABLE IF NOT EXISTS imdb_ratings(tconst TEXT PRIMARY KEY, rating REAL, votes INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, expires REAL);
CREATE TABLE IF NOT EXISTS notifications(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, name TEXT, config TEXT,
  on_held INTEGER, on_cleared INTEGER, weekly INTEGER);
CREATE TABLE IF NOT EXISTS backups(name TEXT PRIMARY KEY, kind TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS series_meta(tvdb_id INTEGER PRIMARY KEY, body TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS ext_ratings(imdb TEXT PRIMARY KEY, rt INTEGER, mc INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS sources(uid INTEGER PRIMARY KEY, app TEXT, name TEXT, config TEXT, entries TEXT, last_fetch REAL, next_fetch REAL);
CREATE TABLE IF NOT EXISTS lookup_cache(app TEXT, term TEXT, body TEXT, ts REAL, PRIMARY KEY(app, term));
"""


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self.lock = threading.RLock()
        self.c = sqlite3.connect(self.path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        self.migrate()
        self.c.commit()

    def migrate(self) -> None:
        cols = {r[1] for r in self.c.execute("PRAGMA table_info(lists)")}
        for name, kind in (("last_read", "REAL"), ("last_read_n", "INTEGER")):
            if name not in cols:
                self.c.execute(f"ALTER TABLE lists ADD COLUMN {name} {kind}")
        # history written before the Radarr wording (Exclude, Deleted) reads the same as new rows
        for app in ("Radarr", "Sonarr"):
            for old, new in (
                (f"Blocked by you, added to {app} exclusions", f"Excluded by you, added to {app}'s Import List Exclusions"),
                (f"Blocked by you, in {app} exclusions", f"Excluded by you, on {app}'s Import List Exclusions"),
                (f"Excluded in {app}, blocked here too", f"On {app}'s Import List Exclusions"),
                (f"Removed from {app}", f"Deleted from {app}"),
            ):
                self.c.execute("UPDATE history SET rule=replace(rule,?,?) WHERE instr(rule,?)>0", (old, new, old))
                self.c.execute("UPDATE verdicts SET reason=replace(reason,?,?) WHERE instr(reason,?)>0", (old, new, old))
        self.c.commit()

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.c.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur.lastrowid or 0

    def many(self, sql: str, rows) -> None:
        with self.lock:
            self.c.executemany(sql, rows)
            self.c.commit()

    def get(self, key: str, default=None):
        r = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def put(self, key: str, value) -> None:
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def snapshot(self, dest: str) -> None:
        with self.lock:
            out = sqlite3.connect(dest)
            self.c.backup(out)
            out.close()

    def replace_from(self, src: str) -> None:
        with self.lock:
            s = sqlite3.connect(src)
            s.backup(self.c)
            s.close()
            self.c.row_factory = sqlite3.Row
            self.c.executescript(SCHEMA)
            self.migrate()
            self.c.commit()

    def now(self) -> float:
        return time.time()

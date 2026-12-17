"""Scheduler, scheduled tasks, IMDb ratings file, backups, log files."""
import asyncio
import gzip
import io
import json
import logging
import logging.handlers
import random
import sqlite3
import time
import zipfile
from pathlib import Path

from . import __version__, ratings
from .arr import auto_key
from .config import valid_folder
from .engine import Engine
from .net import NOT_MODIFIED, polite_get

IMDB_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
MAX_UNZIPPED = 500 * 1024 * 1024
log = logging.getLogger("highbarr")


def setup_logging(cfg: Path) -> None:
    d = cfg / "logs"
    d.mkdir(parents=True, exist_ok=True)
    if any(isinstance(h, logging.handlers.RotatingFileHandler) for h in log.handlers):
        return
    h = logging.handlers.RotatingFileHandler(d / "highbarr.txt", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    h.namer = lambda n: str(Path(n).with_name("highbarr." + n.rsplit(".", 1)[-1] + ".txt"))
    h.setFormatter(logging.Formatter("%(asctime)s|%(levelname)s|%(message)s"))
    log.addHandler(h)
    log.addHandler(logging.StreamHandler())
    log.setLevel(logging.INFO)


class Jobs:
    def __init__(self, eng: Engine, cfg: Path):
        self.e, self.cfg = eng, cfg
        self.task: asyncio.Task | None = None
        self.run_lock = asyncio.Lock()
        self.defs = {
            "Check Lists": (lambda: self.e.s["check_hours"] * 3600, self.t_check),
            "Re-check Rejected Titles": (lambda: self.e.s["check_hours"] * 3600, self.t_recheck),
            "Sync Exclusions": (lambda: 3600, self.t_excl),
            "IMDb Ratings File": (lambda: 86400, self.t_imdb),
            "Fill Missing Ratings": (lambda: 86400, self.t_ratings),
            "Check Health": (lambda: 6 * 3600, self.t_health),
            "Housekeeping": (lambda: 86400, self.t_house),
            "Backup": (lambda: self.e.s["backup_interval"] * 86400, self.t_backup),
            "Weekly Summary": (lambda: 7 * 86400, self.e.weekly),
        }

    @property
    def backup_dir(self) -> Path:
        d = self.cfg / (self.e.s["backup_folder"] if valid_folder(self.e.s["backup_folder"]) else "Backups")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def stop(self):
        if self.task:
            self.task.cancel()

    async def loop(self):
        while True:
            try:
                now = time.time()
                for name in self.defs:
                    r = self.e.db.one("SELECT * FROM tasks WHERE name=?", (name,))
                    due = (r["next_run"] if r else 0) or 0
                    if due <= now and name not in self.e.busy:
                        asyncio.create_task(self.run(name))
            except Exception:
                log.exception("scheduler")
            await asyncio.sleep(20)

    JITTERED = ("Check Lists", "IMDb Ratings File", "Fill Missing Ratings")

    def jitter(self, name: str, interval: float) -> float:
        """Random extra wait for tasks that touch the internet, up to 10% of the interval and at most 30 minutes, so installs do not line up."""
        return random.uniform(0, min(interval * 0.1, 1800)) if name in self.JITTERED else 0.0

    async def run(self, name: str):
        interval, fn = self.defs[name]
        if name in self.e.busy:
            return
        self.e.busy.add(name)
        queued = started = time.time()
        ok = 1
        try:
            if name == "Re-check Rejected Titles" and not self.e.s["recheck"]:
                pass
            elif name == "IMDb Ratings File" and not self.e.s["imdb_file"]:
                pass
            elif name == "Fill Missing Ratings" and not self.e.s["wikidata_ratings"]:
                pass
            else:
                await fn()
        except Exception as ex:
            ok = 0
            self.e.event("err", name.replace(" ", ""), f"{name} failed: {type(ex).__name__}: {ex}")
        finally:
            ended = time.time()
            self.e.busy.discard(name)
            self.e.db.x("INSERT INTO task_runs(name,queued,started,ended,ok) VALUES(?,?,?,?,?)", (name, queued, started, ended, ok))
            wait = interval() + self.jitter(name, interval()) if ok else min(interval(), 900)  # retry a failed task within 15 minutes
            self.e.db.x("INSERT OR REPLACE INTO tasks VALUES(?,?,?,?)", (name, ended, ended - started, ended + wait))

    # ---------- tasks ----------
    async def t_check(self):
        await self.e.check("check")
        self.kick_ratings()

    def kick_ratings(self) -> None:
        """After a list check finds titles whose ratings we have not looked up, run the fill task once (at most once an hour)."""
        e = self.e
        if not e.s["wikidata_ratings"] or "Fill Missing Ratings" in e.busy:
            return
        now = time.time()
        if now - (e.db.get("ratings_kick_ts", 0) or 0) < 3600 or not ratings.pending_ids(e.db, e.raw.values(), now):
            return
        e.db.put("ratings_kick_ts", now)
        asyncio.create_task(self.run("Fill Missing Ratings"))

    async def t_ratings(self):
        e = self.e
        ids = ratings.pending_ids(e.db, e.raw.values())
        if not ids:
            return
        got = 0

        def keep(res: dict) -> None:
            nonlocal got
            ratings.store(e.db, list(res), res)
            got += sum(1 for v in res.values() if v["rt"] is not None or v["mc"] is not None)

        await ratings.fetch_wikidata(e.s["proxy"], ids, on_batch=keep)
        e.event("info", "Ratings", f"Looked up {len(ids)} titles on Wikidata, {got} had a Rotten Tomatoes or Metacritic score")
        e.evaluate("ratings", record=False)

    async def t_recheck(self):
        await self.e.recheck()

    async def t_excl(self):
        for a in ("radarr", "sonarr"):
            if self.e.arr(a).configured:
                await self.e.sync_exclusions(a)
        self.e.evaluate("excl")

    async def t_health(self):
        for a in ("radarr", "sonarr"):
            await self.e.refresh_meta(a)
        for h in self.e.health():
            self.e.event("warn" if h["level"] == "warn" else "err", "Health", h["msg"])

    async def t_house(self):
        db = self.e.db
        now = time.time()
        db.x("DELETE FROM events WHERE ts<?", (now - 30 * 86400,))
        db.x("DELETE FROM history WHERE ts<?", (now - 365 * 86400,))
        db.x("DELETE FROM sessions WHERE expires<?", (now,))
        db.x("DELETE FROM series_meta WHERE ts<?", (now - 30 * 86400,))
        db.x("DELETE FROM task_runs WHERE id NOT IN (SELECT id FROM task_runs ORDER BY id DESC LIMIT 200)")
        await asyncio.to_thread(self.prune_backups)
        self.e.event("info", "Housekeeping", "Housekeeping finished")

    async def t_imdb(self):
        n = await self.download_imdb()
        if n is None:
            self.e.event("info", "ImdbRatings", "IMDb ratings file has not changed, kept the current one")
            return
        self.e.event("info", "ImdbRatings", f"Downloaded IMDb ratings file, {n:,} titles")
        self.e.evaluate("imdb")

    async def download_imdb(self, url: str = IMDB_URL) -> int | None:
        """Download and load the file. Returns None when the server says it has not changed since the last download."""
        have = self.e.db.one("SELECT COUNT(*) c FROM imdb_ratings")["c"] > 0
        r = await polite_get(self.e.s["proxy"], url, timeout=600, conditional_key=url if have else None, db=self.e.db)
        if r is NOT_MODIFIED:
            self.e.db.put("imdb_ts", time.time())
            return None
        r.raise_for_status()
        return await asyncio.to_thread(self.load_imdb, r.content)

    @staticmethod
    def stage(con, rows: list) -> None:
        # one short transaction per batch: holding the write lock for the whole file would make the app's own writes fail as "database is locked"
        con.execute("BEGIN")
        con.executemany("INSERT OR REPLACE INTO imdb_ratings_new VALUES(?,?,?)", rows)
        con.execute("COMMIT")

    def load_imdb(self, gz: bytes) -> int:
        """Stream into a staging table on a separate connection, then swap it in with one short transaction; any error keeps the old table."""
        db = self.e.db
        con = sqlite3.connect(db.path, timeout=60, isolation_level=None)
        n = 0
        try:
            con.execute("DROP TABLE IF EXISTS imdb_ratings_new")
            con.execute("CREATE TABLE imdb_ratings_new(tconst TEXT PRIMARY KEY, rating REAL, votes INTEGER) WITHOUT ROWID")
            rows = []
            with gzip.open(io.BytesIO(gz), "rt", encoding="utf-8") as f:
                next(f)
                for line in f:
                    t, r, v = line.rstrip("\n").split("\t")
                    rows.append((t, float(r), int(v)))
                    if len(rows) >= 50000:
                        self.stage(con, rows)
                        n += len(rows)
                        rows = []
                self.stage(con, rows)
                n += len(rows)
            if n == 0:
                raise ValueError("IMDb ratings file has no rows")
            con.execute("BEGIN IMMEDIATE")
            con.execute("DROP TABLE imdb_ratings")
            con.execute("ALTER TABLE imdb_ratings_new RENAME TO imdb_ratings")
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            con.execute("DROP TABLE IF EXISTS imdb_ratings_new")
            raise
        finally:
            con.close()
        db.put("imdb_ts", time.time())
        return n

    # ---------- backups ----------
    def make_backup(self, kind: str = "Manual") -> str:
        ts = time.strftime("%Y.%m.%d_%H.%M.%S")
        name = f"highbarr_backup_v{__version__}_{ts}.zip"
        tmp = self.backup_dir / (name + ".db")
        self.e.db.snapshot(str(tmp))
        snap = sqlite3.connect(str(tmp))
        try:  # live login cookies must not travel in a backup
            snap.execute("PRAGMA journal_mode=DELETE")
            snap.execute("DELETE FROM sessions")
            snap.commit()
            snap.execute("VACUUM")
        finally:
            snap.close()
        lists = [{"uid": r["uid"], "app": r["app"], "ext_id": r["ext_id"], "hb_id": r["hb_id"], "orig": json.loads(r["orig"] or "null"),
                  "hb_body": json.loads(r["hb_body"] or "null")} for r in self.e.rows() if r["orig"]]
        with zipfile.ZipFile(self.backup_dir / name, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp, "highbarr.db")
            z.writestr("lists.json", json.dumps({"version": __version__, "lists": lists}, indent=1))
        tmp.unlink()
        (self.backup_dir / name).chmod(0o600)
        self.e.db.x("INSERT OR REPLACE INTO backups VALUES(?,?,?)", (name, kind, time.time()))
        return name

    async def t_backup(self):
        name = await asyncio.to_thread(self.make_backup, "Scheduled")
        self.e.event("info", "Backup", f"Backup written: {name}")

    def prune_backups(self):
        cutoff = time.time() - self.e.s["backup_retention"] * 86400
        for r in self.e.db.q("SELECT * FROM backups WHERE ts<?", (cutoff,)):
            (self.backup_dir / r["name"]).unlink(missing_ok=True)
            self.e.db.x("DELETE FROM backups WHERE name=?", (r["name"],))

    def list_backups(self) -> list[dict]:
        out = []
        for r in self.e.db.q("SELECT * FROM backups ORDER BY ts DESC"):
            p = self.backup_dir / r["name"]
            if p.exists():
                out.append({"name": r["name"], "kind": r["kind"], "size": p.stat().st_size, "ts": r["ts"]})
        return out

    @staticmethod
    def parse_lists(raw: bytes | None) -> dict:
        if raw is None:
            return {"lists": []}
        bad = ValueError("Backup lists.json is not valid, nothing was restored")
        try:
            info = json.loads(raw)
        except ValueError as e:
            raise bad from e
        if not isinstance(info, dict) or not isinstance(info.get("lists"), list):
            raise bad
        for it in info["lists"]:
            if not isinstance(it, dict) or it.get("app") not in ("radarr", "sonarr") or not isinstance(it.get("orig"), dict) or not isinstance(it.get("hb_body") or {}, dict):
                raise bad
        return info

    async def restore(self, data: bytes) -> dict:
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise ValueError("Not a Highbarr backup") from e
        if "highbarr.db" not in z.namelist():
            raise ValueError("Not a Highbarr backup")
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
            raise ValueError("Backup is too large to restore (over 500 MB unzipped)")
        info = self.parse_lists(z.read("lists.json") if "lists.json" in z.namelist() else None)
        tmp = self.cfg / "restore.tmp.db"
        tmp.write_bytes(z.read("highbarr.db"))
        try:
            con = sqlite3.connect(str(tmp))
            try:
                res = con.execute("PRAGMA integrity_check").fetchall()
            finally:
                con.close()
        except sqlite3.DatabaseError as e:
            tmp.unlink(missing_ok=True)
            raise ValueError("Backup database is not readable: " + str(e)) from e
        if res != [("ok",)]:
            tmp.unlink(missing_ok=True)
            raise ValueError("Backup database failed its integrity check, nothing was restored")
        self.e.db.replace_from(str(tmp))
        tmp.unlink()
        self.e.db.x("DELETE FROM sessions")
        self.e.reload()
        put = created = 0
        for item in info["lists"]:
            a = self.e.arr(item["app"])
            try:
                hb = item.get("hb_body")
                if item["orig"].get("id") is not None:  # Highbarr-native sources have no list in Radarr or Sonarr
                    # filtering was on: the raw orig had auto-add on and would make the arr add rejected titles
                    await a.put_list({**item["orig"], "enabled": True, auto_key(item["app"]): False} if hb else item["orig"])
                    put += 1
                if hb:
                    try:
                        await a.get_list(item.get("hb_id"))
                        await a.put_list(hb)
                    except Exception:
                        body = {k: v for k, v in hb.items() if k != "id"}
                        new = await a.post_list(body)
                        self.e.db.x("UPDATE lists SET hb_id=? WHERE uid=?", (new["id"], item.get("uid")))
                        created += 1
            except Exception as ex:
                self.e.event("warn", "Backup", f"Could not restore list {item['orig'].get('name')}: {ex}")
        self.e.prev = {(r["list_uid"], r["uid"]): (r["v"], r["first_seen"]) for r in self.e.db.q("SELECT * FROM verdicts")}
        self.e.evaluate("restore", record=False)
        self.e.event("info", "Backup", f"Restored backup, {put} list settings put back")
        return {"lists_restored": put, "highbarr_lists_created": created, "relogin": True}

    # ---------- state for pages ----------
    def tasks(self) -> dict:
        out = []
        for name, (interval, _) in self.defs.items():
            r = self.e.db.one("SELECT * FROM tasks WHERE name=?", (name,))
            out.append({"name": name, "interval": interval(), "last": r["last_run"] if r else None, "dur": r["last_duration"] if r else None,
                        "next": r["next_run"] if r else None, "running": name in self.e.busy})
        q = [dict(r) for r in self.e.db.q("SELECT * FROM task_runs ORDER BY id DESC LIMIT 20")]
        return {"tasks": out, "queue": q}

    def log_files(self) -> list[dict]:
        d = self.cfg / "logs"
        return [{"name": p.name, "ts": p.stat().st_mtime} for p in sorted(d.glob("highbarr*.txt"), key=lambda p: -p.stat().st_mtime)] if d.exists() else []

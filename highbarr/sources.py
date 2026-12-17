"""Highbarr-native list sources: RSS/Atom, plain text/CSV and JSON feeds that Highbarr fetches itself.

Every request goes through net.polite_get (per-host limiter, backoff, ETag). Titles are resolved to full
Radarr/Sonarr lookup records through the Arr client, cached in sqlite, with a per-check cap on new lookups.
"""

import csv
import html
import json
import random
import re
import time

from .arr import Arr, ArrError
from .net import NOT_MODIFIED, polite_get

MIN_INTERVAL = 6 * 3600  # native sources never refetch sooner than this
LOOKUP_CAP = 50  # new lookups per check, shared by every source
RESOLVED_TTL = 14 * 86400  # a found title is looked up again after this long; a miss is kept for good
KINDS = ("auto", "rss", "text", "json")

_IMDB = re.compile(r"\btt\d{5,10}\b")
_TMDB = re.compile(r"themoviedb\.org/(?:movie|tv)/(\d+)", re.I)
_TVDB = re.compile(r"(?:thetvdb\.com/[^\s\"'<>]*?[?&](?:amp;)?id=|tvdb[_ -]?id\W{0,4}|tvdb\W{1,3})(\d{2,9})", re.I)
_YEAR_TITLE = re.compile(r"^(.*?)[\s,]*[\(\[]((?:19|20)\d\d)[\)\]]")
_ITEM = re.compile(r"<(item|entry)\b.*?</\1\s*>", re.I | re.S)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def next_fetch(now: float | None = None) -> float:
    """Earliest next fetch: the 6 hour floor plus up to 10 percent (max 30 minutes) of jitter, like the task scheduler."""
    return (now if now is not None else time.time()) + MIN_INTERVAL + random.uniform(0, min(MIN_INTERVAL * 0.1, 1800))


def _clean(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(s))).strip()


def _year(v) -> int:
    m = re.search(r"(?:19|20)\d\d", str(v or ""))
    return int(m.group(0)) if m else 0


def split_title(raw: str) -> tuple[str, int]:
    """'Title (2020)' or 'Title [2020]' -> ('Title', 2020). Otherwise the whole string and year 0."""
    raw = (raw or "").strip()
    m = _YEAR_TITLE.match(raw)
    if m and m.group(1).strip():
        return m.group(1).strip(), int(m.group(2))
    return raw, 0


def _num_id(app: str, n: str) -> dict:
    return {"tvdb": int(n)} if app == "sonarr" else {"tmdb": int(n)}


def parse_rss(text: str, app: str = "radarr") -> list[dict]:
    """Entries from RSS or Atom. Ids come from links, guid and description; title and year are the fallback."""
    out = []
    for m in _ITEM.finditer(text):
        blob = m.group(0)
        plain = html.unescape(blob)
        e: dict = {}
        im = _IMDB.search(plain)
        if im:
            e["imdb"] = im.group(0)
        tm = _TMDB.search(plain)
        if tm:
            e["tmdb"] = int(tm.group(1))
        vm = _TVDB.search(plain)
        if vm:
            e["tvdb"] = int(vm.group(1))
        tt = _TITLE.search(blob)
        title, year = split_title(_clean(tt.group(1))) if tt else ("", 0)
        if title:
            e["title"], e["year"] = title, year
        if len(e) > 2 or e.get("imdb") or e.get("tmdb") or e.get("tvdb") or e.get("title"):
            out.append(e)
    return out


def _line_entry(fields: list[str], app: str) -> dict | None:
    line = ",".join(fields)
    e: dict = {}
    im = _IMDB.search(line)
    if im:
        e["imdb"] = im.group(0)
    tm = _TMDB.search(line)
    if tm:
        e["tmdb"] = int(tm.group(1))
    vm = _TVDB.search(line)
    if vm:
        e["tvdb"] = int(vm.group(1))
    if not e and len(fields) == 1 and fields[0].strip().isdigit():
        return _num_id(app, fields[0].strip())
    texty = [f.strip() for f in fields if f.strip() and not f.strip().isdigit() and not _IMDB.search(f) and not _TMDB.search(f) and not _TVDB.search(f)
             and not re.match(r"https?://", f.strip())]
    if texty and "title" not in e:
        title, year = split_title(texty[0])
        if not year:
            year = next((int(f.strip()) for f in fields if re.fullmatch(r"\s*(?:19|20)\d\d\s*", f)), 0)
        if title:
            e["title"], e["year"] = title, year
    elif not e:
        return None
    return e or None


def parse_text(text: str, app: str = "radarr") -> list[dict]:
    """One entry per line. IMDb ids, TMDb ids (or TVDb for Sonarr), 'Title (Year)' and 'Title,Year' all work, as do CSV rows."""
    out = []
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    for n, ln in enumerate(lines):
        fields = next(csv.reader([ln]), [])
        if n == 0 and not _IMDB.search(ln) and not any(f.strip().isdigit() for f in fields) and re.search(r"\b(title|const|imdb|tmdb|tvdb|year)\b", ln, re.I) and not _YEAR_TITLE.match(ln.strip()):
            continue  # header row
        e = _line_entry(fields, app)
        if e:
            out.append(e)
    return out


def _dig(data, path: str):
    for part in [p for p in (path or "").split(".") if p]:
        if isinstance(data, list):
            data = data[int(part)] if part.isdigit() and int(part) < len(data) else None
        elif isinstance(data, dict):
            data = data.get(part)
        else:
            return None
    return data


def is_stevenlu(data) -> bool:
    return isinstance(data, list) and bool(data) and isinstance(data[0], dict) and "imdb_id" in data[0] and ("poster_url" in data[0] or "title" in data[0])


def parse_json(data, app: str = "radarr", mapping: dict | None = None) -> list[dict]:
    """StevenLu format is detected on its own. Anything else needs mapping: {path, id, title, year}."""
    mapping = mapping or {}
    if not mapping.get("path") and not mapping.get("id") and not mapping.get("title") and is_stevenlu(data):
        return [{"imdb": d["imdb_id"], "title": d.get("title") or ""} for d in data if isinstance(d, dict) and _IMDB.fullmatch(str(d.get("imdb_id") or ""))]
    arr = _dig(data, mapping.get("path", "")) if mapping.get("path") else data
    if isinstance(arr, dict):
        arr = next((v for v in arr.values() if isinstance(v, list)), [])
    if not isinstance(arr, list):
        raise ValueError("The JSON path does not point at a list")
    out = []
    for it in arr:
        if not isinstance(it, dict):
            continue
        e: dict = {}
        raw = _dig(it, mapping["id"]) if mapping.get("id") else None
        if raw not in (None, ""):
            s = str(raw).strip()
            if _IMDB.fullmatch(s):
                e["imdb"] = s
            elif s.isdigit():
                e.update(_num_id(app, s))
        if mapping.get("title"):
            t = _dig(it, mapping["title"])
            if t:
                title, year = split_title(str(t))
                e["title"], e["year"] = title, year
        if mapping.get("year"):
            y = _year(_dig(it, mapping["year"]))
            if y:
                e["year"] = y
        if e:
            out.append(e)
    return out


def parse_any(text: str, kind: str, app: str, mapping: dict | None = None) -> list[dict]:
    body = text.lstrip("\ufeff \t\r\n")
    if kind == "auto":
        kind = "rss" if body.startswith("<") else "json" if body[:1] in "[{" else "text"
    if kind == "rss":
        return parse_rss(body, app)
    if kind == "json":
        return parse_json(json.loads(body), app, mapping)
    return parse_text(body, app)


async def fetch_entries(px: dict, db, uid: int, app: str, cfg: dict) -> list[dict] | None:
    """Fetch and parse a source through polite_get. Returns None when the server says nothing changed."""
    r = await polite_get(px, cfg["url"], timeout=60, conditional_key=f"src:{uid}", db=db, headers={"Accept": "application/json, application/rss+xml, application/xml, text/*;q=0.8"})
    if r is NOT_MODIFIED:
        return None
    r.raise_for_status()
    try:
        return parse_any(r.text, cfg.get("kind", "auto"), app, cfg.get("mapping"))
    except Exception:
        db.x("DELETE FROM kv WHERE key=?", (f"cond:src:{uid}",))  # else the stored ETag answers 304 forever and the source never recovers
        raise


async def test_source(px: dict, app: str, cfg: dict) -> str:
    """Fetch and parse a URL once, with no cache keys, and say what was found."""
    url = (cfg.get("url") or "").strip()
    if not re.match(r"https?://", url):
        raise ValueError("The URL must start with http:// or https://")
    r = await polite_get(px, url, timeout=60, headers={"Accept": "application/json, application/rss+xml, application/xml, text/*;q=0.8"})
    r.raise_for_status()
    got = parse_any(r.text, cfg.get("kind", "auto"), app, cfg.get("mapping"))
    ided = sum(1 for e in got if e.get("tmdb") or e.get("tvdb") or e.get("imdb"))
    return f"Found {len(got)} titles, {ided} with ids"


# ---------- resolving ----------
def term_for(app: str, e: dict) -> str | None:
    if app == "radarr" and e.get("tmdb"):
        return f"tmdb:{e['tmdb']}"
    if app == "sonarr" and e.get("tvdb"):
        return f"tvdb:{e['tvdb']}"
    if e.get("imdb"):
        return f"imdb:{e['imdb']}"
    if e.get("tmdb") and app == "radarr":
        return f"tmdb:{e['tmdb']}"
    if e.get("title"):
        return f"{e['title']} {e['year']}".strip() if e.get("year") else e["title"]
    return None


def _pick(app: str, term: str, e: dict, found: list[dict]) -> dict | None:
    idk = "tmdbId" if app == "radarr" else "tvdbId"
    found = [f for f in found if f.get(idk)]
    if not found:
        return None
    if e.get("year") and not term.startswith(("tmdb:", "tvdb:", "imdb:")):
        same = [f for f in found if f.get("year") == e["year"]]
        if not same:
            return None
        found = same
    return found[0]


async def resolve(db, a: Arr, entries: list[dict], budget: dict) -> list[dict]:
    """Radarr/Sonarr lookup records for the entries. budget['left'] caps new lookups for the whole check.
    A term that was looked up once is never looked up again for a miss; hits are refreshed after RESOLVED_TTL."""
    out, seen = [], set()
    idk = "tmdbId" if a.app == "radarr" else "tvdbId"
    for e in entries:
        term = term_for(a.app, e)
        if not term:
            continue
        row = db.one("SELECT body, ts FROM lookup_cache WHERE app=? AND term=?", (a.app, term.lower()))
        rec = json.loads(row["body"]) if row and row["body"] else None
        fresh = row is not None and (rec is None or time.time() - row["ts"] < RESOLVED_TTL)
        if not fresh:
            if budget["left"] <= 0:
                budget["deferred"] = budget.get("deferred", 0) + 1
                if rec is None:
                    continue
            else:
                budget["left"] -= 1
                try:
                    found = await a.lookup(term)
                except ArrError:
                    if rec is None:
                        continue
                else:
                    rec = _pick(a.app, term, e, found or [])
                    db.x("INSERT OR REPLACE INTO lookup_cache(app,term,body,ts) VALUES(?,?,?,?)", (a.app, term.lower(), json.dumps(rec) if rec else None, time.time()))
        if rec and rec.get(idk) and rec[idk] not in seen:
            seen.add(rec[idk])
            out.append(rec)
    return out

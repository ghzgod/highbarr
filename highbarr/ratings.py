"""Rotten Tomatoes and Metacritic scores from Wikidata (CC0, no account), cached in the ext_ratings table."""
import re
import time

from .net import polite_request

ENDPOINT = "https://query.wikidata.org/sparql"
BATCH = 150
FRESH_SECS = 7 * 86400
RT_Q, MC_Q = "Q105584", "Q150248"
_RT = re.compile(r"^\s*(\d{1,3}(?:\.\d+)?)\s*%\s*$")
_MC = re.compile(r"^\s*(\d{1,3}(?:\.\d+)?)\s*/\s*100\s*$")


def build_query(ids: list[str]) -> str:
    vals = " ".join(f'"{i}"' for i in ids)
    return (f"SELECT ?imdb ?by ?score ?t WHERE {{ VALUES ?imdb {{ {vals} }} ?f wdt:P345 ?imdb . ?f p:P444 ?st . "
            f"?st ps:P444 ?score ; pq:P447 ?by . FILTER(?by IN (wd:{RT_Q}, wd:{MC_Q})) OPTIONAL {{ ?st pq:P585 ?t }} }}")


def _score(raw: str, which: str) -> int | None:
    m = (_RT if which == "rt" else _MC).match(raw or "")
    if not m:
        return None
    n = round(float(m.group(1)))
    return n if 0 <= n <= 100 else None


def parse_sparql(data: dict, ids: list[str] | None = None) -> dict[str, dict]:
    """SPARQL JSON -> {imdb_id: {"rt": int|None, "mc": int|None}}. Latest P585 date wins; undated values sort last."""
    best: dict[tuple[str, str], tuple[str, int]] = {}
    for b in (data.get("results") or {}).get("bindings") or []:
        imdb = (b.get("imdb") or {}).get("value", "")
        by = (b.get("by") or {}).get("value", "").rsplit("/", 1)[-1]
        which = "rt" if by == RT_Q else "mc" if by == MC_Q else None
        if not imdb or not which:
            continue
        val = _score((b.get("score") or {}).get("value", ""), which)
        if val is None:
            continue
        when = (b.get("t") or {}).get("value", "")  # ISO dates compare as text; "" sorts last
        cur = best.get((imdb, which))
        if cur is None or when > cur[0]:
            best[(imdb, which)] = (when, val)
    out: dict[str, dict] = {i: {"rt": None, "mc": None} for i in (ids or [])}
    for (imdb, which), (_, val) in best.items():
        out.setdefault(imdb, {"rt": None, "mc": None})[which] = val
    return out


async def fetch_wikidata(px: dict, imdb_ids: list[str], on_batch=None) -> dict[str, dict]:
    """Query Wikidata for RT and Metacritic, 150 IDs per query, one batch at a time. on_batch(batch_results) runs after each batch."""
    out: dict[str, dict] = {}
    ids = [i for i in dict.fromkeys(imdb_ids) if re.fullmatch(r"tt\d{1,10}", i or "")]
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i + BATCH]
        r = await polite_request(px, "POST", ENDPOINT, timeout=90, data={"query": build_query(chunk)}, headers={"Accept": "application/sparql-results+json"})
        r.raise_for_status()
        res = parse_sparql(r.json(), chunk)
        out.update(res)
        if on_batch:
            on_batch(res)
    return out


# ---------- cache ----------
def stale_ids(db, ids: list[str], now: float | None = None) -> list[str]:
    """IDs with no cache row, or a row older than 7 days."""
    now = time.time() if now is None else now
    ids = list(dict.fromkeys(ids))
    fresh: set[str] = set()
    for i in range(0, len(ids), 500):
        ch = ids[i:i + 500]
        for r in db.q(f"SELECT imdb FROM ext_ratings WHERE ts>? AND imdb IN ({','.join('?' * len(ch))})", (now - FRESH_SECS, *ch)):
            fresh.add(r["imdb"])
    return [i for i in ids if i not in fresh]


def wanted_ids(titles) -> list[str]:
    """IMDb IDs of Radarr titles missing a Rotten Tomatoes or Metacritic score."""
    return [m["imdbId"] for m in titles if m.get("app") == "radarr" and m.get("imdbId") and (not m.get("rt") or not m.get("mc"))]


def pending_ids(db, titles, now: float | None = None) -> list[str]:
    return stale_ids(db, wanted_ids(titles), now)


def store(db, queried: list[str], results: dict[str, dict], now: float | None = None) -> None:
    """Write one row per queried ID. Misses are cached with nulls so they are not asked again for 7 days."""
    now = time.time() if now is None else now
    db.many("INSERT OR REPLACE INTO ext_ratings(imdb,rt,mc,ts) VALUES(?,?,?,?)",
            [(i, (results.get(i) or {}).get("rt"), (results.get(i) or {}).get("mc"), now) for i in queried])


def ext_map(db, ids: list[str]) -> dict[str, tuple[int | None, int | None]]:
    out = {}
    for i in range(0, len(ids), 500):
        ch = ids[i:i + 500]
        for r in db.q(f"SELECT * FROM ext_ratings WHERE imdb IN ({','.join('?' * len(ch))})", tuple(ch)):
            out[r["imdb"]] = (r["rt"], r["mc"])
    return out


def merge(m: dict, ext: tuple[int | None, int | None] | None) -> None:
    """Fill rt/mc from the cache only where the value is missing or 0. A value from Radarr always wins."""
    if not ext:
        return
    rt, mc = ext
    if not m.get("rt") and rt:
        m["rt"], m["rts"] = rt, "Wikidata"
    if not m.get("mc") and mc:
        m["mc"], m["mcs"] = mc, "Wikidata"

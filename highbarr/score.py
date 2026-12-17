"""Scoring and verdict rules. Mirrors the approved mockup's blend, verdict and barVerdict."""
import re
import time

PRIOR = 6.0
DEFAULT_WEIGHTS = {"IMDb": 45, "TMDb": 25, "Rotten Tomatoes": 15, "Metacritic": 15}

STARTER_BARS = {
    "Default": {"min": 5, "votes": 1000, "never": ["Reality", "Talk Show"], "rt": 60},
    "Top Rated": {"min": 7, "votes": 10000},
    "Series": {"min": 6.5, "votes": 5000, "never": ["Reality", "Talk Show"], "shows": 1},
}


def fmt(n) -> str:
    return f"{int(n or 0):,}"


def parts(m: dict) -> list[tuple[str, float]]:
    p = []
    if m.get("imdb"):
        p.append(("IMDb", m["imdb"]))
    if m.get("tmdb"):
        p.append(("TMDb", m["tmdb"]))
    if m.get("rt"):
        p.append(("Rotten Tomatoes", m["rt"] / 10))
    if m.get("mc"):
        p.append(("Metacritic", m["mc"] / 10))
    return p


def blend(m: dict, weights: dict) -> float | None:
    p = parts(m)
    if not p:
        return None
    w = sum(weights.get(n, 0) for n, _ in p)
    if w <= 0:
        return None
    return sum(v * weights.get(n, 0) for n, v in p) / w


def votes(m: dict) -> int:
    return m.get("iv") or m.get("tv") or 0


def score(m: dict, weights: dict, conf: int) -> tuple[float | None, float | None]:
    b = blend(m, weights)
    if b is None:
        return None, None
    v = votes(m)
    s = (v * b + conf * PRIOR) / (v + conf) if (v + conf) else b
    return round(s * 10) / 10, b


def bar_desc(B: dict) -> list[list[str]]:
    d = []
    if B.get("cert"):
        d.append(["info", ", ".join(B["cert"])])
    d.append(["info", f"Score {float(B.get('min', 0)):.1f}+"])
    d.append(["info", f"{fmt(B.get('votes', 0))}+ votes"])
    if B.get("year"):
        d.append(["info", f"Year {B['year']}+"])
    if B.get("runtime"):
        d.append(["info", f"{B['runtime']}+ min"])
    if B.get("lang"):
        d.append(["info", f"Language {B['lang']}"])
    if B.get("never"):
        d.append(["danger", "Reject " + ", ".join(B["never"])])
    if B.get("nevertitle"):
        d.append(["danger", "Reject title " + ", ".join(B["nevertitle"])])
    if B.get("rt"):
        d.append(["success", f"Accept RT {B['rt']}%+"])
    if B.get("allowg"):
        d.append(["success", "Accept " + ", ".join(B["allowg"])])
    return d


def title_match(title: str, pat: str) -> bool:
    """Case-insensitive 'contains'; a * in the pattern matches any run of characters (WWE*Raw)."""
    pat = pat.strip()
    if not pat:
        return False
    return re.search(".*".join(map(re.escape, pat.split("*"))), title, re.I) is not None


def allowed_reason(base_v: str, base_why: str) -> str:
    """Reason text for a title the user allowed, naming what the allow overrode."""
    lead = {"c": "Accepted anyway", "h": "Otherwise rejected", "w": "Otherwise pending"}.get(base_v)
    return f"Allowed by you. {lead}: {base_why}" if lead else "Allowed by you"


def verdict(m: dict, B: dict, st: dict, allowed: bool = False, blocked: str | None = None, first_seen: float | None = None,
            min_override: float | None = None, now: float | None = None) -> tuple[str, str, str]:
    """Return (v, reason, kind). v: c accepted, h rejected, w pending, b blocked. kind 'score' when decided by the score line."""
    now = now or time.time()
    app = "Sonarr" if B.get("shows") else "Radarr"
    mn = B.get("min", 0) if min_override is None else min_override
    need = B.get("votes", 0)
    iv = m.get("iv") or 0
    if blocked:
        return "b", ("Excluded by you, on %s's Import List Exclusions" % app) if blocked == "you" else ("On %s's Import List Exclusions" % app), ""
    if allowed:
        base_v, base_why, _ = verdict(m, B, st, False, None, first_seen, min_override, now)
        return "c", allowed_reason(base_v, base_why), ""
    # bans come before the unreleased checks so an announced title on a banned pattern never sits in Pending
    g = next((x for x in m.get("g", []) if x in B.get("never", [])), None)
    if g:
        return "h", "Genre is " + g, ""
    w = next((x for x in B.get("nevertitle", []) if title_match(m.get("t") or "", x)), None)
    if w:
        return "h", f'Title contains "{w}"', ""
    unreleased = m.get("st") != "r"
    policy = st.get("unreleased", "rated")
    if unreleased and policy == "released":
        return "w", ("Announced, pending until released" if m.get("st") == "a" else "In cinemas, pending until released"), ""
    if unreleased and policy == "rated" and iv < need:
        return "w", ("Announced, pending until rated" if m.get("st") == "a" else "In cinemas, pending until rated"), ""
    if B.get("cert") and m.get("cert") not in B["cert"]:
        return "h", "Rated " + (m.get("cert") or "unrated"), ""
    def rest() -> tuple[str, str, str]:
        if B.get("year") and (m.get("y") or 0) < B["year"]:
            return "h", f"Year {m.get('y') or 'unknown'}, before {B['year']}", ""
        if B.get("runtime") and (m.get("run") or 0) < B["runtime"]:
            return "h", f"Runtime {m.get('run') or 0} min, under {B['runtime']}", ""
        if B.get("lang") and (m.get("lang") or "").lower() != B["lang"].lower():
            return "h", f"Language {m.get('lang') or 'unknown'}", ""
        miss = st.get("missing", "wait")
        if m.get("s") is None and miss != "wait":
            return ("c", "No ratings, treated as accepted", "") if miss == "clear" else ("h", "No ratings, treated as rejected", "")
        if iv < need:
            days = st.get("stop_wait_days", 14)
            if m.get("st") == "r" and first_seen and days and (now - first_seen) > days * 86400:
                return "h", f"{fmt(iv)} IMDb votes after {days} days, needs {fmt(need)}", ""
            return "w", f"{fmt(iv)} IMDb votes, needs {fmt(need)}", ""
        if m.get("s") is None:
            return "w", "No ratings yet", ""
        if m["s"] < mn:
            return "h", f"Score {m['s']:.1f}, under {mn:.1f}", "score"
        return "c", f"Score {m['s']:.1f}", "score"

    r = rest()
    ov = None
    if unreleased and policy == "let":
        ov = "Not released yet, accepted anyway"
    elif B.get("rt") and (m.get("rt") or 0) >= B["rt"]:
        ov = f"Rotten Tomatoes {m['rt']}%, accepted anyway"
    else:
        ag = next((x for x in m.get("g", []) if x in B.get("allowg", [])), None)
        if ag:
            ov = f"Genre is {ag}, accepted anyway"
    if r[0] == "c":
        # an override also holds, so moving the score line cannot reject it: drop the "score" kind
        return r[0], r[1], "" if ov else r[2]
    return ("c", ov, "") if ov else r
    if unreleased and policy == "let":
        return "c", "Not released yet, accepted anyway", ""
    if B.get("rt") and (m.get("rt") or 0) >= B["rt"]:
        return "c", f"Rotten Tomatoes {m['rt']}%, accepted anyway", ""
    ag = next((x for x in m.get("g", []) if x in B.get("allowg", [])), None)
    if ag:
        return "c", f"Genre is {ag}, accepted anyway", ""
    return r

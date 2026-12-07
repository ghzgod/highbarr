"""Outbound HTTP. Radarr and Sonarr calls never use the proxy. Internet calls honour the proxy settings."""
import asyncio
import ipaddress
import random
import time
from email.utils import parsedate_to_datetime
from fnmatch import fnmatch
from urllib.parse import urlparse

import httpx

from . import __version__

UA = f"Highbarr/{__version__} (+https://github.com/ghzgod/highbarr)"


def is_local(host: str) -> bool:
    h = (host or "").lower()
    if h in ("localhost", "") or "." not in h and ":" not in h:
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return h.endswith(".local") or h.endswith(".lan") or h.endswith(".home.arpa")


def ignored(host: str, patterns: str) -> bool:
    for p in [x.strip().lower() for x in (patterns or "").split(",") if x.strip()]:
        if p.startswith("*."):
            if host == p[2:] or host.endswith(p[1:]):
                return True
        elif fnmatch(host.lower(), p):
            return True
    return False


def proxy_url(px: dict, url: str) -> str | None:
    """Return the proxy URL to use for `url`, or None to go direct."""
    if not px or not px.get("enabled") or not px.get("host"):
        return None
    host = urlparse(url).hostname or ""
    if px.get("bypass_local", True) and is_local(host):
        return None
    if ignored(host, px.get("ignored", "")):
        return None
    scheme = {"http": "http", "socks4": "socks4", "socks5": "socks5"}.get(px.get("type", "http"), "http")
    auth = ""
    if px.get("username"):
        from urllib.parse import quote
        auth = f"{quote(px['username'], safe='')}:{quote(px.get('password', ''), safe='')}@"
    return f"{scheme}://{auth}{px['host']}:{px.get('port') or 8080}"


def internet_client(px: dict, url: str, timeout: float = 120) -> httpx.AsyncClient:
    pu = proxy_url(px, url)
    kw = {"timeout": timeout, "headers": {"User-Agent": UA}, "follow_redirects": True, "trust_env": False}
    if pu and pu.startswith("socks4"):
        from httpx_socks import AsyncProxyTransport
        return httpx.AsyncClient(transport=AsyncProxyTransport.from_url(pu), **kw)
    if pu:
        return httpx.AsyncClient(proxy=pu, **kw)
    return httpx.AsyncClient(**kw)


def local_client(timeout: float = 300, transport=None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, trust_env=False, transport=transport, headers={"User-Agent": UA})


# ---------- polite outbound layer ----------
# Many installs share the same free public servers, so every internet request goes through here:
# one request in flight per host, a minimum gap between requests, and backoff that honours Retry-After.
DEFAULT_GAP = 1.0
HOST_GAP = {"query.wikidata.org": 2.0, "datasets.imdbws.com": 5.0}
MAX_RETRIES = 3
RETRY_AFTER_CAP = 3600.0
RETRY_STATUS = (429, 503)


class NotModified:
    """Returned by polite_get when the server answered 304 to a conditional request."""
    status_code = 304

    def __repr__(self) -> str:
        return "NOT_MODIFIED"


NOT_MODIFIED = NotModified()

_locks: dict[tuple[int, str], asyncio.Lock] = {}
_last: dict[str, float] = {}   # host -> monotonic time the last request finished
_cool: dict[str, float] = {}   # host -> monotonic time before which nobody may call


async def _sleep(secs: float) -> None:
    await asyncio.sleep(secs)


def _lock(host: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), host)
    if key not in _locks:
        _locks[key] = asyncio.Lock()
    return _locks[key]


def retry_after(value: str | None, now: float | None = None) -> float | None:
    """Parse a Retry-After header (seconds or HTTP date) into seconds, capped at one hour."""
    if not value:
        return None
    value = value.strip()
    try:
        secs = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        secs = when.timestamp() - (time.time() if now is None else now)
    return max(0.0, min(secs, RETRY_AFTER_CAP))


def backoff_delay(attempt: int) -> float:
    """2, 4, 8 seconds for attempts 0, 1, 2, plus up to one second of jitter."""
    return 2.0 ** (attempt + 1) + random.uniform(0, 1)


async def polite_request(px: dict, method: str, url: str, *, timeout: float = 60, headers: dict | None = None, **kw) -> httpx.Response:
    """One internet request with the per-host limiter and 429/503/network-error backoff. Raises after MAX_RETRIES retries."""
    host = (urlparse(url).hostname or "").lower()
    gap = HOST_GAP.get(host, DEFAULT_GAP)
    for attempt in range(MAX_RETRIES + 1):
        resp: httpx.Response | None = None
        err: Exception | None = None
        async with _lock(host):
            wait = max(_cool.get(host, 0.0) - time.monotonic(), _last.get(host, -1e9) + gap - time.monotonic())
            if wait > 0:
                await _sleep(wait)
            try:
                async with internet_client(px, url, timeout) as h:
                    resp = await h.request(method, url, headers=headers, **kw)
            except httpx.TransportError as e:
                err = e
            _last[host] = time.monotonic()
        if resp is not None and resp.status_code not in RETRY_STATUS:
            return resp
        delay = (retry_after(resp.headers.get("Retry-After")) if resp is not None else None)
        if delay is None:
            delay = backoff_delay(attempt)
        if attempt >= MAX_RETRIES:
            if resp is not None:
                resp.raise_for_status()
            raise err  # type: ignore[misc]
        _cool[host] = max(_cool.get(host, 0.0), time.monotonic() + delay)
    raise RuntimeError("unreachable")


async def polite_get(px: dict, url: str, *, timeout: float = 60, headers: dict | None = None, conditional_key: str | None = None, db=None, **kw):
    """GET through the limiter. With conditional_key and db, sends If-None-Match / If-Modified-Since from the last 200
    and returns NOT_MODIFIED on a 304 so the caller keeps its cached data."""
    hdrs = dict(headers or {})
    kvk = f"cond:{conditional_key}" if conditional_key and db is not None else None
    if kvk:
        old = db.get(kvk, None) or {}
        if old.get("etag"):
            hdrs["If-None-Match"] = old["etag"]
        if old.get("lm"):
            hdrs["If-Modified-Since"] = old["lm"]
    r = await polite_request(px, "GET", url, timeout=timeout, headers=hdrs, **kw)
    if kvk:
        if r.status_code == 304:
            return NOT_MODIFIED
        if r.status_code == 200:
            db.put(kvk, {"etag": r.headers.get("ETag", ""), "lm": r.headers.get("Last-Modified", "")})
    return r

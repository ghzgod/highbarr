import base64
import hashlib
import hmac
import ipaddress
import secrets
import time


def hash_pw(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return salt.hex() + "$" + h.hex()


def check_pw(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except Exception:
        return False


def local_ip(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_link_local
    except ValueError:
        return ip in ("testclient", "localhost")


def basic_creds(header: str) -> tuple[str, str] | None:
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        u, _, p = base64.b64decode(header[6:]).decode().partition(":")
        return u, p
    except Exception:
        return None


def new_session(db, days: int) -> str:
    tok = secrets.token_urlsafe(32)
    db.x("INSERT INTO sessions(token,expires) VALUES(?,?)", (tok, time.time() + days * 86400))
    return tok


def valid_session(db, tok: str | None) -> bool:
    if not tok:
        return False
    r = db.one("SELECT expires FROM sessions WHERE token=?", (tok,))
    return bool(r and r["expires"] > time.time())


def same(a, b) -> bool:
    return hmac.compare_digest(str(a or "").encode(), str(b or "").encode())


class Throttle:
    """Per-client failed sign-in counter: 5 failures inside 15 minutes lock that client out for 60 seconds."""

    def __init__(self, limit: int = 5, window: float = 900, lock: float = 60):
        self.limit, self.window, self.lock = limit, window, lock
        self.fails: dict[str, list[float]] = {}
        self.until: dict[str, float] = {}

    def locked(self, ip: str) -> bool:
        return self.until.get(ip, 0) > time.time()

    def fail(self, ip: str) -> None:
        now = time.time()
        hits = [t for t in self.fails.get(ip, []) if now - t < self.window] + [now]
        self.fails[ip] = hits
        if len(hits) >= self.limit:
            self.until[ip] = now + self.lock
            self.fails.pop(ip, None)

    def ok(self, ip: str) -> None:
        self.fails.pop(ip, None)
        self.until.pop(ip, None)

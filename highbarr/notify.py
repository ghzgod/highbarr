"""Notification senders. One short function per service."""
import asyncio
import re
import smtplib
from email.message import EmailMessage

from .net import polite_request

FIELDS = {
    "Webhook": [("url", "URL", "text")],
    "Apprise": [("url", "Apprise API URL", "text")],
    "ntfy": [("server", "Server", "text"), ("topic", "Topic", "text"), ("token", "Access Token", "password")],
    "Gotify": [("url", "Server URL", "text"), ("token", "App Token", "password")],
    "Discord": [("url", "Webhook URL", "text")],
    "Pushover": [("user", "User Key", "text"), ("token", "App Token", "password")],
    "Telegram": [("token", "Bot Token", "password"), ("chat", "Chat ID", "text")],
    "Email": [("host", "SMTP Server", "text"), ("port", "Port", "text"), ("username", "Username", "text"), ("password", "Password", "password"),
              ("sender", "From", "text"), ("to", "To", "text"), ("tls", "Use TLS (1 or 0)", "text")],
}


def secret_fields(kind: str) -> list[str]:
    return [f for f, _, t in FIELDS.get(kind, []) if t == "password"]


def redact(text: str, kind: str, c: dict) -> str:
    # httpx errors quote the full URL (webhook tokens live in it), so every config value and every URL goes
    vals = {str(v) for v in (c or {}).values() if isinstance(v, str) and len(v) >= 6}
    vals |= {str((c or {}).get(f)) for f in secret_fields(kind) if (c or {}).get(f)}
    for v in sorted(vals, key=len, reverse=True):
        text = text.replace(v, "[redacted]")
    return re.sub(r"https?://[^\s\"'<>]+", "[redacted]", text)


def _email(c: dict, title: str, body: str) -> None:
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = title, c["sender"], c["to"]
    m.set_content(body)
    port = int(c.get("port") or 587)
    s = smtplib.SMTP_SSL(c["host"], port, timeout=30) if port == 465 else smtplib.SMTP(c["host"], port, timeout=30)
    with s:
        if port != 465 and str(c.get("tls", "1")) == "1":
            s.starttls()
        if c.get("username"):
            s.login(c["username"], c.get("password", ""))
        s.send_message(m)


async def send(kind: str, c: dict, title: str, body: str, px: dict) -> None:
    if kind == "Email":
        await asyncio.to_thread(_email, c, title, body)
        return
    url, req = "", None
    if kind == "Webhook":
        url, req = c["url"], {"json": {"title": title, "message": body}}
    elif kind == "Apprise":
        url, req = c["url"], {"json": {"title": title, "body": body}}
    elif kind == "ntfy":
        url = c.get("server", "https://ntfy.sh").rstrip("/") + "/" + c["topic"]
        req = {"content": body.encode(), "headers": {"Title": title, **({"Authorization": "Bearer " + c["token"]} if c.get("token") else {})}}
    elif kind == "Gotify":
        url, req = c["url"].rstrip("/") + "/message", {"json": {"title": title, "message": body}, "headers": {"X-Gotify-Key": c["token"]}}
    elif kind == "Discord":
        url, req = c["url"], {"json": {"content": f"**{title}**\n{body}"[:1990]}}
    elif kind == "Pushover":
        url, req = "https://api.pushover.net/1/messages.json", {"data": {"token": c["token"], "user": c["user"], "title": title, "message": body}}
    elif kind == "Telegram":
        url, req = f"https://api.telegram.org/bot{c['token']}/sendMessage", {"json": {"chat_id": c["chat"], "text": f"{title}\n{body}"}}
    else:
        raise ValueError("Unknown notification type " + kind)
    r = await polite_request(px, "POST", url, timeout=30, **req)
    r.raise_for_status()

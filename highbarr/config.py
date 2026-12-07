"""Environment defaults. The UI stores overrides in SQLite (kv 'settings'), which win over these."""
import os
import secrets
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("HIGHBARR_CONFIG", "./config"))
PORT = int(os.environ.get("HIGHBARR_PORT", "7676"))


def env_defaults() -> dict:
    return {
        "radarr_url": (os.environ.get("RADARR_URL") or "http://127.0.0.1:7878"),
        "radarr_key": (os.environ.get("RADARR_API_KEY") or ""),
        "sonarr_url": (os.environ.get("SONARR_URL") or "http://127.0.0.1:8989"),
        "sonarr_key": (os.environ.get("SONARR_API_KEY") or ""),
        "public_url": (os.environ.get("HIGHBARR_PUBLIC_URL") or "http://127.0.0.1:7676"),
    }


DEFAULTS = {
    "weights": {"IMDb": 45, "TMDb": 25, "Rotten Tomatoes": 15, "Metacritic": 15},
    "confidence": 1000,
    "unreleased": "rated",
    "stop_wait_days": 14,
    "missing": "wait",
    "imdb_file": True,
    "wikidata_ratings": True,
    "check_hours": 6,
    "recheck": True,
    "theme": "auto",
    "date_format": "MMM D YYYY",
    "relative_dates": True,
    "log_level": "Info",
    "backup_folder": "Backups",
    "backup_interval": 7,
    "backup_retention": 28,
    "auth_method": "forms",
    "auth_required": "enabled",
    "username": "",
    "password_hash": "",
    "url_base": "",
    "proxy": {"enabled": False, "type": "http", "host": "", "port": 8080, "username": "", "password": "", "ignored": "", "bypass_local": True},
}


def valid_folder(name) -> bool:
    return isinstance(name, str) and bool(name.strip()) and name == name.strip() and not any(c in name for c in "/\\") and ".." not in name and name != "."


def new_key() -> str:
    return secrets.token_hex(16)

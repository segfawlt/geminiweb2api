"""Browser-agnostic Google cookie loading from JSON, Netscape cookies.txt, or SQLite."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from curl_cffi import requests as creq

DEFAULT_COOKIES_FILE = Path.home() / ".config" / "geminiweb2api" / "cookies.json"

CookieTuple = tuple[str, str, str, str, bool]


def resolve_cookie_source(
    cookies_file: Path | None = None,
    cookies_db: Path | None = None,
) -> tuple[str, Path]:
    """Resolve the configured cookie source without touching browsers automatically."""
    if cookies_file is not None:
        path = Path(cookies_file).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Cookie file not found: {path}")
        return ("file", path)

    env_file = os.getenv("GEMINI_COOKIES_FILE", "").strip()
    if env_file:
        path = Path(env_file).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"GEMINI_COOKIES_FILE does not exist: {path}")
        return ("file", path)

    if cookies_db is not None:
        path = Path(cookies_db).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Cookie SQLite DB not found: {path}")
        return ("sqlite", path)

    env_db = os.getenv("GEMINI_COOKIES_DB", "").strip()
    if env_db:
        path = Path(env_db).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"GEMINI_COOKIES_DB does not exist: {path}")
        return ("sqlite", path)

    if DEFAULT_COOKIES_FILE.is_file():
        return ("file", DEFAULT_COOKIES_FILE)

    raise FileNotFoundError(
        "No Google cookies configured. Export your google.com cookies to "
        f"{DEFAULT_COOKIES_FILE}, or set GEMINI_COOKIES_FILE (JSON / cookies.txt) "
        "or GEMINI_COOKIES_DB (Firefox/Zen cookies.sqlite). See README.md for instructions."
    )


def _is_usable_google_cookie(name: str, domain: str) -> bool:
    if not name or name.startswith("__Host-"):
        return False
    return "google.com" in domain.lower()


def _parse_json_cookies(raw_text: str) -> list[CookieTuple]:
    data = json.loads(raw_text)
    if isinstance(data, dict) and isinstance(data.get("cookies"), list):
        items = data["cookies"]
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError("Cookie JSON must be a list of cookie objects.")

    parsed: list[CookieTuple] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        value = str(item.get("value") or "")
        domain = str(item.get("domain") or item.get("host") or "")
        path = str(item.get("path") or "/")
        secure_val = item.get("secure")
        if secure_val is None:
            secure_val = item.get("isSecure")
        is_secure = bool(secure_val) if secure_val is not None else True
        if _is_usable_google_cookie(name, domain):
            parsed.append((name, value, domain, path, is_secure))
    return parsed


def _parse_netscape_cookies(raw_text: str) -> list[CookieTuple]:
    parsed: list[CookieTuple] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line.removeprefix("#HttpOnly_")
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, path, secure_str, _exp, name, value = parts[:7]
        is_secure = secure_str.strip().upper() == "TRUE"
        if _is_usable_google_cookie(name, domain):
            parsed.append((name, value, domain, path or "/", is_secure))
    return parsed


def _read_sqlite_cookies(db_path: Path) -> list[CookieTuple]:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "cookies.sqlite"
        shutil.copy2(db_path, copy)
        for ext in ("-wal", "-shm"):
            side = Path(f"{db_path}{ext}")
            if side.exists():
                shutil.copy2(side, Path(f"{copy}{ext}"))

        with sqlite3.connect(copy) as con:
            rows = con.execute(
                "SELECT name, value, host, path, isSecure "
                "FROM moz_cookies WHERE host LIKE '%google.com'"
            ).fetchall()

    parsed: list[CookieTuple] = []
    for name, value, host, path, is_secure in rows:
        if _is_usable_google_cookie(str(name or ""), str(host or "")):
            parsed.append((str(name), str(value), str(host), str(path or "/"), bool(is_secure)))
    return parsed


def _read_cookie_tuples(
    cookies_file: Path | None = None,
    cookies_db: Path | None = None,
) -> tuple[str, Path, list[CookieTuple]]:
    source_type, path = resolve_cookie_source(cookies_file=cookies_file, cookies_db=cookies_db)
    if source_type == "sqlite":
        return source_type, path, _read_sqlite_cookies(path)

    raw_text = path.read_text(encoding="utf-8")
    stripped = raw_text.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        return source_type, path, _parse_json_cookies(raw_text)
    return source_type, path, _parse_netscape_cookies(raw_text)


def inspect_cookie_source(
    cookies_file: Path | None = None,
    cookies_db: Path | None = None,
) -> dict[str, Any]:
    """Return non-secret metadata about the resolved cookie source."""
    source_type, path, tuples = _read_cookie_tuples(
        cookies_file=cookies_file, cookies_db=cookies_db
    )
    has_1psid = any(name == "__Secure-1PSID" and bool(val) for name, val, *_ in tuples)
    return {
        "source_type": source_type,
        "path": str(path),
        "cookie_count": len(tuples),
        "has_1psid": has_1psid,
    }


def load_google_cookies(
    cookies_file: Path | None = None,
    cookies_db: Path | None = None,
) -> creq.Cookies:
    """Load Google cookies into an in-memory curl_cffi Cookies jar."""
    _source_type, _path, tuples = _read_cookie_tuples(
        cookies_file=cookies_file, cookies_db=cookies_db
    )
    jar = creq.Cookies()
    for name, value, domain, path, is_secure in tuples:
        jar.set(
            name,
            value,
            domain=domain,
            path=path or "/",
            secure=is_secure,
        )
    return jar

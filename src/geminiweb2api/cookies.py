"""Browser-agnostic Google cookie loading from JSON, Netscape cookies.txt, or SQLite."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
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


def save_google_cookies_json(
    jar: Any,
    *,
    cookies_file: Path | None = None,
    cookies_db: Path | None = None,
) -> bool:
    """Persist rotated `.google.com` cookies from an in-memory jar back to a JSON file."""
    try:
        source_type, path = resolve_cookie_source(cookies_file=cookies_file, cookies_db=cookies_db)
    except FileNotFoundError:
        return False

    if source_type != "file" or path.suffix.lower() != ".json":
        return False

    raw_jar = getattr(jar, "jar", None)
    if raw_jar is None:
        return False

    live_map: dict[tuple[str, str, str], CookieTuple] = {}
    for cookie in raw_jar:
        name = str(getattr(cookie, "name", "") or "")
        domain = str(getattr(cookie, "domain", "") or "")
        value = getattr(cookie, "value", None)
        if not value or not _is_usable_google_cookie(name, domain):
            continue
        c_path = str(getattr(cookie, "path", "/") or "/")
        live_map[(name, domain, c_path)] = (
            name,
            str(value),
            domain,
            c_path,
            bool(getattr(cookie, "secure", True)),
        )

    if not live_map:
        return False

    existing_tuples = _parse_json_cookies(path.read_text(encoding="utf-8"))
    existing_map: dict[tuple[str, str, str], CookieTuple] = {
        (n, d, p or "/"): (n, v, d, p or "/", s) for n, v, d, p, s in existing_tuples
    }

    merged_map = dict(existing_map)
    merged_map.update(live_map)
    if merged_map == existing_map:
        return False

    if not any(n == "__Secure-1PSID" and v for n, v, *_ in merged_map.values()):
        return False

    payload = [
        {"name": n, "value": v, "domain": d, "path": p, "secure": s}
        for n, v, d, p, s in merged_map.values()
    ]
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=".cookies-",
            suffix=".tmp",
            encoding="utf-8",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        return True
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


_BROWSER_COMM_TOKENS = (
    "firefox",
    "zen",
    "librewolf",
    "floorp",
    "waterfox",
    "chromium",
    "chrome",
    "brave",
    "vivaldi",
    "edge",
    "msedge",
    "opera",
    "gecko",
)


@dataclass(frozen=True)
class BrowserLockStatus:
    """Live browser profile lock status detected from Firefox/Chromium lock symlinks."""

    running: bool
    browser: str
    pid: int | None
    profile_dir: str
    lock_path: str


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _read_proc_comm(pid: int) -> str | None:
    if not Path("/proc").is_dir():
        return None
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip().lower()
    except OSError:
        return None


def _looks_like_browser(comm: str) -> bool:
    low = comm.lower()
    return any(tok in low for tok in _BROWSER_COMM_TOKENS)


def _parse_lock_pid(target: str, family: str) -> int | None:
    pattern = r":\+(\d+)$" if family == "firefox" else r"-(\d+)$"
    match = re.search(pattern, target.strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _candidate_profile_dirs(
    cookies_db: Path | str | None = None,
    browser_profile: Path | str | None = None,
) -> list[Path]:
    dirs: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        if p not in seen:
            seen.add(p)
            dirs.append(p)

    if browser_profile:
        prof = Path(browser_profile).expanduser()
        base = prof.parent if prof.is_file() else prof
        _add(base)
        _add(base.parent)

    if cookies_db:
        db = Path(cookies_db).expanduser()
        _add(db.parent)
        _add(db.parent.parent)

    return dirs


def detect_running_browser_profile(
    *,
    cookies_db: Path | str | None = None,
    browser_profile: Path | str | None = None,
) -> BrowserLockStatus | None:
    """Detect if a Firefox/Zen or Chromium-family browser currently locks this profile."""
    for candidate in _candidate_profile_dirs(cookies_db=cookies_db, browser_profile=browser_profile):
        if not candidate.is_dir():
            continue
        for lock_name, family, fallback_name in (
            ("lock", "firefox", "firefox"),
            ("SingletonLock", "chromium", "chromium"),
        ):
            lock_path = candidate / lock_name
            if not lock_path.is_symlink():
                continue
            try:
                target = os.readlink(lock_path)
            except OSError:
                continue
            pid = _parse_lock_pid(target, family)
            if pid is None or not _is_pid_alive(pid):
                continue
            comm = _read_proc_comm(pid)
            if comm is not None and not _looks_like_browser(comm):
                continue
            return BrowserLockStatus(
                running=True,
                browser=comm or fallback_name,
                pid=pid,
                profile_dir=str(candidate),
                lock_path=str(lock_path),
            )
    return None


def format_browser_running_warning(lock: BrowserLockStatus) -> str:
    """Return a concise user-facing warning when a backing browser profile is running."""
    return (
        f"Browser running ({lock.browser}, PID {lock.pid}) — "
        "close the browser before running the server to avoid Google sign-out."
    )

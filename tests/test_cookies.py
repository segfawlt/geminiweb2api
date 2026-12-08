"""Unit tests for geminiweb2api.cookies."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from geminiweb2api.cookies import (
    detect_running_browser_profile,
    format_browser_running_warning,
    inspect_cookie_source,
    load_google_cookies,
    resolve_cookie_source,
    save_google_cookies_json,
)


def test_json_cookies_filters_google_and_skips_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_COOKIES_FILE", raising=False)
    monkeypatch.delenv("GEMINI_COOKIES_DB", raising=False)
    cookie_file = tmp_path / "cookies.json"
    cookie_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "abc", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Host-GAPS", "value": "skip", "domain": "accounts.google.com", "path": "/", "secure": True},
                {"name": "OTHER", "value": "skip2", "domain": ".example.com", "path": "/", "secure": False},
            ]
        ),
        encoding="utf-8",
    )

    meta = inspect_cookie_source(cookies_file=cookie_file)
    assert meta["source_type"] == "file"
    assert meta["cookie_count"] == 1
    assert meta["has_1psid"] is True

    jar = load_google_cookies(cookies_file=cookie_file)
    assert jar.get("__Secure-1PSID", domain=".google.com") == "abc"
    assert len(jar) == 1


def test_netscape_cookies_txt(tmp_path: Path) -> None:
    cookie_txt = tmp_path / "cookies.txt"
    cookie_txt.write_text(
        "# Netscape HTTP Cookie File\n"
        ".google.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tval1\n"
        "#HttpOnly_.google.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSIDTS\tval2\n"
        "accounts.google.com\tFALSE\t/\tTRUE\t0\t__Host-SKIP\tbad\n"
        ".github.com\tTRUE\t/\tTRUE\t0\tGH\tignored\n",
        encoding="utf-8",
    )

    meta = inspect_cookie_source(cookies_file=cookie_txt)
    assert meta["source_type"] == "file"
    assert meta["cookie_count"] == 2
    assert meta["has_1psid"] is True

    jar = load_google_cookies(cookies_file=cookie_txt)
    assert len(jar) == 2


def test_sqlite_cookies_db(tmp_path: Path) -> None:
    db_path = tmp_path / "cookies.sqlite"
    with sqlite3.connect(db_path) as con:
        con.execute(
            "CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, path TEXT, isSecure INTEGER)"
        )
        con.execute(
            "INSERT INTO moz_cookies VALUES ('__Secure-1PSID', 'sqlval', '.google.com', '/', 1)"
        )
        con.execute(
            "INSERT INTO moz_cookies VALUES ('__Host-ONLY', 'skip', 'accounts.google.com', '/', 1)"
        )
        con.execute(
            "INSERT INTO moz_cookies VALUES ('NONGOOGLE', 'skip', '.mozilla.org', '/', 1)"
        )
        con.commit()

    meta = inspect_cookie_source(cookies_db=db_path)
    assert meta["source_type"] == "sqlite"
    assert meta["cookie_count"] == 1
    assert meta["has_1psid"] is True

    jar = load_google_cookies(cookies_db=db_path)
    assert jar.get("__Secure-1PSID", domain=".google.com") == "sqlval"
    assert len(jar) == 1


def test_missing_cookie_source_raises_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_COOKIES_FILE", raising=False)
    monkeypatch.delenv("GEMINI_COOKIES_DB", raising=False)
    monkeypatch.setattr("geminiweb2api.cookies.DEFAULT_COOKIES_FILE", tmp_path / "missing.json")

    with pytest.raises(FileNotFoundError, match="GEMINI_COOKIES_FILE"):
        resolve_cookie_source()


def test_detect_running_browser_profile_firefox_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prof = tmp_path / "zen-prof"
    prof.mkdir()
    db_path = prof / "cookies.sqlite"
    db_path.write_text("", encoding="utf-8")
    live_pid = os.getpid()
    (prof / "lock").symlink_to(f"192.168.1.12:+{live_pid}")

    monkeypatch.setattr("geminiweb2api.cookies._read_proc_comm", lambda _pid: "zen-bin")
    status = detect_running_browser_profile(cookies_db=db_path)
    assert status is not None
    assert status.running is True
    assert status.browser == "zen-bin"
    assert status.pid == live_pid
    assert "Browser running (zen-bin" in format_browser_running_warning(status)
    assert "close the browser before running the server" in format_browser_running_warning(status)

    monkeypatch.setattr("geminiweb2api.cookies._read_proc_comm", lambda _pid: "python3")
    assert detect_running_browser_profile(cookies_db=db_path) is None

    (prof / "lock").unlink()
    (prof / "lock").symlink_to("192.168.1.10:+99999999")
    monkeypatch.setattr("geminiweb2api.cookies._is_pid_alive", lambda _pid: False)
    assert detect_running_browser_profile(cookies_db=db_path) is None


def test_detect_running_browser_profile_chromium_parent_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_data = tmp_path / "chromium"
    default_prof = user_data / "Default"
    default_prof.mkdir(parents=True)
    live_pid = os.getpid()
    (user_data / "SingletonLock").symlink_to(f"archbox-{live_pid}")

    monkeypatch.setattr("geminiweb2api.cookies._read_proc_comm", lambda _pid: "chromium")
    from_root = detect_running_browser_profile(browser_profile=user_data)
    from_default = detect_running_browser_profile(browser_profile=default_prof)
    assert from_root is not None and from_root.browser == "chromium" and from_root.pid == live_pid
    assert from_default is not None and from_default.profile_dir == str(user_data)


def test_save_google_cookies_json_merges_rotated_cookies_and_guards(tmp_path: Path) -> None:
    from curl_cffi import requests as creq

    cookie_file = tmp_path / "cookies.json"
    cookie_file.write_text(
        json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "psid-1", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "old-ts", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "NID", "value": "nid-keep", "domain": ".google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )

    jar = creq.Cookies()
    jar.set("__Secure-1PSID", "psid-1", domain=".google.com", path="/", secure=True)
    jar.set("__Secure-1PSIDTS", "old-ts", domain=".google.com", path="/", secure=True)
    jar.set("NID", "nid-keep", domain=".google.com", path="/", secure=True)

    # Unchanged jar returns False without rewriting
    assert save_google_cookies_json(jar, cookies_file=cookie_file) is False

    # Rotated __Secure-1PSIDTS merges atomically and preserves NID + 0600 perms
    jar2 = creq.Cookies()
    jar2.set("__Secure-1PSID", "psid-1", domain=".google.com", path="/", secure=True)
    jar2.set("__Secure-1PSIDTS", "new-rotated-ts", domain=".google.com", path="/", secure=True)
    jar2.set("OTHER", "ignored", domain=".example.com", path="/", secure=True)
    assert save_google_cookies_json(jar2, cookies_file=cookie_file) is True
    assert (cookie_file.stat().st_mode & 0o777) == 0o600

    saved = {c["name"]: c["value"] for c in json.loads(cookie_file.read_text(encoding="utf-8"))}
    assert saved["__Secure-1PSIDTS"] == "new-rotated-ts"
    assert saved["NID"] == "nid-keep"
    assert "OTHER" not in saved

    # Refuses non-json (.txt) and sqlite DBs
    txt_file = tmp_path / "cookies.txt"
    txt_file.write_text(".google.com\tTRUE\t/\tTRUE\t0\t__Secure-1PSID\tv\n", encoding="utf-8")
    assert save_google_cookies_json(jar2, cookies_file=txt_file) is False

    db_file = tmp_path / "cookies.sqlite"
    db_file.write_text("", encoding="utf-8")
    assert save_google_cookies_json(jar2, cookies_db=db_file) is False

    # Refuses saving if __Secure-1PSID would be missing
    no_psid_file = tmp_path / "empty.json"
    no_psid_file.write_text("[]", encoding="utf-8")
    no_psid_jar = creq.Cookies()
    no_psid_jar.set("NID", "only-nid", domain=".google.com", path="/", secure=True)
    assert save_google_cookies_json(no_psid_jar, cookies_file=no_psid_file) is False

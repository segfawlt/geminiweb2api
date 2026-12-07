"""Unit tests for geminiweb2api.cookies."""

import json
import sqlite3
from pathlib import Path

import pytest

from geminiweb2api.cookies import inspect_cookie_source, load_google_cookies, resolve_cookie_source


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

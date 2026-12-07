# Agent & Detailed Setup Guide

This document contains step-by-step instructions for coding agents and manual setups, covering non-interactive installation, browser cookie extraction, verification, and optional background services.

---

## Step 1 — Non-Interactive Installer (`install.sh`)

Run inside a local clone:

```bash
./install.sh
```

Or run standalone without cloning first:

```bash
curl -fsSL https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.sh | bash
```

What `install.sh` does:
- Installs `geminiweb2api` globally via `uv tool install --force` so `geminiweb2api` runs on `PATH` from any working directory.
- Supports `--editable` (for local development), `--quiet` (suppresses stdout summary), and `GEMINIWEB2API_SOURCE` (override source repo/path).
- Creates `~/.config/geminiweb2api` with `chmod 700`.
- Prints the Step 2 agent continuation prompt and usage quick reference.
- Does **not** scrape browser cookies and does **not** install any background daemon.

*(For repo-only local development without global install, run `uv sync --extra dev`.)*

---

## Step 2 — Cookies & Formats

`geminiweb2api` leaves cookie extraction to you or your agent because browser profile paths and storage encryption differ across operating systems.

- **Full `.google.com` jar required:** Multi-account Gemini Web authentication requires the full `.google.com` cookie jar, excluding `__Host-*` host-only cookies. One or two cookies alone are not enough.
- **Default location:** `~/.config/geminiweb2api/cookies.json` (`chmod 600`):

```json
[
  {
    "name": "__Secure-1PSID",
    "value": "...",
    "domain": ".google.com",
    "path": "/",
    "secure": true
  }
]
```

- **Alternative environment variables (usable from any directory):**
  - `GEMINI_COOKIES_FILE=/path/to/cookies.json` (also supports Netscape `cookies.txt`)
  - `GEMINI_COOKIES_DB=/path/to/cookies.sqlite` (reads Firefox/Zen `moz_cookies` directly via a scoped temporary copy)

### Method A — Zen / Firefox SQLite (verified on Linux)

Zen and Firefox lock their live `cookies.sqlite` and often store multiple profile directories. Copy `cookies.sqlite` along with `-wal` and `-shm` into a temporary directory, pick the profile containing `__Secure-1PSID`, and export `host LIKE '%google.com'` excluding `__Host-*`:

```python
import json, shutil, sqlite3, tempfile
from pathlib import Path

candidates = sorted(
    (Path.home() / ".config/zen").glob("*/cookies.sqlite"),
    key=lambda p: p.stat().st_mtime,
    reverse=True,
)
out = Path.home() / ".config/geminiweb2api/cookies.json"
out.parent.mkdir(parents=True, exist_ok=True)

for db in candidates:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "cookies.sqlite"
        shutil.copy2(db, copy)
        for ext in ("-wal", "-shm"):
            side = Path(f"{db}{ext}")
            if side.exists():
                shutil.copy2(side, Path(f"{copy}{ext}"))
        with sqlite3.connect(copy) as con:
            rows = con.execute(
                "SELECT name, value, host, path, isSecure "
                "FROM moz_cookies WHERE host LIKE '%google.com'"
            ).fetchall()
    if any(r[0] == "__Secure-1PSID" for r in rows):
        cookies = [
            {"name": n, "value": v, "domain": h, "path": p or "/", "secure": bool(s)}
            for n, v, h, p, s in rows
            if n and not n.startswith("__Host-")
        ]
        out.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
        out.chmod(0o600)
        print(f"Exported {len(cookies)} cookies from {db} -> {out}")
        break
```

*(For Firefox profiles, search `~/.mozilla/firefox` on Linux, `~/Library/Application Support/Firefox/Profiles` on macOS, or `%APPDATA%\Mozilla\Firefox\Profiles` on Windows.)*

### Method B — Chrome / Brave / Edge / DevTools

1. Sign into `https://gemini.google.com`.
2. Export `.google.com` cookies as JSON (for example via Cookie-Editor) or Netscape `cookies.txt` (or via Playwright/CDP).
3. Save the file to `~/.config/geminiweb2api/cookies.json` with `chmod 600` (or point `GEMINI_COOKIES_FILE` to it).

---

## Step 3 — Verification Checklist

Run from **any directory** once cookies are in place:

```bash
# 1. Confirm cookie source and discover /u/<N> accounts and models
geminiweb2api doctor

# 2. Verify strict model resolution and live Tasks streaming
geminiweb2api verify --account 4 --model carbon --mode tasks
```

Confirm `doctor` reports `__Secure-1PSID=present` and `verify` exits `0` with `PASS: All verification checks passed.`

*(If developing inside a local clone, also run `uv run pytest -v`.)*

---

## Optional — Linux User Service (Manual Opt-In Only)

If you want `geminiweb2api serve` managed by `systemd`, save to `~/.config/systemd/user/geminiweb2api.service` and run `systemctl --user enable --now geminiweb2api`:

```ini
[Unit]
Description=geminiweb2api local OpenAI-compatible proxy
After=network-online.target

[Service]
ExecStart=%h/.local/bin/geminiweb2api serve --host 127.0.0.1 --port 8787 --account 4
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

# Agent & Detailed Setup Guide

This document contains step-by-step instructions for coding agents and manual setups, covering non-interactive installation, browser cookie extraction, verification, and optional background services.

---

## Step 1 — Non-Interactive Installers (`install.sh` / `install.ps1`)

Run inside a local clone:

```bash
# Linux / macOS
./install.sh
```

```powershell
# Windows (PowerShell)
.\install.ps1
```

Or run standalone without cloning first:

```bash
# Linux / macOS
curl -fsSL https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.sh | bash
```

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.ps1 | iex
```

What the installers do:
- Install `geminiweb2api` globally via `uv tool install --force` so `geminiweb2api` runs on `PATH` from any working directory.
- Support editable installs (`--editable` / `-Editable`), quiet output (`--quiet` / `-Quiet`), and source overrides (`GEMINIWEB2API_SOURCE` / `$env:GEMINIWEB2API_SOURCE`).
- Create the config directory: `~/.config/geminiweb2api` (`chmod 700`) on Linux/macOS, or `%USERPROFILE%\.config\geminiweb2api` on Windows.
- Print the Step 2 agent continuation prompt and usage quick reference.
- Do **not** scrape browser cookies and do **not** install any background daemon.

*(For repo-only local development without global install, run `uv sync --extra dev`.)*

---

## Step 2 — Cookies & Formats

`geminiweb2api` leaves cookie extraction to you or your agent because browser profile paths and storage encryption differ across operating systems.

- **Full `.google.com` jar required:** Multi-account Gemini Web authentication requires the full `.google.com` cookie jar, excluding `__Host-*` host-only cookies. One or two cookies alone are not enough.
- **Keep the donor browser closed:** Always sign in using a dedicated browser profile and close that browser completely before running `geminiweb2api`. Sharing an active profile rotates `__Secure-1PSIDTS` in two places and can trigger Google sign-out. Adding `"browser_profile": "/path/to/profile"` to a `pool.json` entry makes `geminiweb2api` warn when that profile is left open.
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

### Method A — Universal CLI One-Liner (`uvx --with browser-cookie3`)

Works across Chrome, Chromium, Brave, Edge, Firefox, LibreWolf, Vivaldi, and Safari on Linux, macOS, and Windows (Python 3.12+). Replace `browser_cookie3.chromium` with `browser_cookie3.chrome`, `browser_cookie3.brave`, `browser_cookie3.edge`, or `browser_cookie3.firefox` (or pass `cookie_file="/path/to/cookies.sqlite"` for custom Zen/Firefox profiles):

```bash
uvx --with browser-cookie3 python -c '
import json
from pathlib import Path
import browser_cookie3

jar = browser_cookie3.chromium(domain_name="google.com")
cookies = [
    {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path or "/", "secure": bool(c.secure)}
    for c in jar if c.name and not c.name.startswith("__Host-")
]
assert any(c["name"] == "__Secure-1PSID" for c in cookies), "No __Secure-1PSID found"
out = Path.home() / ".config/geminiweb2api/cookies.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
out.chmod(0o600)
print(f"Exported {len(cookies)} cookies -> {out}")
'
```

### Method B — Zen / Firefox SQLite (Zero Extra Packages)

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

*(For Firefox or Zen profiles, search `~/.mozilla/firefox` or `~/.config/zen` on Linux, `~/Library/Application Support/Firefox/Profiles` on macOS, or `%APPDATA%\Mozilla\Firefox\Profiles` / `%APPDATA%\zen\Profiles` on Windows.)*

### Method C — Manual Extension Fallback (Windows Chrome 127+ / Sandboxed Browsers)

If Windows Chrome App-Bound Encryption or a Snap/Flatpak sandbox blocks direct decryption:

1. Sign into `https://gemini.google.com` in your dedicated browser profile, then export `.google.com` cookies via **"Get cookies.txt LOCALLY"** (Netscape format) or Cookie-Editor (JSON).
2. Save the export to `~/.config/geminiweb2api/cookies.json` with `chmod 600` (`%USERPROFILE%\.config\geminiweb2api\cookies.json` on Windows), or point `GEMINI_COOKIES_FILE` to it, then close the browser.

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

## Step 4 — Wire MCP into Any Coding Agent

Once cookies verify, register `geminiweb2api mcp` globally across detected coding harnesses (Antigravity, Claude Code, Cursor, OpenCode, Codex, Gemini CLI, VS Code) with:

```bash
npx -y add-mcp "geminiweb2api mcp" --name gemini-web -g
```

Pass `-a <agent>` to target one harness, or see [`docs/INTEGRATIONS.md`](./INTEGRATIONS.md) for the manual JSON snippet and OpenAI-compatible HTTP client configs.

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

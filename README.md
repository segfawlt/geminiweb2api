# geminiweb2api

Turn your Google Gemini Web session into a standalone, OpenAI-compatible local inference API (`http://127.0.0.1:8787/v1`), stdio MCP server (`geminiweb2api mcp`), interactive arrow-key CLI menu, and CLI shortcuts (`task`/`chat`) that any coding harness, script, or agent can call from any directory.

- **Multi-account routing (`/u/<N>/`)**: Target any signed-in Google account from a shared browser session (`--account 4`, `u2/neon`, etc.).
- **Chat & Tasks modes**: Use standard Chat (`carbon`, `neon`, `4-hydrogen`) or Gemini **Tasks** (`carbon:tasks`).
- **True incremental SSE streaming**: Streams thinking/task steps (`delta.reasoning_content`) and answer tokens (`delta.content`) as they arrive.
- **Browser-agnostic & zero hidden daemons**: Never scrapes browser profiles automatically and never installs background services behind your back.
- **Works from any directory**: Installs globally via `uv tool` — your agent directory does not need to be inside this repo.

---

## Chat vs. Tasks

| **Mode** | **Reasoning effort** | **Web search** | **Execution** | **Best for** |
| --- | --- | --- | --- | --- |
| **Chat** (`<slug>`, e.g. `carbon`, `neon`) | Controllable (`reasoning_effort` / `--thinking`) | Unreliable (may not trigger) | Python-only sandbox; cannot execute shell commands or tests | Normal chatting, deep reasoning, and static code inspection without running tests |
| **Tasks** (`<slug>:tasks`, e.g. `carbon:tasks`) | Cannot force reasoning level | Reliable web search | Multi-step tool and research workflows | Web research, multi-step tasks, and default agent delegation |

**Which interface to use:**
- **HTTP API (`/v1/chat/completions`)**: Plug into coding harnesses, proxies, or OpenAI SDKs (OpenCode, OmniRoute, LiteLLM).
- **MCP server (`geminiweb2api mcp`)**: Attach to MCP-capable agents (Antigravity, Claude Code, Cursor) for on-demand `gemini_task` / `gemini_chat` calls.
- **CLI (`geminiweb2api task` / `chat`)**: Direct shell or script invocations from any directory.

---

## Let Your Agent Install Everything (Start to Finish)

Paste this prompt into any coding agent in **any working directory** to run Step 1 (`install.sh`) and complete Step 2 (cookies + verification):

```text
Install and verify geminiweb2api from https://github.com/segfawlt/geminiweb2api:
1. Run `./install.sh` (non-interactive; do not skip reading its output).
2. Follow the Step 2 instructions printed by `install.sh` and README.md#part-2--cookies--verification:
   - Export my full `.google.com` cookies (excluding `__Host-*`) to `~/.config/geminiweb2api/cookies.json` (`chmod 600`), or ask me to export them if browser decryption is unavailable.
   - Run `geminiweb2api doctor` to confirm `__Secure-1PSID=present` and find which `/u/<N>` account has `carbon`/`neon`.
   - Run `geminiweb2api verify --account <N> --model <slug> --mode tasks` and report the result.
   - Optionally ask if I want `http://127.0.0.1:8787/v1` added to a harness (OpenCode, OmniRoute, LiteLLM) or `geminiweb2api mcp` added as an MCP server, and follow `docs/INTEGRATIONS.md` if yes.
```

---

## 2-Part Installation

### Part 1 — Non-Interactive Install Script

Run from a local clone (installs globally on `PATH` so `geminiweb2api` runs from any directory):

```bash
./install.sh
```

What `install.sh` does:
- Installs `geminiweb2api` via `uv tool install --force .` (pass `--editable` for local development, `--quiet` to suppress output).
- Creates `~/.config/geminiweb2api` (`chmod 700`).
- **Prints the Step 2 agent continuation prompt and usage quick reference** to stdout.
- Does **not** read browser cookies and does **not** install any background service.

*(Alternative standalone run outside a clone: `GEMINIWEB2API_SOURCE=git+https://github.com/segfawlt/geminiweb2api.git bash install.sh`, or `uv sync --extra dev` for repo-only dev.)*

### Part 2 — Cookies & Verification

`geminiweb2api` deliberately leaves cookie extraction to you or your agent because browser profile paths and encryption differ across every OS and setup.

#### Required Cookie Format

- **Full `google.com` jar, not just 1–2 cookies:** Multi-account Gemini Web auth requires the Google session cookies for `google.com` (excluding `__Host-*` host-only cookies).
- **Default file:** `~/.config/geminiweb2api/cookies.json` (`chmod 600`):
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
- **Alternative env vars (usable from any directory):**
  - `GEMINI_COOKIES_FILE=/path/to/cookies.json` (also supports Netscape `cookies.txt`)
  - `GEMINI_COOKIES_DB=/path/to/cookies.sqlite` (reads Firefox/Zen `moz_cookies` directly via a temporary copy)

#### Method A — Zen / Firefox SQLite (verified on Linux)

Zen and Firefox lock their live `cookies.sqlite` and often keep multiple profile folders. Copy `cookies.sqlite` plus `-wal`/`-shm` to a temp directory, pick the profile containing `__Secure-1PSID`, and export `host LIKE '%google.com'` (excluding `__Host-*`):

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

*(For Firefox: use `~/.mozilla/firefox` on Linux, `~/Library/Application Support/Firefox/Profiles` on macOS, or `%APPDATA%\Mozilla\Firefox\Profiles` on Windows.)*

#### Method B — Chrome / Brave / Edge / DevTools

1. Sign into `https://gemini.google.com`.
2. Export `.google.com` cookies as JSON (Cookie-Editor) or Netscape `cookies.txt` (or via Playwright/CDP).
3. Save to `~/.config/geminiweb2api/cookies.json` (`chmod 600`) or set `GEMINI_COOKIES_FILE`.

#### Agent Verification Checklist

Run these from **any directory** after supplying cookies:

```bash
# 1. Verify cookie source & discover /u/<N> accounts and models
geminiweb2api doctor

# 2. Run end-to-end strict resolution + live Tasks streaming check
geminiweb2api verify --account 4 --model carbon --mode tasks
```

*(If running inside a local clone for development, also run `uv run pytest -v`.)*

---

## Usage

```bash
# Start interactive menu (auto-starts server, live logs, switch/pool accounts)
geminiweb2api
# or: geminiweb2api ui --host 127.0.0.1 --port 8787 --account 4

# Start the OpenAI-compatible HTTP server headless (runs in foreground; no daemon)
geminiweb2api serve --host 127.0.0.1 --port 8787 --account 4

# List accounts or models
geminiweb2api accounts
geminiweb2api models --account 4

# Smart agent CLI shortcuts (auto-route to running server + pool, or direct fallback)
geminiweb2api task "Summarize RFC 9110."
geminiweb2api task --session rfc-thread "Now list the status code classes."
geminiweb2api chat --thinking "Compare B-trees and LSM trees."

# Built-in stdio MCP server (for Antigravity, Claude Code, Cursor)
geminiweb2api mcp
```

- **Automatic multi-turn continuity (no splattered sidebar):** OpenAI-compatible clients that resend `messages[]` automatically match their prior conversation prefix on `/v1/chat/completions` and continue the same Gemini Web thread on the same pinned account. Named `--session <id>` / `session_id` works across CLI, HTTP, and MCP (`geminiweb2api sessions` to list/reset).
- **Temporary Chat by default:** API/CLI calls use Gemini Web's Temporary Chat mode (`GEMINI_TEMPORARY_CHAT=true`) so automated calls don't pollute your sidebar history (pass `--save-chat` or `"temporary": false` to save).

**Model specifiers** (accepted by `/v1/chat/completions` and `ask`):
- `<slug>` — Chat mode (`carbon`, `neon`, `4-hydrogen`, `auto`)
- `<slug>:tasks` — Tasks mode (`carbon:tasks`; ignores `reasoning_effort` since Gemini Web Tasks exposes none)
- `u<N>/<slug>[:tasks]` — Override account per request (`u2/neon:tasks`)

**Environment variables:**
- `GEMINI_ACCOUNT_INDEX`: default `/u/<N>/` account (default: `4`)
- `GEMINI_COOKIES_FILE`: explicit JSON or Netscape `cookies.txt` path
- `GEMINI_COOKIES_DB`: explicit Firefox/Zen `cookies.sqlite` path
- `GEMINI_TEMPORARY_CHAT`: `true` (default) to keep API calls out of Gemini sidebar history, `false` to save
- `GEMINI_SERVER_URL`: warm server URL used by `task`/`chat`/`mcp` (default: `http://127.0.0.1:8787`)
- `GEMINI_API_KEY`: optional Bearer token required on `/v1/*`

**`curl` smoke test:**

```bash
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "carbon:tasks",
    "stream": true,
    "messages": [{"role": "user", "content": "What is 17 * 23? Reply with only the number."}]
  }'
```

---

## Optional Harness Snippets (Last Steps)

See [docs/INTEGRATIONS.md](./docs/INTEGRATIONS.md) for full copy-paste configs (OpenCode, OmniRoute, LiteLLM, Antigravity CLI, and smoke tests). Nothing here is installed automatically.

<details>
<summary>OpenAI Python SDK</summary>

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="unused")
stream = client.chat.completions.create(
    model="carbon:tasks",
    stream=True,
    messages=[{"role": "user", "content": "Summarize the latest Python release."}],
)
for chunk in stream:
    delta = chunk.choices[0].delta
    if getattr(delta, "reasoning_content", None):
        print(delta.reasoning_content, end="", flush=True)
    if delta.content:
        print(delta.content, end="", flush=True)
```

</details>

<details>
<summary>Generic OpenAI-Compatible Provider Config (e.g. OpenCode)</summary>

```json
{
  "provider": {
    "geminiweb2api": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:8787/v1",
        "apiKey": "unused"
      },
      "models": {
        "carbon:tasks": { "name": "Gemini Carbon (Tasks)" },
        "carbon": { "name": "Gemini Carbon (Chat)" },
        "neon": { "name": "Gemini Neon (Chat)" }
      }
    }
  }
}
```

</details>

<details>
<summary>Optional Linux User Service (Manual Opt-In Only)</summary>

Save to `~/.config/systemd/user/geminiweb2api.service` and run `systemctl --user enable --now geminiweb2api`:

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

</details>

---

## Security & Disclaimer

- Unofficial wrapper around Gemini Web using your personal session cookies; intended for personal localhost use (`127.0.0.1`).
- Keep `cookies.json` readable only by your user (`chmod 600`) and never commit cookies or `.env` files to version control.
- Licensed under [MIT](./LICENSE).

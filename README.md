<h1 align="center">geminiweb2api</h1>

<p align="center">Expose your Google Gemini Web session as a local OpenAI-compatible HTTP API, MCP server with multi-account routing, Chat & Tasks mode and incremental streaming.</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-v0.1.0-111827" alt="Version v0.1.0" />
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/OS-Linux%20%7C%20Windows-0F766E" alt="OS Linux | Windows" />
  <img src="https://img.shields.io/badge/MCP-stdio-10B981" alt="MCP stdio" />
  <img src="https://img.shields.io/badge/API-OpenAI--compatible-412991" alt="OpenAI-compatible API" />
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-GPL%20v3-blue" alt="License GPL v3" /></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a>
  · <a href="#chat-vs-tasks">Chat vs. Tasks</a>
  · <a href="#usage">Usage</a>
  · <a href="./docs/AGENT_SETUP.md">Agent Setup</a>
  · <a href="./docs/INTEGRATIONS.md">Integrations</a>
</p>

> [!WARNING]
> Unofficial wrapper around Google Gemini Web using your personal session cookies; not affiliated with Google. Upstream changes may break compatibility or trigger account restrictions, so avoid using primary or high-value accounts and keep `cookies.json` private (`chmod 600`) on `127.0.0.1`. Never commit cookies or `.env` files.

## Quick Start

**Supported OS:** Linux and Windows · **Requires:** Python 3.12+ and [`uv`](https://docs.astral.sh/uv/getting-started/installation/)

### Install with a coding agent

Paste this prompt into any coding agent from any working directory:

```text
Install and verify geminiweb2api from https://github.com/segfawlt/geminiweb2api:
1. Run the installer matching my OS:
   - Linux: curl -fsSL https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.sh | bash
   - Windows (PowerShell): irm https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.ps1 | iex
2. Follow docs/AGENT_SETUP.md to export my .google.com cookies (excluding __Host-*) to ~/.config/geminiweb2api/cookies.json (or %USERPROFILE%\.config\geminiweb2api\cookies.json on Windows; chmod 600 on Linux) and run `geminiweb2api doctor` and `geminiweb2api verify`.
3. Optionally ask if I want to wire http://127.0.0.1:8787/v1 into a harness or register the MCP server (`npx -y add-mcp "geminiweb2api mcp" --name gemini-web -g`), following docs/INTEGRATIONS.md if yes.
```

### Install manually

**1. Install CLI, MCP server, and HTTP API globally** (no daemon, no cookie scraping):

Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/segfawlt/geminiweb2api/main/install.ps1 | iex
```

**2. Export `.google.com` cookies** (excluding `__Host-*`) to `~/.config/geminiweb2api/cookies.json` (`%USERPROFILE%\.config\geminiweb2api\cookies.json` on Windows; see [Agent & Detailed Setup](./docs/AGENT_SETUP.md) for browser recipes and Windows Chrome fallbacks).

**3. Verify accounts, models, and live streaming:**

```bash
geminiweb2api doctor
geminiweb2api verify --account 4 --model carbon --mode tasks
```

**4. Launch the interactive menu:**

```bash
geminiweb2api
```

## Highlights

- **Multi-account routing (`/u/<N>/`) and pooling**: Target any signed-in Google account (`--account 4`, `u2/neon`) or round-robin across pooled accounts.
- **Chat & Tasks modes**: Use standard Chat (`carbon`, `neon`, `4-hydrogen`) or Gemini Tasks (`carbon:tasks`).
- **True incremental SSE streaming**: Streams thinking/task steps (`delta.reasoning_content`) and answer tokens (`delta.content`) as they arrive.
- **Automatic multi-turn continuity**: OpenAI `messages[]` calls automatically match conversation prefixes on `/v1/chat/completions`, plus named `--session <id>` reuse across CLI and MCP.
- **Temporary Chat by default**: Automated calls stay out of your Gemini sidebar history unless `--save-chat` or `"temporary": false` is passed.
- **Browser-agnostic with zero hidden daemons**: Never reads browser profiles automatically and never installs background services behind your back.

## Chat vs. Tasks

| **Mode** | **Reasoning effort** | **Web search** | **Execution** | **Best for** |
| --- | --- | --- | --- | --- |
| **Chat** (`<slug>`, e.g. `carbon`, `neon`) | Controllable (`reasoning_effort` / `--thinking`) | Unreliable (may not trigger) | Python-only sandbox; cannot execute shell commands or tests | Normal chatting, deep reasoning, and static code inspection without running tests |
| **Tasks** (`<slug>:tasks`, e.g. `carbon:tasks`) | Cannot force reasoning level | Reliable web search | Multi-step tool and research workflows | Web research, multi-step tasks, and default agent delegation |

**Which interface to use:**
- **HTTP API (`/v1/chat/completions`)**: Plug into coding harnesses, proxies, or OpenAI SDKs (OpenCode, OmniRoute, LiteLLM).
- **MCP server (`geminiweb2api mcp`)**: Attach to MCP-capable agents (Antigravity, Claude Code, Cursor) for on-demand `gemini_task` / `gemini_chat` calls.
- **CLI (`geminiweb2api task` / `chat`)**: Direct shell or script invocations from any directory.

## Usage

```bash
# Interactive arrow-key menu (auto-starts local server, live logs, account pool)
geminiweb2api

# Headless OpenAI-compatible HTTP server at http://127.0.0.1:8787/v1
geminiweb2api serve --host 127.0.0.1 --port 8787 --account 4

# Built-in stdio MCP server (wire across agents with `npx -y add-mcp "geminiweb2api mcp" --name gemini-web -g`)
geminiweb2api mcp

# Direct CLI shortcuts (use running server + pool if up, else direct fallback)
geminiweb2api task "Summarize RFC 9110."
geminiweb2api task --session rfc-thread "Now list the status code classes."
geminiweb2api chat --thinking "Compare B-trees and LSM trees."

# Inspect accounts, models, and saved sessions
geminiweb2api accounts
geminiweb2api models --account 4
geminiweb2api sessions
```

**Model specifiers** (accepted by `/v1/chat/completions` and `ask`):
- `<slug>` — Chat mode (`carbon`, `neon`, `4-hydrogen`, `auto`)
- `<slug>:tasks` — Tasks mode (`carbon:tasks`; ignores `reasoning_effort` since Gemini Web Tasks exposes none)
- `u<N>/<slug>[:tasks]` — Override `/u/<N>/` account per request (`u2/neon:tasks`)

| **Environment variable** | **Default** | **Purpose** |
| --- | --- | --- |
| `GEMINI_ACCOUNT_INDEX` | `4` | Default `/u/<N>/` account index |
| `GEMINI_COOKIES_FILE` | `~/.config/geminiweb2api/cookies.json` | JSON or Netscape `cookies.txt` path |
| `GEMINI_COOKIES_DB` | — | Direct Firefox/Zen `cookies.sqlite` path |
| `GEMINI_TEMPORARY_CHAT` | `true` | Keep calls out of Gemini sidebar history |
| `GEMINI_SERVER_URL` | `http://127.0.0.1:8787` | Warm server URL used by `task`, `chat`, and `mcp` |
| `GEMINI_API_KEY` | — | Optional Bearer token required on `/v1/*` |

## Documentation

- [Agent & Detailed Setup (`docs/AGENT_SETUP.md`)](./docs/AGENT_SETUP.md) — Browser cookie export recipes (Zen/Firefox SQLite, Chrome/Edge), agent verification checklist, and optional systemd user unit.
- [Harness & SDK Integrations (`docs/INTEGRATIONS.md`)](./docs/INTEGRATIONS.md) — OpenCode, OmniRoute, LiteLLM, Antigravity MCP, OpenAI Python SDK, and `curl` examples.

## License

[GNU GPL v3.0](./LICENSE)

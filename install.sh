#!/usr/bin/env bash
set -euo pipefail

EDITABLE=false
QUIET=false

for arg in "$@"; do
  case "$arg" in
    --editable) EDITABLE=true ;;
    --quiet) QUIET=true ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [--editable] [--quiet]

Non-interactive installer for geminiweb2api:
  - Installs the geminiweb2api CLI & server globally via `uv tool install`
  - Creates ~/.config/geminiweb2api (chmod 700)
  - Never scrapes browser cookies and never installs background daemons
  - Prints the Step 2 agent prompt and usage quick reference
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "Error: 'uv' is required but not installed." >&2
  echo "Install it from: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
fi

echo "Installing geminiweb2api CLI & server via uv (non-interactive)..."
if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/pyproject.toml" ]]; then
  if [[ "$EDITABLE" == "true" ]]; then
    uv tool install --force --editable "$SCRIPT_DIR"
  else
    uv tool install --force "$SCRIPT_DIR"
  fi
else
  SOURCE="${GEMINIWEB2API_SOURCE:-git+https://github.com/segfawlt/geminiweb2api.git}"
  uv tool install --force "$SOURCE"
fi

CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/geminiweb2api"
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"

if [[ "$QUIET" == "true" ]]; then
  exit 0
fi

cat <<EOF

========================================================================
INSTALLED: geminiweb2api (works from any directory; no daemon created)
========================================================================

--- STEP 2: AGENT CONTINUATION PROMPT (paste into any AI agent) --------
geminiweb2api is installed on PATH, and $CONFIG_DIR exists.
Please complete Step 2 (cookies + verification) from any working directory:

1. Follow docs/AGENT_SETUP.md to export ALL '.google.com' cookies EXCEPT
   '__Host-*' cookies from the user's signed-in browser (Zen, Firefox, Chrome,
   Brave, or Edge) into $CONFIG_DIR/cookies.json with permissions 600:
   [{"name":"...","value":"...","domain":".google.com","path":"/","secure":true}, ...]
   - Note: two cookies alone are not enough; export the full google.com jar.
   - If using Zen/Firefox SQLite, copy cookies.sqlite + -wal/-shm into a temp
     dir first to avoid DB locks, and choose the profile containing __Secure-1PSID.
   - Or ask the user to export google.com cookies if browser storage is locked/encrypted.
2. Run: geminiweb2api doctor
   Confirm __Secure-1PSID=present and identify which /u/<N> account exposes
   the target models (e.g., 4-hydrogen, neon, carbon).
3. Run live verification:
   geminiweb2api verify --account <N> --model <slug> --mode tasks
   Confirm it exits 0 with "PASS: All verification checks passed."
4. (Optional) Ask the user if they want to wire http://127.0.0.1:8787/v1 into
   a harness (OpenCode, OmniRoute, LiteLLM) or add 'geminiweb2api mcp'.
   If yes, inspect their live config first and follow docs/INTEGRATIONS.md.
------------------------------------------------------------------------

--- USAGE QUICK REFERENCE ----------------------------------------------
  Check accounts & cookies:
    geminiweb2api doctor

  List models for an account:
    geminiweb2api models --account 4

  Run Tasks or Chat from any directory (auto-uses running server + pool):
    geminiweb2api task "Your prompt"
    geminiweb2api task --session my-thread "Follow-up question"
    geminiweb2api chat --thinking "Your prompt"

  Start stdio MCP server (for Antigravity / Claude Code / Cursor):
    geminiweb2api mcp

  Start interactive menu (auto-starts server, logs, switch/pool accounts):
    geminiweb2api
    # or: geminiweb2api ui --host 127.0.0.1 --port 8787 --account 4

  Start standalone OpenAI-compatible HTTP API (headless, no daemon):
    geminiweb2api serve --host 127.0.0.1 --port 8787 --account 4

  Call via curl (Tasks + incremental SSE streaming):
    curl -N http://127.0.0.1:8787/v1/chat/completions \\
      -H "Content-Type: application/json" \\
      -d '{"model":"carbon:tasks","stream":true,"messages":[{"role":"user","content":"Hello"}]}'
========================================================================
EOF

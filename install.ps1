param(
    [switch]$Editable,
    [switch]$Quiet,
    [switch]$Help
)

$prevErrorAction = $ErrorActionPreference
$ErrorActionPreference = "Stop"

try {
    if ($Help) {
        @'
Usage: .\install.ps1 [-Editable] [-Quiet] [-Help]

Non-interactive installer for geminiweb2api:
  - Installs the geminiweb2api CLI & server globally via `uv tool install`
  - Creates ~\.config\geminiweb2api
  - Never scrapes browser cookies and never installs background daemons
  - Prints the Step 2 agent prompt and usage quick reference
'@ | Write-Output
        return
    }

    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw "Error: 'uv' is required but not installed.`nInstall it from: https://docs.astral.sh/uv/getting-started/installation/"
    }

    $ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { "" }
    $LocalPyproject = if ($ScriptDir) { Join-Path $ScriptDir "pyproject.toml" } else { "" }

    Write-Host "Installing geminiweb2api CLI & server via uv (non-interactive)..."
    $ErrorActionPreference = "Continue"
    if ($LocalPyproject -and (Test-Path $LocalPyproject)) {
        if ($Editable) {
            & uv tool install --force --editable $ScriptDir
        }
        else {
            & uv tool install --force $ScriptDir
        }
    }
    else {
        $Source = if ($env:GEMINIWEB2API_SOURCE) { $env:GEMINIWEB2API_SOURCE } else { "git+https://github.com/segfawlt/geminiweb2api.git" }
        & uv tool install --force $Source
    }
    $installExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($installExit -ne 0) {
        throw "uv tool install failed with exit code $installExit"
    }

    $ConfigDir = Join-Path $HOME ".config\geminiweb2api"
    New-Item -ItemType Directory -Path $ConfigDir -Force | Out-Null

    if ($Quiet) {
        return
    }

    $Summary = @'

========================================================================
INSTALLED: geminiweb2api (works from any directory; no daemon created)
========================================================================

--- STEP 2: AGENT CONTINUATION PROMPT (paste into any AI agent) --------
geminiweb2api is installed on PATH, and __CONFIG_DIR__ exists.
Please complete Step 2 (cookies + verification) from any working directory:

1. Follow docs/AGENT_SETUP.md to export ALL '.google.com' cookies EXCEPT
   '__Host-*' cookies from the user's signed-in browser (Zen, Firefox, Chrome,
   Brave, or Edge) into __CONFIG_DIR__\cookies.json:
   [{"name":"...","value":"...","domain":".google.com","path":"/","secure":true}, ...]
   - Note: two cookies alone are not enough; export the full google.com jar.
   - If using Firefox/Zen SQLite on Windows, look under
     %APPDATA%\Mozilla\Firefox\Profiles or %APPDATA%\zen\Profiles, copy
     cookies.sqlite + -wal/-shm into a temp dir first to avoid DB locks, and
     choose the profile containing __Secure-1PSID.
   - On Windows Chrome/Edge/Brave (v127+), App-Bound Encryption may block
     CLI decryption; use Firefox/Zen or Method C (extension export) in
     docs/AGENT_SETUP.md if blocked.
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

  Call via curl.exe in PowerShell (Tasks + incremental SSE streaming):
    curl.exe -N http://127.0.0.1:8787/v1/chat/completions `
      -H "Content-Type: application/json" `
      -d '{\"model\":\"carbon:tasks\",\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"Hello\"}]}'
========================================================================
'@
    Write-Output ($Summary.Replace("__CONFIG_DIR__", $ConfigDir))
}
finally {
    $ErrorActionPreference = $prevErrorAction
}

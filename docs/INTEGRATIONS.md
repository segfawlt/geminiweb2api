# Harness & Client Integrations

`geminiweb2api` exposes a standard OpenAI-compatible HTTP endpoint on localhost.

> **Agent note:** Before editing any user harness config, inspect the user's live config file on disk first so you merge into their exact schema and never overwrite existing providers.

## Connection Defaults

- **Base URL:** `http://127.0.0.1:8787/v1`
- **API key:** `unused` (or `$GEMINI_API_KEY` if you set one)
- **Models:** `carbon:tasks`, `carbon`, `neon`, `neon:tasks`, `4-hydrogen`, `auto` (or `u<N>/<slug>[:tasks]` to target a specific `/u/<N>` account)
- **Capabilities:** Text + incremental streaming (`reasoning_content` + `content`). No native OpenAI function/tool calling.

Start the server before testing any integration:

```bash
geminiweb2api serve --host 127.0.0.1 --port 8787 --account 4
```

---

## OpenCode (`opencode.json`)

Add `geminiweb2api` under `provider` in `~/.config/opencode/opencode.json` (or project `opencode.json`):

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
        "carbon:tasks": {
          "name": "Gemini 4 Carbon (Tasks)",
          "tool_call": false
        },
        "carbon": {
          "name": "Gemini 4 Carbon (Chat)",
          "tool_call": true,
          "reasoning": true,
          "interleaved": "reasoning_content"
        },
        "neon": {
          "name": "Gemini 4 Neon (Chat)",
          "tool_call": true,
          "reasoning": true,
          "interleaved": "reasoning_content"
        },
        "4-hydrogen": {
          "name": "Gemini 4 Hydrogen (Chat)",
          "tool_call": true,
          "reasoning": true,
          "interleaved": "reasoning_content"
        }
      }
    }
  }
}
```

## OmniRoute

Register a custom OpenAI-compatible provider in OmniRoute (via UI or its provider config):

- **Provider type:** OpenAI-Compatible
- **Base URL:** `http://127.0.0.1:8787/v1`
- **API Key:** `unused`
- **Model IDs:** `carbon:tasks`, `carbon`, `neon`, `4-hydrogen`

## LiteLLM (`config.yaml`)

```yaml
model_list:
  - model_name: gemini-carbon-tasks
    litellm_params:
      model: openai/carbon:tasks
      api_base: http://127.0.0.1:8787/v1
      api_key: unused
  - model_name: gemini-carbon
    litellm_params:
      model: openai/carbon
      api_base: http://127.0.0.1:8787/v1
      api_key: unused
```

## OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="unused")
stream = client.chat.completions.create(
    model="carbon:tasks",
    stream=True,
    messages=[{"role": "user", "content": "Summarize RFC 9110 in 3 bullets."}],
)
for chunk in stream:
    delta = chunk.choices[0].delta
    if getattr(delta, "reasoning_content", None):
        print(delta.reasoning_content, end="", flush=True)
    if delta.content:
        print(delta.content, end="", flush=True)
```

## Antigravity / MCP Harnesses (`geminiweb2api mcp`)

Register `geminiweb2api` as a stdio MCP server so agents get native `gemini_task`, `gemini_chat`, `gemini_models`, and `gemini_reset_session` tools without `curl`:

**One-liner across supported agents (`add-mcp`):**

```bash
npx -y add-mcp "geminiweb2api mcp" --name gemini-web -g
```

This automatically detects and configures Antigravity, Claude Code, Cursor, OpenCode, Codex, Gemini CLI, and VS Code (pass `-a <agent>` to target a specific harness).

**Manual JSON fallback (no Node.js required):**

```json
{
  "mcpServers": {
    "geminiweb2api": {
      "command": "geminiweb2api",
      "args": ["mcp"]
    }
  }
}
```

It automatically routes through your running `http://127.0.0.1:8787` server (sharing your active pool and live logs) or falls back to direct mode if stopped.

## Shell & CLI Subagents

Invoke `geminiweb2api` directly from any shell or delegated worker without an MCP wrapper (also auto-uses the running server when available):

```bash
# Tasks mode (streaming)
geminiweb2api task "Your prompt"

# Named multi-turn session
geminiweb2api task --session auth-audit "First question"
geminiweb2api task --session auth-audit "Follow-up question"

# Chat mode with extended thinking
geminiweb2api chat --thinking "Compare B-trees and LSM trees."
```

---

## Integration Smoke Test

Verify the running server responds to OpenAI-compatible discovery and streaming chat completions:

```bash
curl -fsS http://127.0.0.1:8787/v1/models

curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "carbon:tasks",
    "stream": true,
    "messages": [{"role": "user", "content": "What is 17 * 23? Reply with only the number."}]
  }'
```

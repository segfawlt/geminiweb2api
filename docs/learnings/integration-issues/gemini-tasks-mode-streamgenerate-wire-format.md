---
title: Gemini Tasks Mode Wire Format over StreamGenerate
category: integration-issues
module: src/geminiweb2api/protocol.py
tags: [gemini-web, tasks, wire-protocol]
problem_type: design-decision
date: 2026-12-08
---

# Gemini Tasks Mode Wire Format over StreamGenerate

## Context

Gemini Web offers both **Chat** and **Tasks** modes. Existing client libraries only implemented Chat (and Deep Research) and did not expose Tasks, while the modern Gemini Web frontend transmits prompts over `geminiweb-pa.clients6.google.com/v1/processSession` using base64 protobuf WebChannel frames.

## Guidance

Trigger Gemini Web **Tasks** mode directly over `StreamGenerate` by setting 0-based `inner[49] = 40` and `inner[83] = 1` (corresponding to 1-based protobuf fields `50 = 40` and `84 = 1` in `processSession`), and keep `thinking_int = 1` (`inner[80] = 1` and header field `15 = 1`) because Tasks does not expose a separate reasoning-effort dial.

## Why This Matters

- Avoids implementing and maintaining a stateful WebChannel/gSessionID protobuf transport just to run Tasks.
- Preserves true incremental `[[ "wrb.fr" ... ]]` chunk streaming for both task progress thoughts (`cand[37][0][0]`) and answer text (`cand[1][0]`).
- Prevents invalid `thinking_int = 2` flags from being sent in Tasks mode.

## When to Apply

Apply whenever sending `mode="tasks"` requests to `/u/<account>/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate`. Verified against `/u/4` `Carbon` (`95a4c0abcba24364`) and confirmed via `hNvQHb` server-recorded turn metadata ending in mode `40`.

## Examples

- `build_generate_request(..., mode="tasks", extended_thinking=True)` sets `inner[49] = 40`, `inner[83] = 1`, `inner[80] = 1`.
- `build_generate_request(..., mode="chat", extended_thinking=True)` leaves `inner[49] = None`, `inner[83] = None`, `inner[80] = 2`.

## References

0

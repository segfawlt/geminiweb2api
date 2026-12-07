---
title: Multi-Account Routing and Strict Dynamic Model Discovery
category: integration-issues
module: src/geminiweb2api/protocol.py
tags: [gemini-web, multi-account, model-discovery]
problem_type: integration-issue
date: 2026-12-08
---

# Multi-Account Routing and Strict Dynamic Model Discovery

## Problem

When a browser holds multiple signed-in Google accounts, hitting `https://gemini.google.com/app` always authenticates as account `/u/0`. Furthermore, hardcoding static model names/hex IDs fails across accounts and languages (e.g. Vietnamese `"Tự động"` vs `"Auto"`), and falling back to `None` silently omits the model header so Google runs Auto routing while callers believe a specific model was used.

## Symptoms

- `/app` returned only `Tự động` (`cf41b0e0dd7d53e5`) on `/u/0` even though `/u/4` and `/u/2` in the same browser session exposed `4 Hydrogen`, `Neon`, and `Carbon`.
- Passing aliases like `gemini-4`, `gemini-pro`, or `gemini-flash` resolved to `None`, sending an empty model header `{}` without raising an error.

## What Didn't Work

- Using separate cookies per account: Google stores all signed-in accounts in one shared `.google.com` cookie jar.
- Hardcoding static `Model` enums or falling back to default `None` when a lookup misses.

## Solution

1. Parameterize every Gemini Web URL (`app`, `batchexecute`, `StreamGenerate`) by account index `/u/<account>/` and scrape a fresh `SNlM0e` token per account.
2. Query `batchexecute` with `rpcid=otAQ7b` (`GET_USER_STATUS`) per account and parse `body[15]` dynamically (`model_id`, `display_name`, `description`, `capacity` at index `4`, `model_number` at index `17`).
3. Normalize `"Tự động"` / `"Auto"` to slug `auto` and raise `ValueError` listing discovered models whenever `resolve_model()` finds no match.

## Why This Works

Google routes multi-login sessions by URL path (`/u/<N>/`) and serves per-account model IDs, `capacity`, and `model_number` values in `otAQ7b`. Strict failure on unknown model names guarantees the `x-goog-ext-525001261-jspb` header and `inner[79]` always carry a real account-verified model.

## Prevention

- `tests/test_protocol.py` verifies `parse_model_spec`, `parse_models_from_status`, `auto`/`Tự động` normalization, and `ValueError` on unknown models.
- `geminiweb2api verify` asserts that an unknown model name raises `ValueError` before running a live request.

## References

0

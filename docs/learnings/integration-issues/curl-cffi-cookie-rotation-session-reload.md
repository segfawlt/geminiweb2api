---
title: Reload Cookies into a Fresh AsyncSession on Auth Failure
category: integration-issues
module: src/geminiweb2api/client.py
tags: [cookies, auth, curl-cffi, session-reload]
problem_type: runtime-error
date: 2026-12-08
---

# Reload Cookies into a Fresh AsyncSession on Auth Failure

## Problem

Long-running `geminiweb2api serve` processes fail with `SNlM0e access token not found on Gemini app page` once Google rotates the browser's session cookies (`__Secure-1PSIDTS`), even when `cookies_db` points at the browser's live SQLite store.

## Symptoms

- `GET /health` and `/v1/chat/completions` fail across `/u/0..4` with `{"detail":"SNlM0e access token not found on Gemini app page."}` while a fresh CLI `geminiweb2api doctor` against the same `cookies.sqlite` passes.
- Static `cookies.json` exports also go stale minutes after Google rotates tokens in the active browser.

## What Didn't Work

- Exporting a static `~/.config/geminiweb2api/cookies.json` snapshot once during setup.
- Reassigning `self._sessions[key].cookies = load_google_cookies(...)` on an existing `curl_cffi.AsyncSession` instance when `reload_cookies=True` was requested.

## Solution

1. Point the active pool entry (`pool.json`) or `GEMINI_COOKIES_DB` at the browser's live `cookies.sqlite` (for example Zen's active profile DB) rather than a static JSON snapshot.
2. In `GeminiWebClient._get_session` (`src/geminiweb2api/client.py`), when `reload_cookies=True` and a session is already cached, pop and `await old.close()` the existing `creq.AsyncSession`, then construct a fresh `creq.AsyncSession(impersonate="chrome")` populated from `load_google_cookies(...)`.
3. In `GeminiWebClient.ensure_account`, if a cached `AsyncSession` was reused and loading `/u/<acct>/app` or `otAQ7b` fails, retry once with `reload_cookies=True`.

## Why This Works

Reusing a `curl_cffi.AsyncSession` retains libcurl's in-memory cookie jar across requests. Closing and replacing the `AsyncSession` forces a clean jar load from `cookies_db` / `cookies_file`, picking up Google's latest rotated tokens immediately without restarting the server. See also [Google Cookie Jar Requirements and Locked SQLite Extraction](./google-cookie-jar-and-sqlite-extraction.md).

## Prevention

- `tests/test_client.py` (`test_ensure_account_reloads_cookies_into_fresh_session_on_cached_auth_failure`) seeds a stale cached session, simulates missing `SNlM0e`, and asserts the old session is closed and replaced with a fresh `AsyncSession` holding reloaded cookies.

## References

0

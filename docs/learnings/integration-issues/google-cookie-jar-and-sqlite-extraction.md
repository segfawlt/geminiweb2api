---
title: Google Cookie Jar Requirements and Locked SQLite Extraction
category: integration-issues
module: src/geminiweb2api/cookies.py
tags: [cookies, auth, sqlite]
problem_type: integration-issue
date: 2026-12-08
---

# Google Cookie Jar Requirements and Locked SQLite Extraction

## Problem

Passing only `__Secure-1PSID` and `__Secure-1PSIDTS` fails multi-account Gemini Web auth or omits `SNlM0e` on `/u/<N>/app`, while reading Zen/Firefox `cookies.sqlite` directly can hit SQLite locks, miss recent WAL transactions, or select an unused empty `*.Default*` profile.

## Symptoms

- `GET https://gemini.google.com/u/4/app` returned HTTP 200 without `SNlM0e` when only 1–2 cookies or a stale profile's `cookies.sqlite` was loaded.
- Loading `__Host-` prefixed cookies from `accounts.google.com` into subdomain cookie jars fails domain matching.

## What Didn't Work

- Reading only `__Secure-1PSID` / `__Secure-1PSIDTS` via env vars.
- Picking the first lexicographical `*.Default*/cookies.sqlite` (which matched an empty profile with only `NID` instead of the active profile with `__Secure-1PSID`).

## Solution

1. Load the full `.google.com` cookie jar (JSON, Netscape `cookies.txt`, or SQLite) while skipping `__Host-*` cookies.
2. When reading SQLite, copy `cookies.sqlite` along with `-wal` and `-shm` sidecar files into a scoped `tempfile.TemporaryDirectory()` before querying `moz_cookies WHERE host LIKE '%google.com'` so the browser DB is never locked and zero temp files leak.
3. Keep browser scraping out of `geminiweb2api` itself; document the SQLite/JSON export snippet in `README.md` so users or their agents pick the right profile containing `__Secure-1PSID`.

## Why This Works

Copying `-wal`/`-shm` preserves uncommitted browser cookie rotations, excluding `__Host-*` avoids jar domain-matching rejections, and loading the full `google.com` jar satisfies Google's multi-account session checks. See also [Reload Cookies into a Fresh AsyncSession on Auth Failure](./curl-cffi-cookie-rotation-session-reload.md).

## Prevention

- `tests/test_cookies.py` tests JSON, Netscape `cookies.txt`, and SQLite loading, verifying non-Google and `__Host-*` cookies are filtered out.
- `geminiweb2api doctor` reports cookie count and `__Secure-1PSID=present` without printing cookie secrets.

## References

0

# Learnings Index

Indexed catalog of durable lessons captured by the `compound` skill. Check entries with relevant
tags before non-trivial work.

## Pending Terms

## Promote Candidates

Lessons referenced 3+ times. Promotion is a user decision.

## integration-issues/

- [Multi-Account Routing and Strict Dynamic Model Discovery](./integration-issues/multi-account-routing-and-dynamic-model-discovery.md) — Route Gemini Web requests via `/u/<index>/` paths and resolve `otAQ7b` models strictly without silent fallback. `#gemini-web #multi-account #model-discovery`
- [Gemini Tasks Mode Wire Format over StreamGenerate](./integration-issues/gemini-tasks-mode-streamgenerate-wire-format.md) — Trigger Gemini Web Tasks mode via `inner[49]=40` and `inner[83]=1` on `StreamGenerate` instead of WebChannel protobuf. `#gemini-web #tasks #wire-protocol`
- [Google Cookie Jar Requirements and Locked SQLite Extraction](./integration-issues/google-cookie-jar-and-sqlite-extraction.md) — Load the full `google.com` cookie jar excluding `__Host-*` and copy `-wal`/`-shm` when reading Zen/Firefox `cookies.sqlite`. `#cookies #auth #sqlite`
- [Reload Cookies into a Fresh AsyncSession on Auth Failure](./integration-issues/curl-cffi-cookie-rotation-session-reload.md) — Close and replace cached `curl_cffi.AsyncSession` instances when reloading cookies after Google token rotation. `#cookies #auth #curl-cffi #session-reload`

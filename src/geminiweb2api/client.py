"""Async Gemini Web client with multi-account routing, multi-jar support, Tasks mode, and streaming."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from curl_cffi import requests as creq

from geminiweb2api.cookies import load_google_cookies, save_google_cookies_json
from geminiweb2api.protocol import (
    IncrementalStreamParser,
    ModelInfo,
    StreamChunk,
    app_url,
    batchexecute_url,
    build_generate_request,
    extract_access_token,
    extract_masked_email,
    parse_models_from_status,
    resolve_model,
    stream_generate_url,
)

SourceKey = tuple[str | None, str | None]


def default_temporary() -> bool:
    """Whether API calls default to Temporary Chat (keeps sidebar clean)."""
    return os.getenv("GEMINI_TEMPORARY_CHAT", "true").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def default_idle_timeout() -> float:
    """Seconds of stream silence allowed before aborting a stalled response (0 disables)."""
    raw = os.getenv("GEMINI_IDLE_TIMEOUT", "30").strip()
    if not raw:
        return 30.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 30.0


def default_max_concurrency() -> int:
    """Max concurrent streams allowed per Google account (<= 0 disables queuing)."""
    raw = os.getenv("GEMINI_MAX_CONCURRENCY", "2").strip()
    if not raw:
        return 2
    try:
        return max(0, int(raw))
    except ValueError:
        return 2


@dataclass
class AccountSession:
    """Cached auth token and discovered models for a specific `/u/<index>/` account."""

    account: int
    access_token: str
    models: list[ModelInfo]
    email_hint: str | None
    initialized_at: float
    final_url: str = ""


class GeminiWebClient:
    """Direct async HTTP client for Gemini Web supporting multiple cookie jars and `/u/<N>/` slots."""

    def __init__(
        self,
        default_account: int | None = None,
        cookies_file: Path | None = None,
        cookies_db: Path | None = None,
        timeout: float = 180.0,
        idle_timeout: float | None = None,
        max_concurrency: int | None = None,
    ) -> None:
        env_acct = os.getenv("GEMINI_ACCOUNT_INDEX", "4").strip()
        self.default_account = default_account if default_account is not None else int(env_acct)
        self.cookies_file = cookies_file
        self.cookies_db = cookies_db
        self.timeout = timeout
        self.idle_timeout = (
            default_idle_timeout() if idle_timeout is None else max(0.0, float(idle_timeout))
        )
        self.max_concurrency = (
            default_max_concurrency()
            if max_concurrency is None
            else max(0, int(max_concurrency))
        )

        self._sessions: dict[SourceKey, creq.AsyncSession] = {}
        self._session_sources: dict[SourceKey, tuple[Path | None, Path | None]] = {}
        self._accounts: dict[tuple[SourceKey, int], AccountSession] = {}
        self._locks: dict[tuple[SourceKey, int], asyncio.Lock] = {}
        self._semaphores: dict[tuple[SourceKey, int], asyncio.Semaphore] = {}
        self._global_lock = asyncio.Lock()

    def _source_key(
        self,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
    ) -> tuple[SourceKey, Path | None, Path | None]:
        c_file = Path(cookies_file) if cookies_file is not None else self.cookies_file
        c_db = Path(cookies_db) if cookies_db is not None else self.cookies_db
        key: SourceKey = (
            str(c_file) if c_file is not None else None,
            str(c_db) if c_db is not None else None,
        )
        return key, c_file, c_db

    async def _get_session(
        self,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
        reload_cookies: bool = False,
    ) -> creq.AsyncSession:
        key, c_file, c_db = self._source_key(cookies_file, cookies_db)
        async with self._global_lock:
            if reload_cookies and key in self._sessions:
                old = self._sessions.pop(key)
                self._session_sources.pop(key, None)
                await old.close()
            if key not in self._sessions:
                sess = creq.AsyncSession(impersonate="chrome")
                sess.cookies = load_google_cookies(cookies_file=c_file, cookies_db=c_db)
                self._sessions[key] = sess
                self._session_sources[key] = (c_file, c_db)
            return self._sessions[key]

    def _persist_session_cookies(self, key: SourceKey, sess: creq.AsyncSession) -> bool:
        c_file, c_db = self._session_sources.get(key, (self.cookies_file, self.cookies_db))
        try:
            return save_google_cookies_json(
                sess.cookies,
                cookies_file=c_file,
                cookies_db=c_db,
            )
        except Exception:
            return False

    def _account_lock(self, key: SourceKey, account: int) -> asyncio.Lock:
        lock_key = (key, account)
        if lock_key not in self._locks:
            self._locks[lock_key] = asyncio.Lock()
        return self._locks[lock_key]

    def _account_semaphore(self, key: SourceKey, account: int) -> asyncio.Semaphore | None:
        if self.max_concurrency <= 0:
            return None
        sem_key = (key, account)
        if sem_key not in self._semaphores:
            self._semaphores[sem_key] = asyncio.Semaphore(self.max_concurrency)
        return self._semaphores[sem_key]

    async def ensure_account(
        self,
        account: int | None = None,
        force_refresh: bool = False,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
    ) -> AccountSession:
        """Initialize `/u/<account>/` session token and fetch its live model list."""
        acct = self.default_account if account is None else account
        key, c_file, c_db = self._source_key(cookies_file, cookies_db)
        cache_key = (key, acct)

        async with self._account_lock(key, acct):
            if cache_key in self._accounts and not force_refresh:
                return self._accounts[cache_key]

            had_cached_session = key in self._sessions
            max_attempts = 1 if (force_refresh or not had_cached_session) else 2
            last_exc: Exception | None = None

            for attempt in range(max_attempts):
                try:
                    session = await self._get_session(
                        cookies_file=c_file,
                        cookies_db=c_db,
                        reload_cookies=(force_refresh or attempt > 0),
                    )
                    url = app_url(acct)
                    page = await session.get(url, timeout=30, allow_redirects=True)
                    if page.status_code != 200:
                        raise RuntimeError(f"Failed to load {url}: HTTP {page.status_code}")

                    access_token = extract_access_token(page.text, str(page.url))
                    email_hint = extract_masked_email(page.text)

                    rpc_resp = await session.post(
                        batchexecute_url(acct),
                        params={"rpcids": "otAQ7b"},
                        data={
                            "at": access_token,
                            "f.req": json.dumps([[["otAQ7b", "[]", None, "generic"]]]),
                        },
                        headers={
                            "Origin": "https://gemini.google.com",
                            "Referer": url,
                            "X-Same-Domain": "1",
                        },
                        timeout=30,
                    )
                    if rpc_resp.status_code != 200:
                        raise RuntimeError(
                            f"GET_USER_STATUS failed on /u/{acct}: HTTP {rpc_resp.status_code}"
                        )

                    models = parse_models_from_status(rpc_resp.text)
                    if not models:
                        raise RuntimeError(f"No models parsed from GET_USER_STATUS on /u/{acct}.")

                    info = AccountSession(
                        account=acct,
                        access_token=access_token,
                        models=models,
                        email_hint=email_hint,
                        initialized_at=time.time(),
                        final_url=str(page.url),
                    )
                    self._accounts[cache_key] = info
                    async with self._global_lock:
                        self._persist_session_cookies(key, session)
                    return info
                except Exception as exc:
                    last_exc = exc
                    if attempt + 1 >= max_attempts:
                        raise

            assert last_exc is not None
            raise last_exc

    async def list_models(
        self,
        account: int | None = None,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
    ) -> list[ModelInfo]:
        info = await self.ensure_account(
            account,
            cookies_file=cookies_file,
            cookies_db=cookies_db,
        )
        return list(info.models)

    async def list_accounts(
        self,
        max_index: int = 5,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
    ) -> list[dict[str, Any]]:
        """Probe `/u/0..max_index-1` and report signed-in accounts and models."""
        results: list[dict[str, Any]] = []
        seen_emails: dict[str, int] = {}
        for idx in range(max_index):
            try:
                info = await self.ensure_account(
                    idx,
                    cookies_file=cookies_file,
                    cookies_db=cookies_db,
                )
                email = info.email_hint or "unknown"
                item: dict[str, Any] = {
                    "account": idx,
                    "email": email,
                    "models": [
                        {
                            "slug": m.slug,
                            "display_name": m.display_name,
                            "model_id": m.model_id,
                        }
                        for m in info.models
                    ],
                }
                if email != "unknown":
                    if email in seen_emails:
                        item["duplicate_of"] = seen_emails[email]
                    else:
                        seen_emails[email] = idx
                results.append(item)
            except Exception as exc:
                results.append({"account": idx, "error": str(exc), "models": []})
        return results

    async def stream(
        self,
        prompt: str,
        model: str,
        mode: str = "chat",
        account: int | None = None,
        extended_thinking: bool = False,
        cid: str = "",
        rid: str = "",
        rcid: str = "",
        context: str = "",
        temporary: bool | None = None,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Stream incremental thinking and text deltas from Gemini Web."""
        acct = self.default_account if account is None else account
        use_temp = default_temporary() if temporary is None else temporary
        key, _c_file, _c_db = self._source_key(cookies_file, cookies_db)
        sem = self._account_semaphore(key, acct)

        async with contextlib.AsyncExitStack() as stack:
            if sem is not None:
                await stack.enter_async_context(sem)

            for attempt in range(2):
                acct_info = await self.ensure_account(
                    acct,
                    force_refresh=(attempt > 0),
                    cookies_file=cookies_file,
                    cookies_db=cookies_db,
                )
                model_info = resolve_model(acct_info.models, model)
                headers, inner_json = build_generate_request(
                    prompt=prompt,
                    model=model_info,
                    mode=mode,
                    extended_thinking=extended_thinking,
                    cid=cid,
                    rid=rid,
                    rcid=rcid,
                    context=context,
                    temporary=use_temp,
                )
                headers["Referer"] = app_url(acct)
                data = {
                    "at": acct_info.access_token,
                    "f.req": json.dumps([None, inner_json], separators=(",", ":"), ensure_ascii=False),
                }

                session = await self._get_session(cookies_file=cookies_file, cookies_db=cookies_db)
                resp = await session.post(
                    stream_generate_url(acct),
                    params={"hl": "en", "_reqid": "100000", "rt": "c"},
                    headers=headers,
                    data=data,
                    timeout=self.timeout,
                    stream=True,
                )

                yielded_output = False
                try:
                    if resp.status_code in (401, 403) and attempt == 0:
                        await resp.aclose()
                        continue
                    if resp.status_code != 200:
                        body_preview = (await resp.atext())[:300]
                        raise RuntimeError(
                            f"StreamGenerate failed on /u/{acct}: HTTP {resp.status_code} {body_preview}"
                        )

                    parser = IncrementalStreamParser()
                    utf8_decoder = codecs.getincrementaldecoder("utf-8")("replace")
                    got_chunk = False
                    raw_iter = resp.aiter_content().__aiter__()
                    last_output_mono = time.monotonic()

                    try:
                        while True:
                            if self.idle_timeout > 0:
                                remaining = self.idle_timeout - (time.monotonic() - last_output_mono)
                                if remaining <= 0:
                                    raise TimeoutError(
                                        f"Gemini Web stream stalled on /u/{acct} ({model_info.slug}:{mode}) "
                                        f"— no output for {self.idle_timeout:.0f}s."
                                    )
                                try:
                                    raw_bytes = await asyncio.wait_for(
                                        raw_iter.__anext__(), timeout=remaining
                                    )
                                except StopAsyncIteration:
                                    break
                                except TimeoutError as exc:
                                    raise TimeoutError(
                                        f"Gemini Web stream stalled on /u/{acct} ({model_info.slug}:{mode}) "
                                        f"— no output for {self.idle_timeout:.0f}s."
                                    ) from exc
                            else:
                                try:
                                    raw_bytes = await raw_iter.__anext__()
                                except StopAsyncIteration:
                                    break

                            if not raw_bytes:
                                continue
                            text_part = utf8_decoder.decode(raw_bytes, final=False)
                            for delta in parser.feed(text_part):
                                got_chunk = True
                                if delta.thoughts_delta or delta.text_delta:
                                    last_output_mono = time.monotonic()
                                    yielded_output = True
                                yield delta

                        tail = utf8_decoder.decode(b"", final=True)
                        if tail:
                            for delta in parser.feed(tail):
                                got_chunk = True
                                if delta.thoughts_delta or delta.text_delta:
                                    yielded_output = True
                                yield delta
                    except TimeoutError:
                        if not yielded_output and attempt == 0:
                            continue
                        raise

                    if not got_chunk and attempt == 0:
                        continue
                    return
                finally:
                    await resp.aclose()
                    if resp.status_code == 200:
                        async with self._global_lock:
                            self._persist_session_cookies(key, session)

    async def generate(
        self,
        prompt: str,
        model: str,
        mode: str = "chat",
        account: int | None = None,
        extended_thinking: bool = False,
        cid: str = "",
        rid: str = "",
        rcid: str = "",
        context: str = "",
        temporary: bool | None = None,
        cookies_file: Path | str | None = None,
        cookies_db: Path | str | None = None,
    ) -> dict[str, Any]:
        """Collect a complete generation (thoughts + answer text) from Gemini Web."""
        acct = self.default_account if account is None else account
        use_temp = default_temporary() if temporary is None else temporary
        acct_info = await self.ensure_account(
            acct,
            cookies_file=cookies_file,
            cookies_db=cookies_db,
        )
        model_info = resolve_model(acct_info.models, model)

        thoughts_parts: list[str] = []
        text_parts: list[str] = []
        last_cid: str | None = cid or None
        last_rid: str | None = rid or None
        last_rcid: str | None = rcid or None
        last_context: str | None = context or None

        async for chunk in self.stream(
            prompt=prompt,
            model=model,
            mode=mode,
            account=acct,
            extended_thinking=extended_thinking,
            cid=cid,
            rid=rid,
            rcid=rcid,
            context=context,
            temporary=use_temp,
            cookies_file=cookies_file,
            cookies_db=cookies_db,
        ):
            if chunk.thoughts_delta:
                thoughts_parts.append(chunk.thoughts_delta)
            if chunk.text_delta:
                text_parts.append(chunk.text_delta)
            if chunk.cid:
                last_cid = chunk.cid
            if chunk.rid:
                last_rid = chunk.rid
            if chunk.rcid:
                last_rcid = chunk.rcid
            if chunk.context:
                last_context = chunk.context

        return {
            "text": "".join(text_parts),
            "thoughts": "".join(thoughts_parts),
            "model": model_info.display_name,
            "model_slug": model_info.slug,
            "model_id": model_info.model_id,
            "account": acct,
            "mode": mode,
            "cid": last_cid,
            "rid": last_rid,
            "rcid": last_rcid,
            "context": last_context,
            "temporary": use_temp,
        }

    async def close(self) -> None:
        async with self._global_lock:
            for key, sess in list(self._sessions.items()):
                self._persist_session_cookies(key, sess)
                await sess.close()
            self._sessions.clear()
            self._session_sources.clear()

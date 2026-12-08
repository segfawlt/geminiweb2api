"""Standalone OpenAI-compatible FastAPI server for Gemini Web."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from geminiweb2api.client import GeminiWebClient
from geminiweb2api.pool import AccountPool, PoolEntry
from geminiweb2api.protocol import parse_model_spec, resolve_model
from geminiweb2api.sessions import SessionState, SessionStore
from geminiweb2api.tracker import RequestTracker
from geminiweb2api.tool_bridge import (
    TOOL_UNAVAILABLE_SYSTEM_MESSAGE,
    ToolCallStreamFilter,
    allowed_tool_names,
    build_tool_prompt,
    extract_tool_param_types,
    format_assistant_tool_calls_xml,
    format_tool_result_block,
    parse_tool_calls,
    strip_tool_markup,
)


class ChatMessage(BaseModel):
    role: str
    content: str | list[Any] | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class ChatCompletionRequest(BaseModel):
    model: str
    messages: list[ChatMessage]
    stream: bool = False
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None
    extended_thinking: bool | None = None
    mode: Literal["chat", "tasks"] | None = None
    account: int | None = None
    session_id: str | None = None
    temporary: bool | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None


class PoolActiveRequest(BaseModel):
    id: str


class PoolStrategyRequest(BaseModel):
    strategy: Literal["single", "round_robin"]


class PoolEntryRequest(BaseModel):
    account: int
    cookies_file: str | None = None
    cookies_db: str | None = None
    label: str = ""
    enabled: bool = True
    id: str | None = None


def _extract_text_content(content: str | list[Any] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        elif isinstance(item, str):
            parts.append(item)
    return "\n".join(p for p in parts if p)


def _canonical_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or tc.get("name") or "").strip()
        raw_args = fn.get("arguments") if fn else tc.get("arguments")
        if isinstance(raw_args, dict):
            args_norm = json.dumps(raw_args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        elif isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                args_norm = json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            except Exception:
                args_norm = raw_args.strip()
        else:
            args_norm = "{}"
        out.append({"id": str(tc.get("id") or ""), "name": name, "arguments": args_norm})
    return out


def canonicalize_assistant_reply(
    content: str,
    tool_calls: list[dict[str, Any]] | None = None,
) -> str:
    """Create a deterministic string representation of an assistant reply for prefix hashing."""
    text = content.strip()
    if not tool_calls:
        return text
    calls_json = json.dumps(_canonical_tool_calls(tool_calls), ensure_ascii=False, separators=(",", ":"))
    return f"{text}\n__TOOL_CALLS__:{calls_json}" if text else f"__TOOL_CALLS__:{calls_json}"


def canonicalize_message(msg: ChatMessage) -> tuple[str, str]:
    """Convert an OpenAI `ChatMessage` into a deterministic `(role, canonical_text)` pair."""
    role = msg.role.strip().lower()
    text = _extract_text_content(msg.content).strip()
    if role == "assistant" and msg.tool_calls:
        return role, canonicalize_assistant_reply(text, msg.tool_calls)
    if role == "tool":
        return role, f"{msg.tool_call_id or ''}|{msg.name or ''}|{text}"
    return role, text


def format_incremental_messages(messages: list[ChatMessage]) -> str:
    """Format trailing follow-up messages (`user` and/or `tool` results) on an existing thread."""
    if not messages:
        return ""
    if len(messages) == 1 and messages[0].role.strip().lower() == "user":
        return _extract_text_content(messages[0].content)
    blocks: list[str] = []
    for msg in messages:
        role = msg.role.strip().lower()
        text = _extract_text_content(msg.content)
        if role == "tool":
            blocks.append(format_tool_result_block(msg.tool_call_id, msg.name, text))
        elif role == "assistant" and msg.tool_calls:
            blocks.append(format_assistant_tool_calls_xml(msg.tool_calls, text))
        else:
            blocks.append(text)
    return "\n\n".join(b for b in blocks if b)


def format_messages(
    messages: list[ChatMessage],
    tool_prompt: str = "",
    unavailable_notice: str = "",
) -> str:
    """Format OpenAI chat messages (and optional tool rules) into a Gemini Web prompt."""
    if not messages and not tool_prompt and not unavailable_notice:
        return ""
    if (
        len(messages) == 1
        and messages[0].role.lower() == "user"
        and not tool_prompt
        and not unavailable_notice
    ):
        return _extract_text_content(messages[0].content)

    system_blocks: list[str] = []
    turns: list[str] = []
    for msg in messages:
        role = msg.role.lower()
        text = _extract_text_content(msg.content)
        if role in ("system", "developer"):
            if text:
                system_blocks.append(text)
        elif role == "assistant":
            body = format_assistant_tool_calls_xml(msg.tool_calls, text) if msg.tool_calls else text
            if body:
                turns.append(f"Assistant: {body}")
        elif role == "tool":
            turns.append(format_tool_result_block(msg.tool_call_id, msg.name, text))
        else:
            turns.append(f"User: {text}")

    if tool_prompt:
        system_blocks.append(tool_prompt)
    elif unavailable_notice:
        system_blocks.append(unavailable_notice)

    sections: list[str] = []
    if system_blocks:
        sections.append("System:\n" + "\n\n".join(system_blocks))
    if turns:
        sections.append("\n\n".join(turns))
    return "\n\n".join(sections)


def _require_api_key(authorization: str | None = Header(default=None)) -> None:
    expected = os.getenv("GEMINI_API_KEY", "").strip()
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer API key.",
        )
    token = authorization.removeprefix("Bearer ").strip()
    if token != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
        )


def create_app(
    default_account: int | None = None,
    pool: AccountPool | None = None,
    log_callback: Callable[[str], None] | None = None,
    client: GeminiWebClient | None = None,
    session_store: SessionStore | None = None,
    tracker: RequestTracker | None = None,
) -> FastAPI:
    env_acct = int(os.getenv("GEMINI_ACCOUNT_INDEX", "4").strip())
    resolved_default = default_account if default_account is not None else env_acct
    active_pool = pool or AccountPool.load(default_account=resolved_default)
    web_client = client or GeminiWebClient(default_account=active_pool.active_entry().account)
    sessions = session_store or SessionStore.load()
    active_tracker = tracker or RequestTracker()

    def _emit_log(msg: str) -> None:
        if log_callback is not None:
            log_callback(msg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if client is None:
            await web_client.close()

    app = FastAPI(
        title="geminiweb2api",
        description="Standalone OpenAI-compatible HTTP proxy for Gemini Web (multi-account, sessions, pool, Chat & Tasks)",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.pool = active_pool
    app.state.client = web_client
    app.state.sessions = sessions
    app.state.tracker = active_tracker

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        entry = active_pool.active_entry()
        try:
            acct = await web_client.ensure_account(
                entry.account,
                cookies_file=entry.cookies_file,
                cookies_db=entry.cookies_db,
            )
            return {
                "status": "ok",
                "active_id": entry.id,
                "strategy": active_pool.strategy,
                "default_account": acct.account,
                "email": acct.email_hint,
                "models": [m.slug for m in acct.models],
            }
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/v1/accounts", dependencies=[Depends(_require_api_key)])
    async def get_accounts(max_index: int = 5) -> dict[str, Any]:
        entry = active_pool.active_entry()
        accounts = await web_client.list_accounts(
            max_index=max_index,
            cookies_file=entry.cookies_file,
            cookies_db=entry.cookies_db,
        )
        return {
            "active_id": entry.id,
            "default_account": entry.account,
            "accounts": accounts,
        }

    @app.get("/v1/models", dependencies=[Depends(_require_api_key)])
    async def list_models(account: int | None = None) -> dict[str, Any]:
        entry = active_pool.select(override_account=account)
        try:
            models = await web_client.list_models(
                account=entry.account,
                cookies_file=entry.cookies_file,
                cookies_db=entry.cookies_db,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        created = int(time.time())
        data: list[dict[str, Any]] = []
        for m in models:
            for model_id in (m.slug, f"{m.slug}:tasks"):
                data.append(
                    {
                        "id": model_id,
                        "object": "model",
                        "created": created,
                        "owned_by": "google-gemini-web",
                        "display_name": m.display_name,
                    }
                )
        return {"object": "list", "data": data}

    @app.get("/v1/pool", dependencies=[Depends(_require_api_key)])
    async def get_pool() -> dict[str, Any]:
        return active_pool.to_dict()

    @app.post("/v1/pool/active", dependencies=[Depends(_require_api_key)])
    async def set_pool_active(req: PoolActiveRequest) -> dict[str, Any]:
        try:
            chosen = active_pool.set_active(req.id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        active_pool.save()
        _emit_log(f"pool: switched active -> {chosen.id} (/u/{chosen.account})")
        return active_pool.to_dict()

    @app.post("/v1/pool/strategy", dependencies=[Depends(_require_api_key)])
    async def set_pool_strategy(req: PoolStrategyRequest) -> dict[str, Any]:
        active_pool.set_strategy(req.strategy)
        active_pool.save()
        _emit_log(f"pool: strategy -> {active_pool.strategy}")
        return active_pool.to_dict()

    @app.post("/v1/pool/entries", dependencies=[Depends(_require_api_key)])
    async def add_pool_entry(req: PoolEntryRequest) -> dict[str, Any]:
        entry = active_pool.add_entry(
            account=req.account,
            cookies_file=req.cookies_file,
            cookies_db=req.cookies_db,
            label=req.label,
            entry_id=req.id,
            enabled=req.enabled,
        )
        active_pool.save()
        _emit_log(f"pool: added {entry.id} (/u/{entry.account})")
        return active_pool.to_dict()

    @app.delete("/v1/pool/entries/{entry_id}", dependencies=[Depends(_require_api_key)])
    async def delete_pool_entry(entry_id: str) -> dict[str, Any]:
        try:
            active_pool.remove_entry(entry_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        active_pool.save()
        _emit_log(f"pool: removed {entry_id}")
        return active_pool.to_dict()

    @app.get("/v1/sessions", dependencies=[Depends(_require_api_key)])
    async def get_sessions() -> dict[str, Any]:
        return {
            "named_sessions": {k: v.to_dict() for k, v in sessions.named.items()},
            "prefix_cache_size": len(sessions.prefixes),
        }

    @app.delete("/v1/sessions/{session_id}", dependencies=[Depends(_require_api_key)])
    async def delete_session(session_id: str) -> dict[str, Any]:
        if not sessions.delete_named(session_id):
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found.")
        _emit_log(f"session: deleted {session_id}")
        return {"deleted": session_id}

    @app.delete("/v1/sessions", dependencies=[Depends(_require_api_key)])
    async def clear_sessions() -> dict[str, Any]:
        sessions.clear_all()
        _emit_log("session: cleared all sessions")
        return {"cleared": True}

    @app.get("/v1/requests", dependencies=[Depends(_require_api_key)])
    async def list_requests() -> dict[str, Any]:
        return {
            "summary": active_tracker.summary(),
            "requests": [
                r.to_dict(stall_seconds=active_tracker.stall_seconds)
                for r in active_tracker.list_requests()
            ],
        }

    @app.post("/v1/requests/{req_id}/cancel", dependencies=[Depends(_require_api_key)])
    async def cancel_request(req_id: str) -> dict[str, Any]:
        if not active_tracker.cancel(req_id):
            raise HTTPException(status_code=404, detail=f"Active request '{req_id}' not found.")
        _emit_log(f"tracker: cancelled {req_id}")
        return {"cancelled": True, "id": req_id}

    @app.delete("/v1/requests/history", dependencies=[Depends(_require_api_key)])
    async def clear_request_history() -> dict[str, int]:
        cleared = active_tracker.clear_history()
        _emit_log(f"tracker: cleared {cleared} finished request(s)")
        return {"cleared": cleared}

    @app.post("/v1/chat/completions", dependencies=[Depends(_require_api_key)])
    async def chat_completions(req: ChatCompletionRequest):
        sentinel = -1
        try:
            parsed_acct, model_name, parsed_mode = parse_model_spec(
                req.model, default_account=sentinel
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        override_acct = req.account if req.account is not None else (
            parsed_acct if parsed_acct != sentinel else None
        )
        mode = req.mode if req.mode is not None else parsed_mode
        has_tools = bool(req.tools) and req.tool_choice != "none"
        tool_bridge_active = has_tools and mode == "chat"
        tool_prompt = build_tool_prompt(req.tools or [], req.tool_choice) if tool_bridge_active else ""
        unavailable_notice = (
            TOOL_UNAVAILABLE_SYSTEM_MESSAGE if (has_tools and mode == "tasks") else ""
        )
        allowed_names = allowed_tool_names(req.tools) if tool_bridge_active else set()
        param_schemas = extract_tool_param_types(req.tools) if tool_bridge_active else {}
        norm_msgs = [canonicalize_message(m) for m in req.messages]

        cid = ""
        rid = ""
        rcid = ""
        context = ""
        use_temporary = active_pool.temporary_for_mode(mode) if req.temporary is None else req.temporary
        session_tag = f"new({req.session_id or 'auto'})"

        named_state = sessions.get_named(req.session_id) if req.session_id else None
        if named_state is not None and (override_acct is None or override_acct == named_state.account):
            entry = PoolEntry(
                id=named_state.entry_id,
                account=named_state.account,
                cookies_file=named_state.cookies_file,
                cookies_db=named_state.cookies_db,
            )
            cid = named_state.cid
            rid = named_state.rid
            rcid = named_state.rcid
            context = named_state.context
            if req.temporary is None:
                use_temporary = named_state.temporary
            prompt = format_incremental_messages(req.messages[-1:]) if req.messages else ""
            session_tag = f"named-hit({req.session_id})"
        else:
            prefix_hit = (
                sessions.match_prefix_index(norm_msgs)
                if (not req.session_id and override_acct is None)
                else None
            )
            if prefix_hit is not None:
                matched_state, split_idx = prefix_hit
                entry = PoolEntry(
                    id=matched_state.entry_id,
                    account=matched_state.account,
                    cookies_file=matched_state.cookies_file,
                    cookies_db=matched_state.cookies_db,
                )
                cid = matched_state.cid
                rid = matched_state.rid
                rcid = matched_state.rcid
                context = matched_state.context
                if req.temporary is None:
                    use_temporary = matched_state.temporary
                prompt = format_incremental_messages(req.messages[split_idx:])
                session_tag = f"prefix-hit({matched_state.cid})"
            else:
                entry = active_pool.select(override_account=override_acct)
                prompt = format_messages(
                    req.messages,
                    tool_prompt=tool_prompt,
                    unavailable_notice=unavailable_notice,
                )

        account = entry.account

        try:
            acct_info = await web_client.ensure_account(
                account,
                cookies_file=entry.cookies_file,
                cookies_db=entry.cookies_db,
            )
            model_info = resolve_model(acct_info.models, model_name)
        except ValueError as exc:
            _emit_log(f"400 {entry.id} model={req.model!r}: {exc}")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            _emit_log(f"502 {entry.id} (/u/{account}): {exc}")
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        if mode == "tasks":
            extended_thinking = False
        elif req.extended_thinking is not None:
            extended_thinking = req.extended_thinking
        elif req.reasoning_effort is not None:
            extended_thinking = req.reasoning_effort in ("medium", "high")
        else:
            extended_thinking = False

        chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time.time())
        response_model = f"u{account}/{model_info.slug}" + (":tasks" if mode == "tasks" else "")
        t_start = time.monotonic()
        _emit_log(
            f"-> {entry.id} (/u/{account}) model={model_info.slug} mode={mode} "
            f"tools={len(allowed_names) if tool_bridge_active else 0} "
            f"temp={use_temporary} session={session_tag} stream={req.stream}"
        )
        tracked = active_tracker.start(
            account_id=entry.id,
            account=account,
            model=f"{model_info.slug}:{mode}",
            mode=mode,
            session_id=req.session_id or "",
            stream=req.stream,
            prompt=prompt,
        )

        def _persist_turn(
            reply_text: str,
            new_cid: str | None,
            new_rid: str | None,
            new_rcid: str | None,
            new_ctx: str | None,
        ) -> None:
            final_cid = new_cid or cid
            if not final_cid:
                return
            state = SessionState(
                entry_id=entry.id,
                account=account,
                cookies_file=entry.cookies_file,
                cookies_db=entry.cookies_db,
                cid=final_cid,
                rid=new_rid or rid,
                rcid=new_rcid or rcid,
                context=new_ctx or context,
                temporary=use_temporary,
                updated_at=time.time(),
            )
            if req.session_id:
                sessions.put_named(req.session_id, state)
            sessions.record_prefix(norm_msgs, reply_text, state)

        if req.stream:

            async def sse_events():
                def sse_line(payload: dict[str, Any]) -> str:
                    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

                active_tracker.attach_task(tracked.id, asyncio.current_task())
                yield sse_line(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": response_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant"},
                                "finish_reason": None,
                            }
                        ],
                    }
                )

                text_acc: list[str] = []
                stream_filter = (
                    ToolCallStreamFilter(
                        allowed_names=allowed_names,
                        param_schemas=param_schemas,
                    )
                    if tool_bridge_active
                    else None
                )
                last_cid: str | None = cid or None
                last_rid: str | None = rid or None
                last_rcid: str | None = rcid or None
                last_context: str | None = context or None

                try:
                    async for chunk in web_client.stream(
                        prompt=prompt,
                        model=model_info.model_id,
                        mode=mode,
                        account=account,
                        extended_thinking=extended_thinking,
                        cid=cid,
                        rid=rid,
                        rcid=rcid,
                        context=context,
                        temporary=use_temporary,
                        cookies_file=entry.cookies_file,
                        cookies_db=entry.cookies_db,
                    ):
                        if chunk.cid:
                            last_cid = chunk.cid
                        if chunk.rid:
                            last_rid = chunk.rid
                        if chunk.rcid:
                            last_rcid = chunk.rcid
                        if chunk.context:
                            last_context = chunk.context
                        if tracked._cancelled:
                            raise asyncio.CancelledError()
                        if chunk.thoughts_delta or chunk.text_delta:
                            active_tracker.record_activity(
                                tracked.id,
                                chars=len(chunk.thoughts_delta) + len(chunk.text_delta),
                            )
                        delta: dict[str, Any] = {}
                        if chunk.thoughts_delta:
                            delta["reasoning_content"] = chunk.thoughts_delta
                        if chunk.text_delta:
                            visible_part = (
                                stream_filter.feed(chunk.text_delta)
                                if stream_filter is not None
                                else chunk.text_delta
                            )
                            if visible_part:
                                text_acc.append(visible_part)
                                delta["content"] = visible_part
                        if delta:
                            yield sse_line(
                                {
                                    "id": chat_id,
                                    "object": "chat.completion.chunk",
                                    "created": created,
                                    "model": response_model,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": delta,
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                            )

                    emitted_tool_calls: list[dict[str, Any]] = []
                    if stream_filter is not None:
                        rem_text, emitted_tool_calls = stream_filter.finish()
                        if rem_text:
                            text_acc.append(rem_text)
                            yield sse_line(
                                {
                                    "id": chat_id,
                                    "object": "chat.completion.chunk",
                                    "created": created,
                                    "model": response_model,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {"content": rem_text},
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                            )

                    visible_full = "".join(text_acc)
                    if emitted_tool_calls:
                        yield sse_line(
                            {
                                "id": chat_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": response_model,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": idx,
                                                    "id": tc["id"],
                                                    "type": "function",
                                                    "function": tc["function"],
                                                }
                                                for idx, tc in enumerate(emitted_tool_calls)
                                            ]
                                        },
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                        _persist_turn(
                            canonicalize_assistant_reply(visible_full, emitted_tool_calls),
                            last_cid,
                            last_rid,
                            last_rcid,
                            last_context,
                        )
                        finish_reason = "tool_calls"
                    else:
                        _persist_turn(
                            visible_full,
                            last_cid,
                            last_rid,
                            last_rcid,
                            last_context,
                        )
                        finish_reason = "stop"

                    yield sse_line(
                        {
                            "id": chat_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": response_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {},
                                    "finish_reason": finish_reason,
                                }
                            ],
                        }
                    )
                    active_tracker.finish(tracked.id, state="done")
                    _emit_log(
                        f"<- 200 {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s)"
                    )
                except asyncio.CancelledError:
                    active_tracker.finish(
                        tracked.id,
                        state="cancelled",
                        error=tracked.error or "Client disconnected or cancelled",
                    )
                    _emit_log(
                        f"<- CANCEL {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s)"
                    )
                    raise
                except Exception as exc:
                    active_tracker.finish(tracked.id, state="error", error=str(exc))
                    _emit_log(
                        f"<- ERR {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s): {exc}"
                    )
                    yield sse_line(
                        {
                            "id": chat_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": response_model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": f"\n[Gemini Web error: {exc}]"},
                                    "finish_reason": "stop",
                                }
                            ],
                        }
                    )
                finally:
                    if active_tracker.is_active(tracked.id):
                        active_tracker.finish(
                            tracked.id,
                            state="cancelled",
                            error=tracked.error or "Stream closed early",
                        )

                yield "data: [DONE]\n\n"

            return StreamingResponse(
                sse_events(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )

        gen_task = asyncio.create_task(
            web_client.generate(
                prompt=prompt,
                model=model_info.model_id,
                mode=mode,
                account=account,
                extended_thinking=extended_thinking,
                cid=cid,
                rid=rid,
                rcid=rcid,
                context=context,
                temporary=use_temporary,
                cookies_file=entry.cookies_file,
                cookies_db=entry.cookies_db,
            )
        )
        active_tracker.attach_task(tracked.id, gen_task)
        try:
            res = await gen_task
        except asyncio.CancelledError as exc:
            reason = tracked.error or "Request cancelled"
            active_tracker.finish(tracked.id, state="cancelled", error=reason)
            _emit_log(
                f"<- CANCEL {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s)"
            )
            raise HTTPException(status_code=499, detail=reason) from exc
        except Exception as exc:
            active_tracker.finish(tracked.id, state="error", error=str(exc))
            _emit_log(
                f"<- 502 {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s): {exc}"
            )
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        active_tracker.record_activity(
            tracked.id, chars=len(res["text"]) + len(res["thoughts"])
        )
        active_tracker.finish(tracked.id, state="done")

        tool_calls = (
            parse_tool_calls(
                res["text"],
                allowed_names=allowed_names,
                param_schemas=param_schemas,
            )
            if tool_bridge_active
            else []
        )
        if tool_calls:
            visible = strip_tool_markup(res["text"])
            _persist_turn(
                canonicalize_assistant_reply(visible, tool_calls),
                res.get("cid"),
                res.get("rid"),
                res.get("rcid"),
                res.get("context"),
            )
            message: dict[str, Any] = {
                "role": "assistant",
                "content": visible or None,
                "tool_calls": tool_calls,
            }
            finish_reason = "tool_calls"
        else:
            _persist_turn(
                res["text"],
                res.get("cid"),
                res.get("rid"),
                res.get("rcid"),
                res.get("context"),
            )
            message = {
                "role": "assistant",
                "content": res["text"],
            }
            finish_reason = "stop"

        _emit_log(
            f"<- 200 {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s)"
        )
        if res["thoughts"]:
            message["reasoning_content"] = res["thoughts"]

        return {
            "id": chat_id,
            "object": "chat.completion",
            "created": created,
            "model": response_model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish_reason,
                }
            ],
        }

    return app


app = create_app()

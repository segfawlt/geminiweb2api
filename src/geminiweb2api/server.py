"""Standalone OpenAI-compatible FastAPI server for Gemini Web."""

from __future__ import annotations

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

from geminiweb2api.client import GeminiWebClient, default_temporary
from geminiweb2api.pool import AccountPool, PoolEntry
from geminiweb2api.protocol import parse_model_spec, resolve_model
from geminiweb2api.sessions import SessionState, SessionStore


class ChatMessage(BaseModel):
    role: str
    content: str | list[Any]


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


def _extract_text_content(content: str | list[Any]) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text", "")))
        elif isinstance(item, str):
            parts.append(item)
    return "\n".join(p for p in parts if p)


def format_messages(messages: list[ChatMessage]) -> str:
    """Format OpenAI chat messages into a clean prompt string for Gemini Web."""
    if not messages:
        return ""
    if len(messages) == 1 and messages[0].role.lower() == "user":
        return _extract_text_content(messages[0].content)

    system_blocks: list[str] = []
    turns: list[str] = []
    for msg in messages:
        role = msg.role.lower()
        text = _extract_text_content(msg.content)
        if role == "system":
            if text:
                system_blocks.append(text)
        elif role == "assistant":
            turns.append(f"Assistant: {text}")
        else:
            turns.append(f"User: {text}")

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
) -> FastAPI:
    env_acct = int(os.getenv("GEMINI_ACCOUNT_INDEX", "4").strip())
    resolved_default = default_account if default_account is not None else env_acct
    active_pool = pool or AccountPool.load(default_account=resolved_default)
    web_client = client or GeminiWebClient(default_account=active_pool.active_entry().account)
    sessions = session_store or SessionStore.load()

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
        norm_msgs = [
            (m.role.strip().lower(), _extract_text_content(m.content).strip())
            for m in req.messages
        ]

        cid = ""
        rid = ""
        rcid = ""
        context = ""
        use_temporary = default_temporary() if req.temporary is None else req.temporary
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
            prompt = norm_msgs[-1][1] if norm_msgs else ""
            session_tag = f"named-hit({req.session_id})"
        else:
            prefix_hit = (
                sessions.match_prefix(norm_msgs)
                if (not req.session_id and override_acct is None)
                else None
            )
            if prefix_hit is not None:
                matched_state, latest_user = prefix_hit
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
                prompt = latest_user
                session_tag = f"prefix-hit({matched_state.cid})"
            else:
                entry = active_pool.select(override_account=override_acct)
                prompt = format_messages(req.messages)

        account = entry.account
        mode = req.mode if req.mode is not None else parsed_mode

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
            f"temp={use_temporary} session={session_tag} stream={req.stream}"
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
                        delta: dict[str, str] = {}
                        if chunk.thoughts_delta:
                            delta["reasoning_content"] = chunk.thoughts_delta
                        if chunk.text_delta:
                            text_acc.append(chunk.text_delta)
                            delta["content"] = chunk.text_delta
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

                    _persist_turn(
                        "".join(text_acc),
                        last_cid,
                        last_rid,
                        last_rcid,
                        last_context,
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
                                    "delta": {},
                                    "finish_reason": "stop",
                                }
                            ],
                        }
                    )
                    _emit_log(
                        f"<- 200 {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s)"
                    )
                except Exception as exc:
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

                yield "data: [DONE]\n\n"

            return StreamingResponse(
                sse_events(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )

        try:
            res = await web_client.generate(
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
            _persist_turn(
                res["text"],
                res.get("cid"),
                res.get("rid"),
                res.get("rcid"),
                res.get("context"),
            )
            _emit_log(
                f"<- 200 {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s)"
            )
        except Exception as exc:
            _emit_log(
                f"<- 502 {entry.id} model={model_info.slug}:{mode} ({time.monotonic() - t_start:.2f}s): {exc}"
            )
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        message: dict[str, Any] = {
            "role": "assistant",
            "content": res["text"],
        }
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
                    "finish_reason": "stop",
                }
            ],
        }

    return app


app = create_app()

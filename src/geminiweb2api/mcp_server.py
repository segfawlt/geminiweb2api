"""Warm-server router + stdio MCP server for geminiweb2api."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from typing import Any, Literal

from curl_cffi import requests as creq

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):
    from mcp.server.mcpserver import MCPServer as FastMCP

from geminiweb2api.client import GeminiWebClient
from geminiweb2api.pool import AccountPool, PoolEntry
from geminiweb2api.protocol import StreamChunk
from geminiweb2api.sessions import SessionState, SessionStore


def get_server_url() -> str:
    return os.getenv("GEMINI_SERVER_URL", "http://127.0.0.1:8787").rstrip("/")


def _server_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def server_is_reachable(server_url: str | None = None, timeout: float = 0.4) -> bool:
    """Quickly probe if a local geminiweb2api server is listening."""
    base = (server_url or get_server_url()).rstrip("/")
    req = urllib.request.Request(f"{base}/v1/pool", headers=_server_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


async def stream_via_server_or_direct(
    prompt: str,
    model: str = "carbon",
    mode: str = "tasks",
    account: int | None = None,
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None,
    extended_thinking: bool | None = None,
    session_id: str | None = None,
    temporary: bool | None = None,
    direct: bool = False,
) -> AsyncIterator[StreamChunk]:
    """Stream via the warm local HTTP server when reachable, else fall back to direct mode."""
    server_url = get_server_url()

    if not direct and server_is_reachable(server_url):
        payload: dict[str, Any] = {
            "model": model,
            "mode": mode,
            "stream": True,
            "messages": [{"role": "user", "content": prompt}],
        }
        if temporary is not None:
            payload["temporary"] = temporary
        if account is not None:
            payload["account"] = account
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        if extended_thinking is not None:
            payload["extended_thinking"] = extended_thinking
        if session_id:
            payload["session_id"] = session_id

        async with creq.AsyncSession() as http:
            resp = await http.post(
                f"{server_url}/v1/chat/completions",
                headers=_server_headers(),
                data=json.dumps(payload),
                timeout=180.0,
                stream=True,
            )
            try:
                if resp.status_code != 200:
                    err_text = (await resp.atext())[:400]
                    raise RuntimeError(f"Server HTTP {resp.status_code}: {err_text}")

                buf = ""
                async for raw in resp.aiter_content():
                    if not raw:
                        continue
                    buf += raw.decode("utf-8", errors="replace")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        line = line.strip()
                        if not line.startswith("data: "):
                            continue
                        data_str = line[6:]
                        if data_str == "[DONE]":
                            return
                        obj = json.loads(data_str)
                        delta = obj["choices"][0]["delta"]
                        t_delta = delta.get("reasoning_content", "")
                        c_delta = delta.get("content", "")
                        if t_delta or c_delta:
                            yield StreamChunk(thoughts_delta=t_delta, text_delta=c_delta)
                return
            finally:
                await resp.aclose()

    # Direct fallback (also supports persistent named sessions via SessionStore)
    pool = AccountPool.load()
    use_temp = pool.temporary_for_mode(mode) if temporary is None else temporary
    sessions = SessionStore.load()
    named_state = sessions.get_named(session_id) if session_id else None

    cid = rid = rcid = context = ""
    if named_state is not None and (account is None or account == named_state.account):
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
        if temporary is None:
            use_temp = named_state.temporary
    else:
        entry = pool.select(override_account=account)

    if mode == "tasks":
        use_thinking = False
    elif extended_thinking is not None:
        use_thinking = extended_thinking
    elif reasoning_effort is not None:
        use_thinking = reasoning_effort in ("medium", "high")
    else:
        use_thinking = False

    client = GeminiWebClient(default_account=entry.account)
    last_cid = cid
    last_rid = rid
    last_rcid = rcid
    last_context = context
    try:
        async for chunk in client.stream(
            prompt=prompt,
            model=model,
            mode=mode,
            account=entry.account,
            extended_thinking=use_thinking,
            cid=cid,
            rid=rid,
            rcid=rcid,
            context=context,
            temporary=use_temp,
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
            if chunk.thoughts_delta or chunk.text_delta:
                yield chunk

        if session_id and last_cid:
            sessions.put_named(
                session_id,
                SessionState(
                    entry_id=entry.id,
                    account=entry.account,
                    cookies_file=entry.cookies_file,
                    cookies_db=entry.cookies_db,
                    cid=last_cid,
                    rid=last_rid,
                    rcid=last_rcid,
                    context=last_context,
                    temporary=use_temp,
                    updated_at=time.time(),
                ),
            )
    finally:
        await client.close()


async def collect_via_server_or_direct(**kwargs: Any) -> tuple[str, str]:
    thoughts: list[str] = []
    texts: list[str] = []
    async for chunk in stream_via_server_or_direct(**kwargs):
        if chunk.thoughts_delta:
            thoughts.append(chunk.thoughts_delta)
        if chunk.text_delta:
            texts.append(chunk.text_delta)
    return "".join(thoughts), "".join(texts)


mcp = FastMCP(
    "geminiweb2api",
    instructions=(
        "Call Gemini Web via the local geminiweb2api server (or direct fallback). "
        "Models: 'carbon' (flagship, deepest reasoning, default), 'neon' (balanced coding/analysis), "
        "'4-hydrogen' (fast lightweight), 'auto' (super simple stuff requiring fastest speed). "
        "No local filesystem, repo, or shell access — paste needed code/context into prompt. "
        "Use gemini_chat for deep reasoning / static code review (controllable reasoning_effort, "
        "Python-only sandbox, unreliable web search) or gemini_task for reliable web search and "
        "multi-step Tasks (no reasoning_effort control). Reuse session_id for follow-ups, batch "
        "questions cleanly (deep/task runs take 15-120s), and use neutral defensive/architecture "
        "framing (consumer safety filters refuse red-team or exploit vocabulary)."
    ),
)


@mcp.tool()
async def gemini_task(
    prompt: str,
    model: str = "carbon",
    session_id: str | None = None,
    account: int | None = None,
    show_thoughts: bool = False,
    temporary: bool | None = None,
) -> str:
    """Run Gemini Web Tasks mode (reliable web search and multi-step execution; cannot force reasoning effort).

    Models: 'carbon' (flagship, default), 'neon' (balanced), '4-hydrogen' (fast),
    'auto' (super simple stuff requiring fastest speed). Gemini Web has no local file or
    shell access — include needed context in prompt, reuse session_id for follow-ups, and
    use configured history/temporary mode by default (pass temporary=True/False to override).
    """
    thoughts, text = await collect_via_server_or_direct(
        prompt=prompt,
        model=model,
        mode="tasks",
        account=account,
        session_id=session_id,
        temporary=temporary,
    )
    if show_thoughts and thoughts:
        return f"[thinking]\n{thoughts.strip()}\n\n[answer]\n{text}"
    return text


@mcp.tool()
async def gemini_chat(
    prompt: str,
    model: str = "carbon",
    session_id: str | None = None,
    reasoning_effort: Literal["low", "medium", "high"] = "high",
    account: int | None = None,
    show_thoughts: bool = False,
    temporary: bool | None = None,
) -> str:
    """Run Gemini Web Chat mode with controllable reasoning_effort (low/medium/high).

    Models: 'carbon' (flagship, default), 'neon' (balanced), '4-hydrogen' (fast),
    'auto' (super simple stuff requiring fastest speed). No local file or shell access
    (include code/context in prompt); Python-only sandbox and unreliable web search. Best for
    static code inspection, architecture review, and reasoning-heavy Q&A. Reuse session_id
    for multi-turn context; uses configured history/temporary mode by default.
    """
    thoughts, text = await collect_via_server_or_direct(
        prompt=prompt,
        model=model,
        mode="chat",
        account=account,
        reasoning_effort=reasoning_effort,
        session_id=session_id,
        temporary=temporary,
    )
    if show_thoughts and thoughts:
        return f"[thinking]\n{thoughts.strip()}\n\n[answer]\n{text}"
    return text


@mcp.tool()
async def gemini_models(account: int | None = None) -> str:
    """List available Gemini Web models (and :tasks variants) from the warm server or account."""
    server_url = get_server_url()
    if server_is_reachable(server_url):
        suffix = f"?account={account}" if account is not None else ""
        req = urllib.request.Request(
            f"{server_url}/v1/models{suffix}", headers=_server_headers(), method="GET"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("utf-8")

    pool = AccountPool.load()
    entry = pool.select(override_account=account)
    client = GeminiWebClient(default_account=entry.account)
    try:
        models = await client.list_models(
            account=entry.account,
            cookies_file=entry.cookies_file,
            cookies_db=entry.cookies_db,
        )
        return json.dumps(
            [{"slug": m.slug, "tasks": f"{m.slug}:tasks", "display_name": m.display_name} for m in models],
            ensure_ascii=False,
            indent=2,
        )
    finally:
        await client.close()


@mcp.tool()
async def gemini_reset_session(session_id: str) -> str:
    """Reset a named multi-turn session on the local server and session store."""
    server_url = get_server_url()
    if server_is_reachable(server_url):
        req = urllib.request.Request(
            f"{server_url}/v1/sessions/{session_id}",
            headers=_server_headers(),
            method="DELETE",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return f"Session '{session_id}' not found."
            raise

    store = SessionStore.load()
    if store.delete_named(session_id):
        return f"Deleted session '{session_id}'."
    return f"Session '{session_id}' not found."


def run_mcp() -> None:
    """Run the stdio MCP server."""
    mcp.run()

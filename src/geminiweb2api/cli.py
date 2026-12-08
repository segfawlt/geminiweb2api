"""CLI entrypoint for geminiweb2api (`ui`, `serve`, `task`, `chat`, `mcp`, `sessions`, `doctor`, `verify`, `accounts`, `models`, `ask`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn

from geminiweb2api.client import GeminiWebClient
from geminiweb2api.cookies import (
    BrowserLockStatus,
    detect_running_browser_profile,
    format_browser_running_warning,
    inspect_cookie_source,
)
from geminiweb2api.mcp_server import (
    _server_headers,
    collect_via_server_or_direct,
    get_server_url,
    run_mcp,
    server_is_reachable,
    stream_via_server_or_direct,
)
from geminiweb2api.pool import AccountPool
from geminiweb2api.protocol import parse_model_spec, resolve_model
from geminiweb2api.server import create_app
from geminiweb2api.sessions import SessionStore


def _check_active_browser_lock(
    cookies_db: str | Path | None = None,
) -> BrowserLockStatus | None:
    if cookies_db is not None:
        hit = detect_running_browser_profile(cookies_db=cookies_db)
        if hit is not None:
            return hit
    try:
        active = AccountPool.load().active_entry()
    except Exception:
        return None
    return detect_running_browser_profile(
        cookies_db=active.cookies_db,
        browser_profile=active.browser_profile,
    )


async def _cmd_doctor(max_index: int) -> int:
    print("1. Checking cookie source...")
    try:
        meta = inspect_cookie_source()
    except Exception as exc:
        print(f"   FAIL: {exc}", file=sys.stderr)
        return 1

    print(
        f"   OK: source={meta['source_type']} path={meta['path']} "
        f"cookies={meta['cookie_count']} __Secure-1PSID={'present' if meta['has_1psid'] else 'MISSING'}"
    )
    if not meta["has_1psid"]:
        print(
            "   WARN: __Secure-1PSID not found; Gemini Web auth will likely fail.",
            file=sys.stderr,
        )
    lock = _check_active_browser_lock(meta["path"] if meta["source_type"] == "sqlite" else None)
    if lock is not None:
        print(f"   WARN: {format_browser_running_warning(lock)}", file=sys.stderr)

    print(f"2. Probing /u/0..{max_index - 1} accounts...")
    client = GeminiWebClient()
    ok_count = 0
    try:
        accounts = await client.list_accounts(max_index=max_index)
        for acct in accounts:
            idx = acct["account"]
            if "error" in acct:
                print(f"   /u/{idx}: unavailable ({acct['error']})")
                continue
            if "duplicate_of" in acct:
                print(f"   /u/{idx}: same as /u/{acct['duplicate_of']} ({acct['email']})")
                continue
            ok_count += 1
            models = ", ".join(f"{m['slug']} ({m['display_name']})" for m in acct["models"])
            print(f"   /u/{idx}: {acct['email']} -> [{models}]")
    finally:
        await client.close()

    if ok_count == 0:
        print("   FAIL: No signed-in Gemini Web accounts responded.", file=sys.stderr)
        return 1
    print(f"OK: {ok_count} unique signed-in account(s) ready.")
    return 0


async def _cmd_verify(account: int, model: str, mode: str) -> int:
    client = GeminiWebClient(default_account=account)
    try:
        print(f"1. Discovering models on /u/{account}...")
        acct_info = await client.ensure_account(account)
        slugs = ", ".join(f"{m.slug} ({m.display_name})" for m in acct_info.models)
        print(f"   OK: {acct_info.email_hint or 'signed-in'} -> [{slugs}]")

        print(f"2. Checking strict model resolution for '{model}'...")
        resolved = resolve_model(acct_info.models, model)
        try:
            resolve_model(acct_info.models, "__nonexistent_model__")
            print("   FAIL: bogus model did not raise ValueError", file=sys.stderr)
            return 1
        except ValueError:
            pass
        print(f"   OK: '{model}' -> {resolved.display_name} ({resolved.model_id})")

        print(f"3. Live streaming test ({resolved.slug}, mode={mode})...")
        t0 = time.monotonic()
        thought_chunks = 0
        text_chunks = 0
        text_parts: list[str] = []
        async for chunk in client.stream(
            prompt="What is 17 * 23? Reply with only the number.",
            model=resolved.model_id,
            mode=mode,
            account=account,
            extended_thinking=(mode == "chat"),
            temporary=True,
        ):
            if chunk.thoughts_delta:
                thought_chunks += 1
            if chunk.text_delta:
                text_chunks += 1
                text_parts.append(chunk.text_delta)

        elapsed = time.monotonic() - t0
        full_text = "".join(text_parts).strip()
        if "391" not in full_text:
            print(
                f"   FAIL: unexpected answer {full_text!r} (expected '391')",
                file=sys.stderr,
            )
            return 1
        print(
            f"   OK: answer={full_text!r} text_chunks={text_chunks} "
            f"thought_chunks={thought_chunks} elapsed={elapsed:.2f}s"
        )
        print("PASS: All verification checks passed.")
        return 0
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.close()


async def _cmd_accounts(max_index: int) -> int:
    client = GeminiWebClient()
    try:
        accounts = await client.list_accounts(max_index=max_index)
        for acct in accounts:
            idx = acct["account"]
            if "error" in acct:
                print(f"/u/{idx}: error ({acct['error']})")
                continue
            if "duplicate_of" in acct:
                print(f"/u/{idx}: same as /u/{acct['duplicate_of']} ({acct['email']})")
                continue
            models = ", ".join(f"{m['slug']} ({m['display_name']})" for m in acct["models"])
            print(f"/u/{idx}: {acct['email']} -> [{models}]")
        return 0
    finally:
        await client.close()


async def _cmd_models(account: int) -> int:
    client = GeminiWebClient(default_account=account)
    try:
        models = await client.list_models(account=account)
        for m in models:
            print(f"{m.slug:14s}  {m.slug + ':tasks':20s}  display={m.display_name!r}  id={m.model_id}")
        return 0
    finally:
        await client.close()


def _cmd_sessions(args: argparse.Namespace) -> int:
    server_url = get_server_url()
    use_server = server_is_reachable(server_url)

    if args.clear:
        if use_server:
            req = urllib.request.Request(
                f"{server_url}/v1/sessions", headers=_server_headers(), method="DELETE"
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                print(r.read().decode("utf-8"))
        else:
            SessionStore.load().clear_all()
            print("Cleared all sessions.")
        return 0

    if args.reset:
        if use_server:
            req = urllib.request.Request(
                f"{server_url}/v1/sessions/{args.reset}", headers=_server_headers(), method="DELETE"
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    print(r.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    print(f"Session '{args.reset}' not found.")
                    return 1
                raise
        else:
            if SessionStore.load().delete_named(args.reset):
                print(f"Deleted session '{args.reset}'.")
            else:
                print(f"Session '{args.reset}' not found.")
                return 1
        return 0

    if use_server:
        req = urllib.request.Request(f"{server_url}/v1/sessions", headers=_server_headers(), method="GET")
        with urllib.request.urlopen(req, timeout=10) as r:
            print(r.read().decode("utf-8"))
        return 0

    store = SessionStore.load()
    print(json.dumps({"named_sessions": {k: v.to_dict() for k, v in store.named.items()}}, indent=2))
    return 0


async def _cmd_query(args: argparse.Namespace, fixed_mode: str | None = None, default_stream: bool = False) -> int:
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        prompt = sys.stdin.read().strip()
    if not prompt:
        print("Error: prompt is required (pass positional text or pipe via stdin).", file=sys.stderr)
        return 2

    sentinel = -1
    parsed_acct, model_name, parsed_mode = parse_model_spec(
        args.model,
        default_account=sentinel,
        default_mode=fixed_mode or (getattr(args, "mode", None) or "chat"),
    )
    account = args.account if args.account is not None else (
        parsed_acct if parsed_acct != sentinel else None
    )
    mode = fixed_mode or getattr(args, "mode", None) or parsed_mode
    extended_thinking = False if mode == "tasks" else bool(getattr(args, "thinking", False))
    temporary: bool | None = False if getattr(args, "save_chat", False) else None
    session_id = getattr(args, "session", None)
    direct = bool(getattr(args, "direct", False))

    if getattr(args, "json", False):
        resolved_temp = (
            AccountPool.load().temporary_for_mode(mode) if temporary is None else temporary
        )
        client = GeminiWebClient(default_account=account if account is not None else 4)
        try:
            res = await client.generate(
                prompt=prompt,
                model=model_name,
                mode=mode,
                account=account,
                extended_thinking=extended_thinking,
                temporary=resolved_temp,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        finally:
            await client.close()

    do_stream = not args.no_stream if hasattr(args, "no_stream") else bool(args.stream)
    if do_stream or default_stream and not getattr(args, "no_stream", False):
        printed_thought_header = False
        printed_answer_header = False
        async for chunk in stream_via_server_or_direct(
            prompt=prompt,
            model=model_name,
            mode=mode,
            account=account,
            extended_thinking=extended_thinking,
            session_id=session_id,
            temporary=temporary,
            direct=direct,
        ):
            if args.show_thoughts and chunk.thoughts_delta:
                if not printed_thought_header:
                    print("[thinking]", file=sys.stderr, flush=True)
                    printed_thought_header = True
                print(chunk.thoughts_delta, end="", file=sys.stderr, flush=True)
            if chunk.text_delta:
                if args.show_thoughts and printed_thought_header and not printed_answer_header:
                    print("\n[answer]", flush=True)
                    printed_answer_header = True
                print(chunk.text_delta, end="", flush=True)
        print()
        return 0

    thoughts, text = await collect_via_server_or_direct(
        prompt=prompt,
        model=model_name,
        mode=mode,
        account=account,
        extended_thinking=extended_thinking,
        session_id=session_id,
        temporary=temporary,
        direct=direct,
    )
    if args.show_thoughts and thoughts:
        print("[thinking]\n" + thoughts.strip() + "\n\n[answer]")
    print(text)
    return 0


def _add_common_query_flags(p: argparse.ArgumentParser, default_stream_flag: bool = False) -> None:
    p.add_argument("prompt", nargs="*", help="Prompt text (or read from stdin)")
    p.add_argument("--account", type=int, default=None, help="Override /u/<index>/ account")
    p.add_argument("--model", default="carbon", help="Model slug/name, e.g. carbon, u4/neon")
    p.add_argument("--session", default=None, help="Named session ID for multi-turn continuity")
    p.add_argument("--show-thoughts", action="store_true", help="Print thinking/task steps")
    p.add_argument("--save-chat", action="store_true", help="Save conversation to Gemini sidebar (disables Temporary Chat)")
    p.add_argument("--direct", action="store_true", help="Bypass running local HTTP server and connect directly")
    if default_stream_flag:
        p.add_argument("--no-stream", action="store_true", help="Wait for complete reply instead of streaming")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="geminiweb2api",
        description="Standalone OpenAI-compatible server, MCP server & CLI for Gemini Web (Chat & Tasks).",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    serve_p = sub.add_parser("serve", help="Run the OpenAI-compatible HTTP server")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8787)
    serve_p.add_argument("--account", type=int, default=4, help="Default /u/<index>/ account")

    ui_p = sub.add_parser(
        "ui",
        aliases=["menu"],
        help="Launch interactive arrow-key menu with live server logs and account pool",
    )
    ui_p.add_argument("--host", default="127.0.0.1")
    ui_p.add_argument("--port", type=int, default=8787)
    ui_p.add_argument("--account", type=int, default=4, help="Default /u/<index>/ account")

    task_p = sub.add_parser("task", help="Run a Gemini Web Tasks prompt (uses warm server if running)")
    _add_common_query_flags(task_p, default_stream_flag=True)

    chat_p = sub.add_parser("chat", help="Run a Gemini Web Chat prompt (uses warm server if running)")
    _add_common_query_flags(chat_p, default_stream_flag=True)
    chat_p.add_argument("--thinking", action="store_true", help="Enable extended thinking")

    sub.add_parser("mcp", help="Run the stdio MCP server (gemini_task, gemini_chat, gemini_models, gemini_reset_session)")

    sess_p = sub.add_parser("sessions", help="Inspect or reset multi-turn sessions")
    sess_p.add_argument("--reset", default=None, help="Delete a named session ID")
    sess_p.add_argument("--clear", action="store_true", help="Clear all named and cached sessions")

    doc_p = sub.add_parser("doctor", help="Check cookie source and probe signed-in accounts")
    doc_p.add_argument("--max-index", type=int, default=5)

    ver_p = sub.add_parser("verify", help="Run live end-to-end verification after cookie setup")
    ver_p.add_argument("--account", type=int, default=4)
    ver_p.add_argument("--model", default="carbon")
    ver_p.add_argument("--mode", choices=["chat", "tasks"], default="tasks")

    acct_p = sub.add_parser("accounts", help="List signed-in Google accounts and models")
    acct_p.add_argument("--max-index", type=int, default=5)

    models_p = sub.add_parser("models", help="List models for an account")
    models_p.add_argument("--account", type=int, default=4)

    ask_p = sub.add_parser("ask", help="Send a prompt via Chat or Tasks mode")
    _add_common_query_flags(ask_p, default_stream_flag=False)
    ask_p.add_argument("--mode", choices=["chat", "tasks"], default=None)
    ask_p.add_argument("--thinking", action="store_true", help="Enable extended thinking (Chat mode)")
    ask_p.add_argument("--stream", action="store_true", help="Stream deltas incrementally")
    ask_p.add_argument("--json", action="store_true", help="Print full JSON result (direct)")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(raw_argv)

    if args.command is None or args.command in ("ui", "menu"):
        from geminiweb2api.interactive import InteractiveSession

        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8787)
        account = getattr(args, "account", 4)
        return asyncio.run(
            InteractiveSession(host=host, port=port, default_account=account).run()
        )
    if args.command == "serve":
        lock = _check_active_browser_lock()
        if lock is not None:
            print(f"WARN: {format_browser_running_warning(lock)}", file=sys.stderr)
        app = create_app(default_account=args.account)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    if args.command == "mcp":
        run_mcp()
        return 0
    if args.command == "sessions":
        return _cmd_sessions(args)
    if args.command == "task":
        return asyncio.run(_cmd_query(args, fixed_mode="tasks", default_stream=True))
    if args.command == "chat":
        return asyncio.run(_cmd_query(args, fixed_mode="chat", default_stream=True))
    if args.command == "doctor":
        return asyncio.run(_cmd_doctor(args.max_index))
    if args.command == "verify":
        return asyncio.run(_cmd_verify(args.account, args.model, args.mode))
    if args.command == "accounts":
        return asyncio.run(_cmd_accounts(args.max_index))
    if args.command == "models":
        return asyncio.run(_cmd_models(args.account))
    if args.command == "ask":
        return asyncio.run(_cmd_query(args, fixed_mode=None, default_stream=False))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

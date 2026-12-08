"""Arrow-key interactive menu with screen clearing, live server logs, and account pool."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import termios
import tty
from collections import deque
from datetime import datetime
from typing import Protocol

import questionary
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from geminiweb2api.client import GeminiWebClient
from geminiweb2api.cookies import detect_running_browser_profile, format_browser_running_warning
from geminiweb2api.pool import AccountPool, PoolEntry
from geminiweb2api.server import create_app
from geminiweb2api.tracker import RequestTracker


class Prompter(Protocol):
    """Prompt interface allowing deterministic test injection."""

    async def select(
        self,
        message: str,
        choices: list[tuple[str, str]],
        *,
        hotkeys: dict[str, str] | None = None,
    ) -> str | None: ...

    async def checkbox(
        self, message: str, choices: list[tuple[str, str, bool]]
    ) -> list[str] | None: ...

    async def text(self, message: str, default: str = "") -> str | None: ...

    async def wait_back(self, message: str = "") -> None: ...


def _bind_navigation_keys(
    question: questionary.Question,
    *,
    allow_back_keys: bool = True,
    hotkeys: dict[str, str] | None = None,
) -> questionary.Question:
    """Bind Esc/Backspace/Left back navigation and single-key hotkeys on questionary prompts."""
    try:
        kb = question.application.key_bindings
        kb.add("escape", eager=True)(lambda event: event.app.exit(result=None))
        if allow_back_keys:
            kb.add("backspace")(lambda event: event.app.exit(result=None))
            kb.add("left")(lambda event: event.app.exit(result=None))
        for key, value in (hotkeys or {}).items():
            kb.add(key, eager=True)(lambda event, val=value: event.app.exit(result=val))
    except Exception:
        pass
    return question


class QuestionaryPrompter:
    """Arrow-key terminal prompter backed by questionary."""

    async def select(
        self,
        message: str,
        choices: list[tuple[str, str]],
        *,
        hotkeys: dict[str, str] | None = None,
    ) -> str | None:
        q_choices = [questionary.Choice(title=label, value=val) for label, val in choices]
        q = _bind_navigation_keys(
            questionary.select(
                message,
                choices=q_choices,
                use_shortcuts=False,
                instruction="",
            ),
            allow_back_keys=True,
            hotkeys=hotkeys,
        )
        return await q.ask_async()

    async def checkbox(
        self, message: str, choices: list[tuple[str, str, bool]]
    ) -> list[str] | None:
        q_choices = [
            questionary.Choice(title=label, value=val, checked=checked)
            for label, val, checked in choices
        ]
        q = _bind_navigation_keys(
            questionary.checkbox(message, choices=q_choices),
            allow_back_keys=True,
        )
        return await q.ask_async()

    async def text(self, message: str, default: str = "") -> str | None:
        q = _bind_navigation_keys(
            questionary.text(message, default=default),
            allow_back_keys=False,
        )
        return await q.ask_async()

    async def wait_back(self, message: str = "") -> None:
        if message:
            print(message, flush=True)

        def _wait_key() -> None:
            if not sys.stdin.isatty():
                try:
                    input()
                except (EOFError, KeyboardInterrupt):
                    pass
                return

            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd)
                while True:
                    ch = sys.stdin.read(1)
                    if ch in ("\x1b", "\x7f", "\x08", "\x03", "q", "Q"):
                        break
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)

        await asyncio.to_thread(_wait_key)


class InteractiveSession:
    """Arrow-key interactive menu keeping an embedded API server running in the background."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8787,
        default_account: int = 4,
        pool: AccountPool | None = None,
        auto_start: bool = True,
        auto_probe: bool | None = None,
        prompter: Prompter | None = None,
        console: Console | None = None,
        tracker: RequestTracker | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.default_account = default_account
        self.pool = pool or AccountPool.load(default_account=default_account)
        self.auto_start = auto_start
        self.auto_probe = auto_start if auto_probe is None else auto_probe
        self.prompter: Prompter = prompter or QuestionaryPrompter()
        self.console = console or Console()
        self.client = GeminiWebClient(default_account=self.pool.active_entry().account)
        self.tracker = tracker or RequestTracker()

        self.log_buffer: deque[str] = deque(maxlen=200)
        self._log_queue: asyncio.Queue[str] = asyncio.Queue()
        self._model_summaries: dict[str, str] = {}
        self._notice: str = ""
        self._uvicorn_server: uvicorn.Server | None = None
        self._server_task: asyncio.Task[None] | None = None

    def _emit_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self.log_buffer.append(line)
        self._log_queue.put_nowait(line)

    def _server_running(self) -> bool:
        return self._server_task is not None and not self._server_task.done()

    async def _start_server(self) -> None:
        if self._server_running():
            return
        fastapi_app = create_app(
            default_account=self.default_account,
            pool=self.pool,
            log_callback=self._emit_log,
            client=self.client,
            tracker=self.tracker,
        )
        config = uvicorn.Config(
            fastapi_app,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._uvicorn_server = server
        self._server_task = asyncio.create_task(self._run_uvicorn(server))
        await asyncio.sleep(0.05)
        self._emit_log(f"Server listening on http://{self.host}:{self.port}/v1")

    async def _run_uvicorn(self, server: uvicorn.Server) -> None:
        try:
            await server.serve()
        except Exception as exc:
            self._emit_log(f"Server error: {exc}")
        finally:
            self._uvicorn_server = None

    async def _stop_server(self) -> None:
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._server_task is not None and not self._server_task.done():
            try:
                await asyncio.wait_for(self._server_task, timeout=3.0)
            except TimeoutError:
                self._server_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._server_task
            except Exception:
                pass
        self._uvicorn_server = None
        self._server_task = None

    async def _refresh_entry_metadata(self, entry: PoolEntry, *, save: bool = True) -> bool:
        try:
            session = await asyncio.wait_for(
                self.client.ensure_account(
                    account=entry.account,
                    cookies_file=entry.cookies_file,
                    cookies_db=entry.cookies_db,
                ),
                timeout=5.0,
            )
        except Exception:
            return False

        new_email = session.email_hint or entry.email
        new_models = [m.slug for m in session.models]
        if new_email == entry.email and new_models == entry.models:
            return False

        entry.email = new_email
        entry.models = new_models
        if new_models:
            self._model_summaries[entry.id] = ", ".join(new_models)
        if save:
            self.pool.save()
        return True

    def _format_req_summary(self, *, markup: bool = True) -> str:
        s = self.tracker.summary()
        parts = [f"{s['active']} active"]
        if s["stalled"]:
            parts.append(
                f"[bold yellow]{s['stalled']} stalled[/bold yellow]" if markup else f"{s['stalled']} stalled"
            )
        if s["error"]:
            parts.append(f"[red]{s['error']} err[/red]" if markup else f"{s['error']} err")
        parts.append(f"{s['done']} done")
        return " · ".join(parts)

    def _render_screen_header(self, subtitle: str = "", hint: str = "") -> None:
        self.console.clear()
        active = self.pool.active_entry()
        state = "● [green]RUNNING[/green]" if self._server_running() else "○ [red]STOPPED[/red]"
        active_detail = f"/u/{active.account} · {active.email}" if active.email else f"/u/{active.account}"
        active_models = self._model_summaries.get(active.id) or ", ".join(active.models)

        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold dim", no_wrap=True)
        grid.add_column()
        grid.add_row("Server:", f"[bold]http://{self.host}:{self.port}/v1[/bold]  {state}")
        grid.add_row("Active:", f"[cyan]{active.id}[/cyan] ({active_detail})")
        if active_models:
            grid.add_row("Models:", f"[dim]{active_models}[/dim]")
        grid.add_row("Requests:", self._format_req_summary(markup=True))

        self.console.print(
            Panel(grid, title="geminiweb2api", border_style="cyan", padding=(1, 2))
        )

        lock = detect_running_browser_profile(
            cookies_db=active.cookies_db,
            browser_profile=active.browser_profile,
        )
        if lock is not None:
            self.console.print(f"[bold yellow]WARN: {format_browser_running_warning(lock)}[/bold yellow]")
        if subtitle:
            self.console.print(f"[bold]{subtitle}[/bold]")
        if hint:
            self.console.print(f"[dim]{hint}[/dim]")
        self.console.print()
        if self._notice:
            self.console.print(f"[green]{self._notice}[/green]\n")
            self._notice = ""

    def _format_entry_label(self, entry_id: str) -> str:
        entry = self.pool.get_entry(entry_id)
        if entry is None:
            return entry_id
        act = "*" if entry.id == self.pool.active_id else " "
        pool_state = "on" if entry.enabled else "off"
        source = entry.label or (entry.cookies_file or entry.cookies_db or "default")
        acct_part = f"/u/{entry.account} · {entry.email}" if entry.email else f"/u/{entry.account}"
        models = self._model_summaries.get(entry.id) or ", ".join(entry.models)
        suffix = f"  [{models}]" if models else ""
        return f"{act} [{pool_state}] {entry.id} ({acct_part}) — {source}{suffix}"

    async def _watch_logs(self) -> None:
        self._render_screen_header(
            "Live Server Logs",
            hint="Esc / Backspace / q return",
        )
        if self.log_buffer:
            for line in self.log_buffer:
                self.console.print(line, markup=False)
        else:
            self.console.print("(no logs yet)")

        while not self._log_queue.empty():
            self._log_queue.get_nowait()

        back_task = asyncio.create_task(self.prompter.wait_back(""))
        try:
            while not back_task.done():
                get_task = asyncio.create_task(self._log_queue.get())
                done, _pending = await asyncio.wait(
                    {back_task, get_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if get_task in done:
                    self.console.print(get_task.result(), markup=False)
                else:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
        finally:
            if not back_task.done():
                back_task.cancel()

    async def _probe_accounts(self) -> None:
        self._render_screen_header("Probing /u/0..4 Signed-In Accounts")
        active = self.pool.active_entry()
        try:
            accounts = await self.client.list_accounts(
                max_index=5,
                cookies_file=active.cookies_file,
                cookies_db=active.cookies_db,
            )
        except Exception as exc:
            self.console.print(f"[red]Probe failed: {exc}[/red]")
            await self.prompter.wait_back("Press Esc or Backspace to return...")
            return

        added = 0
        updated = 0
        for item in accounts:
            acct = item["account"]
            if "error" in item:
                self.console.print(f"  /u/{acct}: [dim]unavailable ({item['error']})[/dim]")
                continue
            if "duplicate_of" in item:
                self.console.print(
                    f"  /u/{acct}: [dim]same as /u/{item['duplicate_of']} ({item['email']})[/dim]"
                )
                continue
            email_hint = str(item.get("email") or "")
            model_slugs = [m["slug"] for m in item["models"]]
            slugs = ", ".join(model_slugs)
            self.console.print(f"  /u/{acct}: {email_hint} -> [{slugs}]")

            matches = [
                e
                for e in self.pool.entries
                if e.account == acct
                and e.cookies_file == active.cookies_file
                and e.cookies_db == active.cookies_db
            ]
            if not matches:
                entry = self.pool.add_entry(
                    account=acct,
                    cookies_file=active.cookies_file,
                    cookies_db=active.cookies_db,
                    enabled=False,
                    email=email_hint,
                    models=model_slugs,
                )
                self._model_summaries[entry.id] = slugs
                added += 1
            else:
                for entry in matches:
                    if (email_hint and entry.email != email_hint) or entry.models != model_slugs:
                        entry.email = email_hint or entry.email
                        entry.models = list(model_slugs)
                        updated += 1
                    self._model_summaries[entry.id] = slugs

        if added or updated:
            self.pool.save()
        if added:
            self._emit_log(f"Probed and added {added} account(s) to pool (disabled by default).")
            self._notice = f"Added {added} discovered account(s) to pool."
        await self.prompter.wait_back("\nPress Esc or Backspace to return...")

    async def _account_actions_menu(self, entry_id: str) -> None:
        entry = self.pool.get_entry(entry_id)
        if entry is None:
            return
        acct_part = f"/u/{entry.account} · {entry.email}" if entry.email else f"/u/{entry.account}"
        self._render_screen_header(
            f"Account: {entry.id} ({acct_part})",
            hint="↑/↓ move · Enter select · Backspace/Esc back",
        )

        choices: list[tuple[str, str]] = []
        hotkeys: dict[str, str] = {"r": "refresh"}
        if entry.id != self.pool.active_id:
            choices.append(("[s] Set as active", "activate"))
            hotkeys["s"] = "activate"
        toggle_label = "[t] Disable in pool" if entry.enabled else "[t] Enable in pool"
        choices.append((toggle_label, "toggle"))
        hotkeys["t"] = "toggle"
        choices.append(("[r] Refresh email & models", "refresh"))
        if len(self.pool.entries) > 1:
            choices.append(("[d] Remove account", "remove"))
            hotkeys["d"] = "remove"
        choices.append(("[←] Back", "back"))

        action = await self.prompter.select("Account action:", choices, hotkeys=hotkeys)
        if action in (None, "back"):
            return

        if action == "activate":
            chosen = self.pool.set_active(entry.id)
            if self.auto_probe and (not chosen.email or not chosen.models):
                await self._refresh_entry_metadata(chosen, save=False)
            self.pool.save()
            self._emit_log(f"Switched active account -> {chosen.id} (/u/{chosen.account})")
            self._notice = f"Active account: {chosen.id} (/u/{chosen.account})."
        elif action == "toggle":
            updated = self.pool.toggle_entry(entry.id)
            self.pool.save()
            state_word = "enabled" if updated.enabled else "disabled"
            self._emit_log(f"Pool entry {updated.id} -> {state_word}")
            self._notice = f"{updated.id} {state_word} in pool."
        elif action == "refresh":
            ok = await self._refresh_entry_metadata(entry, save=True)
            if ok:
                self._notice = f"Refreshed {entry.id}: {entry.email or '-'} [{', '.join(entry.models)}]."
            else:
                self._notice = f"Refreshed {entry.id} (no changes or unreachable)."
        elif action == "remove":
            try:
                self.pool.remove_entry(entry.id)
            except (ValueError, KeyError) as exc:
                self._notice = f"Cannot remove: {exc}"
                return
            self.pool.save()
            self._emit_log(f"Removed pool entry {entry.id}")
            self._notice = f"Removed {entry.id} from pool."

    async def _accounts_menu(self) -> None:
        while True:
            self._render_screen_header(
                "Accounts",
                hint="↑/↓ move · Enter select · Backspace/Esc back",
            )
            table = Table(show_header=True, header_style="bold", expand=False)
            table.add_column("ID", style="cyan", no_wrap=True)
            table.add_column("State", no_wrap=True)
            table.add_column("Slot", no_wrap=True)
            table.add_column("Email", no_wrap=True)
            table.add_column("Models")
            for entry in self.pool.entries:
                is_active = entry.id == self.pool.active_id
                if is_active and entry.enabled:
                    st = "[cyan]* active[/cyan]"
                elif is_active:
                    st = "[yellow]* active (off)[/yellow]"
                elif entry.enabled:
                    st = "[green]on[/green]"
                else:
                    st = "[dim]off[/dim]"
                models_str = self._model_summaries.get(entry.id) or ", ".join(entry.models) or "-"
                table.add_row(
                    entry.id,
                    st,
                    f"/u/{entry.account}",
                    entry.email or "-",
                    models_str,
                )
            self.console.print(table)
            self.console.print()

            choices: list[tuple[str, str]] = [
                (self._format_entry_label(e.id), f"acct:{e.id}") for e in self.pool.entries
            ]
            choices.extend(
                [
                    ("[a] Add account", "add"),
                    ("[p] Probe /u/0..4", "probe"),
                    ("[←] Back", "back"),
                ]
            )
            choice = await self.prompter.select(
                "Select an account or action:",
                choices,
                hotkeys={"a": "add", "p": "probe"},
            )
            if choice in (None, "back"):
                return

            if choice == "add":
                acct_raw = await self.prompter.text("Account index (/u/N):", default="0")
                if acct_raw is None:
                    continue
                try:
                    acct = int(acct_raw.strip())
                    if acct < 0:
                        raise ValueError
                except ValueError:
                    self._notice = "Invalid account index (must be integer >= 0)."
                    continue
                label = (await self.prompter.text("Label (optional):", default="")) or ""
                c_file = (
                    await self.prompter.text(
                        "Cookie file path (optional, blank = default):", default=""
                    )
                ) or ""
                entry = self.pool.add_entry(
                    account=acct,
                    cookies_file=c_file.strip() or None,
                    label=label.strip(),
                    enabled=True,
                )
                if self.auto_probe:
                    await self._refresh_entry_metadata(entry, save=False)
                self.pool.save()
                self._emit_log(f"Added account {entry.id} (/u/{entry.account})")
                self._notice = f"Added {entry.id} (/u/{entry.account})."
            elif choice == "probe":
                await self._probe_accounts()
            elif choice.startswith("acct:"):
                await self._account_actions_menu(choice.removeprefix("acct:"))

    async def _configure_history_menu(self) -> None:
        self._render_screen_header(
            "Chat History Mode",
            hint="↑/↓ move · Enter select · Backspace/Esc back",
        )
        selected = await self.prompter.select(
            "New Gemini Web sessions:",
            [
                ("[t] All temporary (auto-delete, clean sidebar)", "all_temp"),
                ("[s] All saved (keep in Gemini sidebar)", "save_all"),
                ("[←] Back", "__back__"),
            ],
            hotkeys={"t": "all_temp", "s": "save_all"},
        )
        if not selected or selected == "__back__":
            return

        is_temp = selected == "all_temp"
        self.pool.set_temporary(chat=is_temp, tasks=is_temp)
        self.pool.save()
        label = "temporary" if is_temp else "saved"
        self._emit_log(f"History mode -> {label}")
        self._notice = f"History mode updated: {label}."

    async def _requests_menu(self) -> None:
        state_styles = {
            "running": "[cyan]running[/cyan]",
            "stalled": "[bold yellow]stalled[/bold yellow]",
            "done": "[green]done[/green]",
            "error": "[red]error[/red]",
            "cancelled": "[dim]cancelled[/dim]",
        }
        while True:
            self._render_screen_header(
                "Live Requests & Connections",
                hint="↑/↓ move · Enter select · Backspace/Esc back",
            )
            items = self.tracker.list_requests()
            summary = self.tracker.summary()

            if items:
                table = Table(show_header=True, header_style="bold", expand=False)
                table.add_column("ID", style="cyan", no_wrap=True)
                table.add_column("State", no_wrap=True)
                table.add_column("Model", no_wrap=True)
                table.add_column("Session", no_wrap=True)
                table.add_column("Elapsed", justify="right", no_wrap=True)
                table.add_column("Idle", justify="right", no_wrap=True)
                table.add_column("Chars", justify="right", no_wrap=True)
                table.add_column("Prompt / Error")
                for req in items:
                    d = req.to_dict(stall_seconds=self.tracker.stall_seconds)
                    st = d["state"]
                    detail = d["error"] if d["error"] else d["prompt_preview"]
                    if len(detail) > 48:
                        detail = detail[:45].rstrip() + "..."
                    if d["error"]:
                        detail = f"[red]{detail}[/red]"
                    table.add_row(
                        d["id"],
                        state_styles.get(st, st),
                        d["model"],
                        d["session_id"] or "-",
                        f"{d['elapsed_s']:.1f}s",
                        f"{d['idle_s']:.1f}s" if st in ("running", "stalled") else "-",
                        str(d["chars"]),
                        detail,
                    )
                self.console.print(table)
                self.console.print()
            else:
                self.console.print("[dim](no requests recorded yet)[/dim]\n")

            choices: list[tuple[str, str]] = [("[r] Refresh", "refresh")]
            hotkeys: dict[str, str] = {"r": "refresh", "l": "logs"}
            active_items = [r for r in items if self.tracker.is_active(r.id)]
            if active_items:
                choices.append(("[c] Cancel an active request", "cancel"))
                hotkeys["c"] = "cancel"
            if summary["stalled"]:
                choices.append((f"[k] Cancel all stalled ({summary['stalled']})", "cancel_stalled"))
                hotkeys["k"] = "cancel_stalled"
            finished_count = len(items) - len(active_items)
            if finished_count:
                choices.append(("[x] Clear finished history", "clear"))
                hotkeys["x"] = "clear"
            choices.append(("[l] Live server logs", "logs"))
            choices.append(("[←] Back", "back"))

            action = await self.prompter.select("Request monitor:", choices, hotkeys=hotkeys)
            if action in (None, "back"):
                return
            if action == "refresh":
                continue
            if action == "logs":
                await self._watch_logs()
            elif action == "cancel":
                cancel_choices = [
                    (
                        f"{r.id} [{r.effective_state(stall_seconds=self.tracker.stall_seconds)}] "
                        f"{r.model} — {r.prompt_preview}",
                        r.id,
                    )
                    for r in active_items
                ]
                cancel_choices.append(("[←] Back", "__back__"))
                target = await self.prompter.select("Select request to cancel:", cancel_choices)
                if target and target != "__back__":
                    if self.tracker.cancel(target):
                        self._emit_log(f"tracker: cancelled {target} from TUI")
                        self._notice = f"Cancelled {target}."
                    else:
                        self._notice = f"{target} already finished."
            elif action == "cancel_stalled":
                cancelled = self.tracker.cancel_all(stalled_only=True)
                self._emit_log(f"tracker: cancelled {len(cancelled)} stalled request(s)")
                self._notice = f"Cancelled {len(cancelled)} stalled request(s)."
            elif action == "clear":
                cleared = self.tracker.clear_history()
                self._notice = f"Cleared {cleared} finished request(s)."

    async def run(self) -> int:
        if self.auto_start:
            await self._start_server()
        if self.auto_probe:
            active = self.pool.active_entry()
            if not active.email or not active.models:
                await self._refresh_entry_metadata(active)

        try:
            while True:
                self._render_screen_header(
                    hint="↑/↓ move · Enter select · s start/stop · q quit"
                )
                server_action_label = (
                    "[s] Stop server" if self._server_running() else "[s] Start server"
                )
                hist_state = (
                    "temporary"
                    if (self.pool.temporary_chat and self.pool.temporary_tasks)
                    else "saved"
                )
                s = self.tracker.summary()
                req_badge = (
                    f"{s['active']} active, {s['stalled']} stalled"
                    if (s["active"] or s["stalled"])
                    else (f"{s['done']} done" if s["done"] else "idle")
                )
                active = self.pool.active_entry()
                enabled = self.pool.enabled_entries()
                choice = await self.prompter.select(
                    "Main menu:",
                    [
                        (server_action_label, "server"),
                        (f"[r] Requests ({req_badge})", "requests"),
                        ("[l] Live server logs", "logs"),
                        (f"[a] Accounts ({len(enabled)}/{len(self.pool.entries)} · {active.id})", "accounts"),
                        (f"[m] Routing ({self.pool.strategy})", "strategy"),
                        (f"[h] History ({hist_state})", "history"),
                        ("[q] Quit", "quit"),
                    ],
                    hotkeys={
                        "s": "server",
                        "r": "requests",
                        "l": "logs",
                        "a": "accounts",
                        "m": "strategy",
                        "h": "history",
                        "q": "quit",
                    },
                )
                if choice in (None, "quit"):
                    break
                if choice == "requests":
                    await self._requests_menu()
                elif choice == "logs":
                    await self._watch_logs()
                elif choice == "accounts":
                    await self._accounts_menu()
                elif choice == "strategy":
                    next_strategy = "round_robin" if self.pool.strategy == "single" else "single"
                    self.pool.set_strategy(next_strategy)
                    self.pool.save()
                    self._emit_log(f"Routing strategy -> {next_strategy}")
                    self._notice = f"Routing strategy set to {next_strategy}."
                elif choice == "history":
                    await self._configure_history_menu()
                elif choice == "server":
                    if self._server_running():
                        await self._stop_server()
                        self._emit_log("Server stopped.")
                        self._notice = "Server stopped."
                    else:
                        await self._start_server()
                        self._notice = "Server started."
        finally:
            self.console.clear()
            await self._stop_server()
            await self.client.close()
        return 0

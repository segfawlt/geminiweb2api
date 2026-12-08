"""Tests for the arrow-key interactive menu in geminiweb2api.interactive."""

import asyncio
import json
import urllib.request
from pathlib import Path

from rich.console import Console

from geminiweb2api.interactive import InteractiveSession, QuestionaryPrompter
from geminiweb2api.pool import AccountPool


class ScriptedPrompter:
    """Deterministic Prompter stub driving select/checkbox/text/wait_enter steps."""

    def __init__(self, actions: list[tuple[str, object]]) -> None:
        self._actions = iter(actions)
        self.recorded_selects: list[tuple[str, list[tuple[str, str]], dict[str, str] | None]] = []

    def _next(self, expected_kind: str):
        kind, val = next(self._actions)
        assert kind == expected_kind, f"Expected prompt {expected_kind!r}, got {kind!r}"
        return val

    async def select(
        self,
        message: str,
        choices: list[tuple[str, str]],
        *,
        hotkeys: dict[str, str] | None = None,
    ) -> str | None:
        self.recorded_selects.append((message, choices, hotkeys))
        val = self._next("select")
        valid = {v for _lbl, v in choices}
        assert val in valid, f"{val!r} not in available choices {valid}"
        return val

    async def checkbox(
        self, message: str, choices: list[tuple[str, str, bool]]
    ) -> list[str] | None:
        return self._next("checkbox")

    async def text(self, message: str, default: str = "") -> str | None:
        return self._next("text")

    async def wait_back(self, message: str = "") -> None:
        self._next("wait_back")


def test_questionary_prompter_instantiates() -> None:
    p = QuestionaryPrompter()
    assert hasattr(p, "select") and hasattr(p, "checkbox") and hasattr(p, "text")


def test_interactive_arrow_menu_clears_and_updates_pool(tmp_path: Path) -> None:
    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=4, config_path=pool_path)
    console = Console(quiet=True)
    clear_calls = 0
    orig_clear = console.clear

    def counted_clear(*args, **kwargs):
        nonlocal clear_calls
        clear_calls += 1
        return orig_clear(*args, **kwargs)

    console.clear = counted_clear  # type: ignore[method-assign]

    prompter = ScriptedPrompter(
        [
            ("select", "strategy"),  # toggle strategy -> round_robin
            ("select", "accounts"),  # enter unified Accounts screen
            ("select", "add"),  # add account
            ("text", "2"),  # /u/2
            ("text", "work"),  # label
            ("text", ""),  # default cookies
            ("select", "acct:work-u2"),  # open actions for work-u2
            ("select", "activate"),  # set work-u2 as active
            ("select", "acct:work-u2"),  # reopen actions for work-u2
            ("select", "toggle"),  # disable work-u2 in pool
            ("select", "back"),  # back to main menu
            ("select", "quit"),  # quit
        ]
    )

    session = InteractiveSession(
        pool=pool,
        auto_start=False,
        prompter=prompter,
        console=console,
    )
    rc = asyncio.run(session.run())
    assert rc == 0
    assert clear_calls >= 6

    reloaded = AccountPool.load(default_account=4, config_path=pool_path)
    assert reloaded.strategy == "round_robin"
    assert reloaded.active_id == "work-u2"
    assert [e.id for e in reloaded.entries] == ["u4", "work-u2"]
    work = reloaded.get_entry("work-u2")
    assert work is not None and work.enabled is False


def test_interactive_autostart_serves_and_exits_cleanly(tmp_path: Path) -> None:
    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=4, config_path=pool_path)

    class ServerCheckPrompter(ScriptedPrompter):
        def __init__(self) -> None:
            super().__init__([("select", "quit")])
            self.pool_resp: dict = {}

        async def select(
            self,
            message: str,
            choices: list[tuple[str, str]],
            *,
            hotkeys: dict[str, str] | None = None,
        ) -> str | None:
            def _fetch() -> dict:
                with urllib.request.urlopen("http://127.0.0.1:18790/v1/pool", timeout=5) as r:
                    return json.loads(r.read().decode())

            self.pool_resp = await asyncio.to_thread(_fetch)
            return await super().select(message, choices, hotkeys=hotkeys)

    async def _run() -> None:
        prompter = ServerCheckPrompter()
        session = InteractiveSession(
            host="127.0.0.1",
            port=18790,
            pool=pool,
            auto_start=True,
            auto_probe=False,
            prompter=prompter,
            console=Console(quiet=True),
        )
        rc = await session.run()
        assert rc == 0
        assert prompter.pool_resp["active_id"] == "u4"
        assert not session._server_running()

    asyncio.run(_run())


def test_interactive_history_menu_persists_per_mode_temporary(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_TEMPORARY_CHAT", raising=False)
    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=4, config_path=pool_path)

    prompter = ScriptedPrompter(
        [
            ("select", "history"),
            ("select", "save_all"),
            ("select", "quit"),
        ]
    )
    session = InteractiveSession(
        pool=pool,
        auto_start=False,
        prompter=prompter,
        console=Console(quiet=True),
    )
    rc = asyncio.run(session.run())
    assert rc == 0

    reloaded = AccountPool.load(default_account=4, config_path=pool_path)
    assert reloaded.temporary_chat is False
    assert reloaded.temporary_tasks is False
    assert reloaded.temporary_for_mode("chat") is False
    assert reloaded.temporary_for_mode("tasks") is False


def test_interactive_displays_and_probes_email_and_models(tmp_path: Path) -> None:
    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=0, config_path=pool_path)
    pool.active_entry().email = "ca***@gmail.com"
    pool.active_entry().models = ["auto"]

    console = Console(record=True, width=120)
    prompter = ScriptedPrompter(
        [
            ("select", "accounts"),
            ("select", "probe"),
            ("wait_back", None),
            ("select", "back"),
            ("select", "quit"),
        ]
    )
    session = InteractiveSession(
        pool=pool,
        auto_start=False,
        prompter=prompter,
        console=console,
    )

    label_before = session._format_entry_label("u0")
    assert "ca***@gmail.com" in label_before
    assert "[auto]" in label_before

    async def fake_list_accounts(max_index: int = 5, **kwargs):
        return [
            {
                "account": 0,
                "email": "ca***@gmail.com",
                "models": [{"slug": "auto"}],
            },
            {
                "account": 1,
                "email": "gi***@gmail.com",
                "models": [
                    {"slug": "auto"},
                    {"slug": "4-hydrogen"},
                    {"slug": "neon"},
                    {"slug": "carbon"},
                ],
            },
        ]

    session.client.list_accounts = fake_list_accounts  # type: ignore[method-assign]
    rc = asyncio.run(session.run())
    assert rc == 0

    rendered = console.export_text()
    assert "ca***@gmail.com" in rendered
    assert "Models:" in rendered and "auto" in rendered

    reloaded = AccountPool.load(default_account=0, config_path=pool_path)
    u0 = reloaded.get_entry("u0")
    u1 = reloaded.get_entry("u1")
    assert u0 is not None and u0.email == "ca***@gmail.com" and u0.models == ["auto"]
    assert u1 is not None and u1.email == "gi***@gmail.com"
    assert u1.models == ["auto", "4-hydrogen", "neon", "carbon"]
    assert "gi***@gmail.com" in session._format_entry_label("u1")
    assert "[auto, 4-hydrogen, neon, carbon]" in session._format_entry_label("u1")


def test_interactive_warns_when_browser_profile_running(
    tmp_path: Path, monkeypatch
) -> None:
    from geminiweb2api.cookies import BrowserLockStatus

    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=0, config_path=pool_path)
    pool.active_entry().browser_profile = str(tmp_path / "chromium")

    monkeypatch.setattr(
        "geminiweb2api.interactive.detect_running_browser_profile",
        lambda **_kwargs: BrowserLockStatus(
            running=True,
            browser="chromium",
            pid=4242,
            profile_dir=str(tmp_path / "chromium"),
            lock_path=str(tmp_path / "chromium" / "SingletonLock"),
        ),
    )
    console = Console(record=True, width=120)
    session = InteractiveSession(
        pool=pool,
        auto_start=False,
        prompter=ScriptedPrompter([("select", "quit")]),
        console=console,
    )
    rc = asyncio.run(session.run())
    assert rc == 0
    rendered = console.export_text()
    assert "WARN: Browser running (chromium, PID 4242)" in rendered
    assert "close the browser before running the server" in rendered


def test_interactive_requests_monitor_displays_cancels_and_clears(tmp_path: Path) -> None:
    from geminiweb2api.tracker import RequestTracker

    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=0, config_path=pool_path)
    tracker = RequestTracker(stall_seconds=10.0)

    r_done = tracker.start(account_id="u0", account=0, model="4-hydrogen:chat", mode="chat", prompt="Quick done")
    tracker.record_activity(r_done.id, chars=42)
    tracker.finish(r_done.id, state="done")

    r_stall = tracker.start(account_id="u0", account=0, model="carbon:chat", mode="chat", session_id="s-stall", prompt="Stalled ask")
    r_stall.last_activity_mono -= 25.0

    r_run = tracker.start(account_id="u0", account=0, model="auto:chat", mode="chat", prompt="Live ask")

    prompter = ScriptedPrompter(
        [
            ("select", "requests"),
            ("select", "cancel_stalled"),
            ("select", "clear"),
            ("select", "back"),
            ("select", "quit"),
        ]
    )
    console = Console(record=True, width=130)
    session = InteractiveSession(
        pool=pool,
        auto_start=False,
        prompter=prompter,
        console=console,
        tracker=tracker,
    )
    rc = asyncio.run(session.run())
    assert rc == 0

    rendered = console.export_text()
    assert "Live Requests & Connections" in rendered
    assert "Stalled ask" in rendered
    assert "stalled" in rendered
    assert r_stall._cancelled is True
    assert r_run._cancelled is False
    assert tracker.summary()["done"] == 0


def test_interactive_top_server_toggle_and_navigation_keybinds(tmp_path: Path) -> None:
    import questionary
    from prompt_toolkit.keys import Keys

    from geminiweb2api.interactive import _bind_navigation_keys

    pool_path = tmp_path / "pool.json"
    pool = AccountPool.load(default_account=0, config_path=pool_path)
    prompter = ScriptedPrompter([("select", "quit")])
    session = InteractiveSession(
        pool=pool,
        auto_start=False,
        prompter=prompter,
        console=Console(quiet=True),
    )
    assert asyncio.run(session.run()) == 0

    _msg, main_choices, main_hotkeys = prompter.recorded_selects[0]
    assert [c[1] for c in main_choices] == [
        "server",
        "requests",
        "logs",
        "accounts",
        "strategy",
        "history",
        "quit",
    ]
    assert "[s]" in main_choices[0][0]
    assert main_hotkeys is not None and main_hotkeys.get("s") == "server"
    assert main_hotkeys.get("a") == "accounts"
    assert main_hotkeys.get("q") == "quit"

    # Verify questionary keybindings attach Esc/Backspace/Left + hotkeys on select, but not Backspace on text
    q_sel = _bind_navigation_keys(
        questionary.select("Menu:", choices=["a", "b"], use_shortcuts=False),
        allow_back_keys=True,
        hotkeys={"s": "server"},
    )
    sel_keys = {b.keys[0] for b in q_sel.application.key_bindings.bindings}
    assert Keys.Escape in sel_keys
    assert Keys.Backspace in sel_keys or Keys.ControlH in sel_keys
    assert Keys.Left in sel_keys
    assert "s" in sel_keys

    q_txt = _bind_navigation_keys(
        questionary.text("Prompt:"),
        allow_back_keys=False,
    )
    txt_keys = {b.keys[0] for b in q_txt.application.key_bindings.bindings}
    assert Keys.Escape in txt_keys
    assert Keys.Left not in txt_keys

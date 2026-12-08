"""Unit tests for geminiweb2api.sessions and MCP tool registration."""

import asyncio
from pathlib import Path

from geminiweb2api.mcp_server import mcp
from geminiweb2api.sessions import SessionState, SessionStore


def test_named_sessions_persist_and_delete(tmp_path: Path) -> None:
    path = tmp_path / "sessions.json"
    store = SessionStore.load(path=path)

    state = SessionState(
        entry_id="u4",
        account=4,
        cookies_file=None,
        cookies_db=None,
        cid="c_123",
        rid="r_456",
        rcid="rc_789",
        context="ctx",
        temporary=True,
    )
    store.put_named("review-1", state)

    reloaded = SessionStore.load(path=path)
    got = reloaded.get_named("review-1")
    assert got is not None
    assert got.cid == "c_123"
    assert got.account == 4

    assert reloaded.delete_named("review-1") is True
    assert reloaded.get_named("review-1") is None


def test_prefix_matching_across_three_turns(tmp_path: Path) -> None:
    store = SessionStore.load(path=tmp_path / "sessions.json")

    # Turn 1: stateless OpenAI client sends [U1]
    t1_msgs = [("system", "Be concise."), ("user", "Remember ACORN-77.")]
    assert store.match_prefix(t1_msgs) is None
    s1 = SessionState(
        entry_id="u4",
        account=4,
        cookies_file=None,
        cookies_db=None,
        cid="c_abc",
        rid="r_1",
        rcid="rc_1",
    )
    store.record_prefix(t1_msgs, "OK", s1)

    # Turn 2: client resends [system, U1, A1, U2]
    t2_msgs = [
        ("system", " Be concise. "),
        ("user", "Remember ACORN-77."),
        ("assistant", "OK"),
        ("user", "What is the code word?"),
    ]
    hit2 = store.match_prefix(t2_msgs)
    assert hit2 is not None
    matched2, new_user2 = hit2
    assert matched2.cid == "c_abc"
    assert matched2.account == 4
    assert new_user2 == "What is the code word?"

    s2 = SessionState(
        entry_id="u4",
        account=4,
        cookies_file=None,
        cookies_db=None,
        cid="c_abc",
        rid="r_2",
        rcid="rc_2",
    )
    store.record_prefix(t2_msgs, "ACORN-77", s2)

    # Turn 3: client resends [system, U1, A1, U2, A2, U3]
    t3_msgs = t2_msgs + [("assistant", "ACORN-77"), ("user", "Repeat it twice.")]
    hit3 = store.match_prefix(t3_msgs)
    assert hit3 is not None
    matched3, new_user3 = hit3
    assert matched3.rid == "r_2"
    assert new_user3 == "Repeat it twice."


def test_mcp_server_registers_expected_tools() -> None:
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert {"gemini_task", "gemini_chat", "gemini_models", "gemini_reset_session"} <= set(by_name)

    instructions = mcp.instructions or ""
    for token in (
        "carbon",
        "neon",
        "4-hydrogen",
        "auto",
        "fastest speed",
        "session_id",
        "safety filters",
        "neutral",
    ):
        assert token in instructions

    for tool_name in ("gemini_chat", "gemini_task"):
        desc = by_name[tool_name].description or ""
        assert "auto" in desc and "fastest speed" in desc

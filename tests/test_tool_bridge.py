"""Tests for XML+CDATA tool-calling bridge, streaming filter, and FastAPI multi-turn loops."""

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from geminiweb2api.pool import AccountPool
from geminiweb2api.protocol import ModelInfo, StreamChunk
from geminiweb2api.server import create_app
from geminiweb2api.sessions import SessionStore
from geminiweb2api.tool_bridge import (
    TOOL_UNAVAILABLE_SYSTEM_MESSAGE,
    ToolCallStreamFilter,
    parse_tool_calls,
    strip_tool_markup,
)


SAMPLE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a file",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
]


def test_parse_cdata_preserves_fences_xml_quotes_and_newlines() -> None:
    payload = '```python\nprint("hi")\n```\n<div>ok</div>'
    raw = (
        "<tool_calls><tool_call>"
        "<tool_name>write_file</tool_name>"
        f"<parameters><path><![CDATA[app.py]]></path><content><![CDATA[{payload}]]></content></parameters>"
        "</tool_call></tool_calls>"
    )
    calls = parse_tool_calls(
        raw,
        allowed_names={"write_file"},
        param_schemas={"write_file": {"path": "string", "content": "string"}},
    )
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "write_file"
    args = json.loads(calls[0]["function"]["arguments"])
    assert args["path"] == "app.py"
    assert args["content"] == payload


def test_parse_wrapped_xml_fence_parallel_and_json_params_filters_unknown() -> None:
    raw = (
        "Checking now.\n"
        "```xml\n"
        "<tool_calls>"
        '<tool_call><tool_name>read_file</tool_name><parameters>{"path": "a.py", "limit": 25}</parameters></tool_call>'
        "<tool_call><tool_name>TOOL_NAME</tool_name><parameters><x>1</x></parameters></tool_call>"
        "<tool_call><tool_name>read_file</tool_name><parameters><path><![CDATA[b.py]]></path><limit>10</limit></parameters></tool_call>"
        "</tool_calls>\n"
        "```"
    )
    calls = parse_tool_calls(
        raw,
        allowed_names={"read_file", "write_file"},
        param_schemas={"read_file": {"path": "string", "limit": "integer"}},
    )
    assert len(calls) == 2
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a.py", "limit": 25}
    assert json.loads(calls[1]["function"]["arguments"]) == {"path": "b.py", "limit": 10}
    assert strip_tool_markup(raw) == "Checking now."


def test_stream_filter_holds_split_tags_and_flushes_false_alarms() -> None:
    filt = ToolCallStreamFilter(allowed_names={"read_file"})
    chunks = ["Checking ", "<to", "ol_call><tool_name>read_file</tool_name>", "<parameters><path>x.py</path></parameters></tool_call>"]
    emitted = [filt.feed(c) for c in chunks]
    assert "".join(emitted) == "Checking "
    rem, calls = filt.finish()
    assert rem == ""
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "read_file"

    false_alarm = ToolCallStreamFilter(allowed_names={"read_file"})
    out1 = false_alarm.feed("if a <")
    assert out1 == "if a "
    out2 = false_alarm.feed(" b:")
    assert out2 == "< b:"
    rem2, calls2 = false_alarm.finish()
    assert rem2 == ""
    assert calls2 == []


class FakeToolClient:
    """Fake GeminiWebClient recording prompts and cid reuse across multi-turn tool loops."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.turn = 0

    async def ensure_account(self, account: int, **kwargs: Any):
        return type(
            "Acct",
            (),
            {
                "account": account,
                "email_hint": "u4@example.com",
                "models": [
                    ModelInfo(
                        model_id="m-carbon",
                        display_name="Carbon",
                        description="",
                        model_number=1,
                        capacity=1,
                    )
                ],
            },
        )()

    async def stream(self, prompt: str, mode: str, cid: str = "", **kwargs: Any):
        self.calls.append({"prompt": prompt, "mode": mode, "cid": cid, "stream": True})
        self.turn += 1
        if self.turn == 1:
            for part in (
                "Reading ",
                "<to",
                "ol_calls><tool_call><tool_name>read_file</tool_name>"
                "<parameters><path><![CDATA[README.md]]></path></parameters>"
                "</tool_call></tool_calls>",
            ):
                yield StreamChunk(text_delta=part, cid="c-tool-1", rid="r-1", rcid="rc-1", context="ctx-1")
        else:
            yield StreamChunk(text_delta="Done reading README.", cid="c-tool-1", rid="r-2", rcid="rc-2", context="ctx-2")

    async def generate(self, prompt: str, mode: str, cid: str = "", **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "mode": mode, "cid": cid, "stream": False})
        if mode == "tasks":
            return {"text": "Tasks mode notice received.", "thoughts": "", "cid": "c-tasks", "rid": "r-1", "rcid": "rc-1", "context": ""}
        return {
            "text": '<tool_calls><tool_call><tool_name>read_file</tool_name><parameters><path>a.txt</path></parameters></tool_call></tool_calls>',
            "thoughts": "",
            "cid": "c-nonstream",
            "rid": "r-1",
            "rcid": "rc-1",
            "context": "",
        }


def test_server_streaming_tool_loop_and_tasks_guard(tmp_path: Path) -> None:
    fake = FakeToolClient()
    app = create_app(
        default_account=4,
        pool=AccountPool.load(default_account=4, config_path=tmp_path / "pool.json"),
        client=fake,  # type: ignore[arg-type]
        session_store=SessionStore(path=tmp_path / "sessions.json"),
    )
    client = TestClient(app)

    # Turn 1 (streaming chat + tools) -> emits partial visible text + tool_calls + finish_reason=tool_calls
    r1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "carbon",
            "stream": True,
            "tools": SAMPLE_TOOLS,
            "messages": [{"role": "user", "content": "Read README.md"}],
        },
    )
    assert r1.status_code == 200
    events = [
        json.loads(line[6:])
        for line in r1.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert "Available tools:" in fake.calls[0]["prompt"]
    content_str = "".join(e["choices"][0]["delta"].get("content", "") for e in events)
    assert content_str == "Reading "
    tc_chunks = [e["choices"][0]["delta"]["tool_calls"] for e in events if "tool_calls" in e["choices"][0]["delta"]]
    assert len(tc_chunks) == 1
    tool_call = tc_chunks[0][0]
    assert tool_call["function"]["name"] == "read_file"
    assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"

    # Turn 2: harness sends assistant(tool_calls) + role=tool result -> hits prefix match on c-tool-1!
    r2 = client.post(
        "/v1/chat/completions",
        json={
            "model": "carbon",
            "stream": True,
            "tools": SAMPLE_TOOLS,
            "messages": [
                {"role": "user", "content": "Read README.md"},
                {"role": "assistant", "content": "Reading", "tool_calls": [tool_call]},
                {"role": "tool", "tool_call_id": tool_call["id"], "name": "read_file", "content": "# Title"},
            ],
        },
    )
    assert r2.status_code == 200
    assert fake.calls[1]["cid"] == "c-tool-1"
    assert "<tool_result" in fake.calls[1]["prompt"]
    assert "# Title" in fake.calls[1]["prompt"]
    assert "Available tools:" not in fake.calls[1]["prompt"]

    # Tasks mode with tools -> injects TOOL_UNAVAILABLE_SYSTEM_MESSAGE and returns finish_reason=stop
    r3 = client.post(
        "/v1/chat/completions",
        json={
            "model": "carbon:tasks",
            "stream": False,
            "tools": SAMPLE_TOOLS,
            "messages": [{"role": "user", "content": "Read README.md"}],
        },
    )
    assert r3.status_code == 200
    assert TOOL_UNAVAILABLE_SYSTEM_MESSAGE in fake.calls[2]["prompt"]
    assert r3.json()["choices"][0]["finish_reason"] == "stop"

"""Unit tests for geminiweb2api.protocol."""

import json

import pytest

from geminiweb2api.protocol import (
    IncrementalStreamParser,
    ModelInfo,
    build_generate_request,
    parse_model_spec,
    parse_models_from_status,
    resolve_model,
)


def _sample_models() -> list[ModelInfo]:
    return [
        ModelInfo(
            model_id="1d44b34bcaa1c04d",
            display_name="Tự động",
            description="Thích ứng với nhu cầu của bạn",
            model_number=6,
            capacity=2,
        ),
        ModelInfo(
            model_id="56fdd199312815e2",
            display_name="4 Hydrogen",
            description="4 Hydrogen",
            model_number=1,
            capacity=2,
        ),
        ModelInfo(
            model_id="797f3d0293f288ad",
            display_name="Neon",
            description="4 Neon",
            model_number=3,
            capacity=2,
        ),
        ModelInfo(
            model_id="95a4c0abcba24364",
            display_name="Carbon",
            description="4 Carbon",
            model_number=8,
            capacity=2,
        ),
    ]


def test_parse_model_spec() -> None:
    assert parse_model_spec("u4/carbon:tasks", default_account=0) == (4, "carbon", "tasks")
    assert parse_model_spec("carbon:tasks", default_account=4) == (4, "carbon", "tasks")
    assert parse_model_spec("neon", default_account=4) == (4, "neon", "chat")
    assert parse_model_spec("u2/4-hydrogen:chat", default_account=4) == (2, "4-hydrogen", "chat")

    with pytest.raises(ValueError, match="Unsupported mode"):
        parse_model_spec("carbon:invalid", default_account=4)


def test_resolve_model_strict_and_aliases() -> None:
    models = _sample_models()

    assert resolve_model(models, "95a4c0abcba24364").display_name == "Carbon"
    assert resolve_model(models, "Carbon").model_id == "95a4c0abcba24364"
    assert resolve_model(models, "4-carbon").model_id == "95a4c0abcba24364"
    assert resolve_model(models, "4-neon").model_id == "797f3d0293f288ad"
    assert resolve_model(models, "4-hydrogen").model_id == "56fdd199312815e2"
    assert resolve_model(models, "hydrogen").model_id == "56fdd199312815e2"
    assert resolve_model(models, "auto").model_id == "1d44b34bcaa1c04d"

    with pytest.raises(ValueError, match="Available models"):
        resolve_model(models, "gemini-4-argon")


def test_parse_models_from_status() -> None:
    payload = [
        [
            "wrb.fr",
            "otAQ7b",
            json.dumps(
                {
                    "15": None,
                }
            ),
        ]
    ]
    assert parse_models_from_status(json.dumps(payload)) == []

    body = [None] * 18
    body[15] = [
        ["id1", "Tự động", "Auto desc", None, 2, *([None] * 12), 6],
        ["id2", "Carbon", "4 Carbon", None, 2, *([None] * 12), 8],
    ]
    raw = ')]}\'\n\n123\n' + json.dumps([["wrb.fr", "otAQ7b", json.dumps(body), None, None, None, "generic"]])
    parsed = parse_models_from_status(raw)
    assert len(parsed) == 2
    assert parsed[0].slug == "auto"
    assert parsed[1].slug == "carbon"
    assert parsed[1].model_number == 8


def test_build_generate_request_tasks_vs_chat() -> None:
    carbon = _sample_models()[3]

    # Tasks mode ignores extended_thinking=True and sets mode=40 + flag=1
    headers_t, inner_t_str = build_generate_request(
        prompt="hello",
        model=carbon,
        mode="tasks",
        extended_thinking=True,
        context="ctx_tok",
        temporary=True,
    )
    inner_t = json.loads(inner_t_str)
    assert inner_t[2][9] == "ctx_tok"
    assert inner_t[45] == 1
    assert inner_t[49] == 40
    assert inner_t[83] == 1
    assert inner_t[80] == 1
    assert inner_t[79] == 8
    header_t = json.loads(headers_t["x-goog-ext-525001261-jspb"])
    assert header_t[4] == "95a4c0abcba24364"
    assert header_t[14] == 8
    assert header_t[15] == 1

    # Chat mode honors extended_thinking=True and leaves Tasks flags unset
    headers_c, inner_c_str = build_generate_request(
        prompt="hello", model=carbon, mode="chat", extended_thinking=True, temporary=False
    )
    inner_c = json.loads(inner_c_str)
    assert inner_c[45] is None
    assert inner_c[49] is None
    assert inner_c[83] is None
    assert inner_c[80] == 2
    header_c = json.loads(headers_c["x-goog-ext-525001261-jspb"])
    assert header_c[15] == 2


def test_incremental_stream_parser_splits_and_diffs() -> None:
    def make_frame(cid: str, thoughts: str, text: str, ctx: str | None = None) -> str:
        cand = ["rc_1", [text] if text else None] + [None] * 35 + [[[thoughts]] if thoughts else None]
        body = [None] * 26
        body[1] = [cid, "r_1"]
        body[4] = [cand]
        if ctx:
            body[25] = ctx
        return json.dumps([["wrb.fr", None, json.dumps(body)]]) + "\n"

    def make_ctx_only_frame(cid: str, ctx: str) -> str:
        body = [None] * 26
        body[1] = [cid, "r_1"]
        body[25] = ctx
        return json.dumps([["wrb.fr", None, json.dumps(body)]]) + "\n"

    f1 = make_frame("c_1", "Step 1\n", "")
    f2 = make_frame("c_1", "Step 1\nStep 2\n", "39")
    f3 = make_frame("c_1", "Step 1\nStep 2\n", "391")
    f4 = make_ctx_only_frame("c_1", "ctx_final")
    full = ")]}'\n100\n" + f1 + "200\n" + f2 + "300\n" + f3 + "400\n" + f4

    # Feed in awkward small chunks that split mid-marker and mid-JSON
    parser = IncrementalStreamParser()
    chunks = []
    step = 17
    for i in range(0, len(full), step):
        chunks.extend(parser.feed(full[i : i + step]))

    assert "".join(c.thoughts_delta for c in chunks) == "Step 1\nStep 2\n"
    assert "".join(c.text_delta for c in chunks) == "391"
    assert any(c.cid == "c_1" and c.rcid == "rc_1" for c in chunks)
    assert any(c.context == "ctx_final" for c in chunks)

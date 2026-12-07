"""Prompt-level XML+CDATA tool-calling bridge for OpenAI harnesses (OpenCode, etc.)."""

from __future__ import annotations

import html
import json
import re
import uuid
from typing import Any

TOOL_UNAVAILABLE_SYSTEM_MESSAGE = (
    "This backend mode cannot execute local tools, shell commands, or file operations. "
    "Do not claim to have run tools or inspected local files. "
    "Switch to Chat mode (without ':tasks') for local tool calling."
)

_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_TOOL_BLOCK_RE = re.compile(
    r"(?is)<tool_call\b[^>]*>(.*?)</tool_call>"
    r"|<function_call\b[^>]*>(.*?)</function_call>"
    r"|<invoke\b[^>]*>(.*?)</invoke>"
)
_STRIP_MARKUP_RE = re.compile(
    r"(?is)(?:```[a-zA-Z0-9_-]*\s*\n\s*)?"
    r"(?:<tool_calls\b[^>]*>.*?</tool_calls>"
    r"|<tool_call\b[^>]*>.*?</tool_call>"
    r"|<function_call\b[^>]*>.*?</function_call>"
    r"|<invoke\b[^>]*>.*?</invoke>)"
    r"(?:\s*\n?\s*```)?"
)
_TRIGGER_START_RE = re.compile(
    r"(?is)(?:```[a-zA-Z0-9_-]*\s*\n\s*)?"
    r"(?:<tool_calls(?:\s|>|$)|<tool_call(?:\s|>|$)|<function_call(?:\s|>|$)|<invoke(?:\s|>|$))"
)
_TRIGGER_PREFIXES = ("<tool_calls", "<tool_call", "<function_call", "<invoke")
_XML_PARAM_RE = re.compile(r"(?is)<([a-zA-Z_][\w.-]*)\b[^>]*>(.*?)</\1>")


def _tool_meta(tool: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
    name = str(tool.get("name") or fn.get("name") or "").strip()
    desc = str(tool.get("description") or fn.get("description") or "").strip()
    schema = (
        tool.get("parameters")
        or tool.get("input_schema")
        or fn.get("parameters")
        or fn.get("input_schema")
        or {}
    )
    return name, desc, schema if isinstance(schema, dict) else {}


def allowed_tool_names(tools: list[dict[str, Any]] | None) -> set[str]:
    """Return the set of declared tool/function names from an OpenAI tools list."""
    if not tools:
        return set()
    names: set[str] = set()
    for tool in tools:
        if isinstance(tool, dict):
            name, _, _ = _tool_meta(tool)
            if name:
                names.add(name)
    return names


def extract_tool_param_types(tools: list[dict[str, Any]] | None) -> dict[str, dict[str, str]]:
    """Map `{tool_name: {param_name: json_schema_type}}` for schema-aware decoding."""
    out: dict[str, dict[str, str]] = {}
    if not tools:
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name, _, schema = _tool_meta(tool)
        props = schema.get("properties") if isinstance(schema, dict) else None
        if name and isinstance(props, dict):
            out[name] = {
                str(k): str(v.get("type") or "")
                for k, v in props.items()
                if isinstance(v, dict)
            }
    return out


def build_tool_prompt(
    tools: list[dict[str, Any]],
    tool_choice: str | dict[str, Any] | None = None,
) -> str:
    """Build system instructions teaching Gemini Web to emit XML+CDATA tool calls."""
    if not tools or tool_choice == "none":
        return ""

    blocks: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name, desc, schema = _tool_meta(tool)
        if not name:
            continue
        blocks.append(
            f"Tool: {name}\n"
            f"Description: {desc}\n"
            f"Parameters: {json.dumps(schema, ensure_ascii=False, separators=(',', ':'))}"
        )

    if not blocks:
        return ""

    choice_rule = ""
    if tool_choice == "required":
        choice_rule = "- For this turn, you MUST emit at least one <tool_call>.\n"
    elif isinstance(tool_choice, dict):
        fn = tool_choice.get("function")
        forced = str((fn.get("name") if isinstance(fn, dict) else "") or tool_choice.get("name") or "").strip()
        if forced:
            choice_rule = f"- For this turn, you MUST call the tool `{forced}`.\n"

    return (
        "Available tools:\n"
        + "\n\n".join(blocks)
        + "\n\nTool use rules:\n"
        "- If the user asks to list, read, search, edit files, inspect project state, or run a command, "
        "you MUST call an appropriate tool above. Never claim you cannot access local files or tools.\n"
        f"{choice_rule}"
        "- When calling tools, output ONLY raw XML in this exact structure (no markdown code fences):\n"
        "<tool_calls><tool_call><tool_name>TOOL_NAME</tool_name><parameters>"
        "<PARAM><![CDATA[value]]></PARAM>"
        "</parameters></tool_call></tool_calls>\n"
        "- You may emit multiple <tool_call> blocks inside <tool_calls> in one turn.\n"
        "- Put every parameter inside <parameters> using the exact parameter names from the schema, "
        "wrapping multi-line text, quotes, XML/HTML, or code in <![CDATA[...]]>."
    )


def format_assistant_tool_calls_xml(tool_calls: list[dict[str, Any]], text: str = "") -> str:
    """Serialize OpenAI assistant `tool_calls` back into XML+CDATA for conversation continuity."""
    parts: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or tc.get("name") or "").strip()
        if not name:
            continue
        raw_args = fn.get("arguments") if fn else tc.get("arguments")
        if isinstance(raw_args, dict):
            args_dict = raw_args
        elif isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                args_dict = parsed if isinstance(parsed, dict) else {}
            except Exception:
                args_dict = {}
        else:
            args_dict = {}

        param_tags: list[str] = []
        for k, v in args_dict.items():
            val_str = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            safe_val = val_str.replace("]]>", "]]]]><![CDATA[>")
            param_tags.append(f"<{k}><![CDATA[{safe_val}]]></{k}>")
        parts.append(
            f"<tool_call><tool_name>{name}</tool_name>"
            f"<parameters>{''.join(param_tags)}</parameters></tool_call>"
        )

    xml_str = f"<tool_calls>{''.join(parts)}</tool_calls>" if parts else ""
    clean_text = text.strip()
    if clean_text and xml_str:
        return f"{clean_text}\n{xml_str}"
    return xml_str or clean_text


def format_tool_result_block(
    tool_call_id: str | None,
    name: str | None,
    content: str,
) -> str:
    """Serialize an OpenAI `role="tool"` result into a clear prompt block."""
    attrs: list[str] = []
    if name:
        attrs.append(f'name="{name}"')
    if tool_call_id:
        attrs.append(f'id="{tool_call_id}"')
    attr_str = (" " + " ".join(attrs)) if attrs else ""
    return f"<tool_result{attr_str}>\n{content}\n</tool_result>"


def _mask_cdata(text: str) -> tuple[str, dict[str, tuple[str, bool]]]:
    """Replace `<![CDATA[...]]>` spans with tokens so XML/fence regexes never corrupt payloads."""
    mapping: dict[str, tuple[str, bool]] = {}

    def _repl(match: re.Match[str]) -> str:
        token = f"__GEMINI_CDATA_{len(mapping)}__"
        mapping[token] = (match.group(1), True)
        return token

    return _CDATA_RE.sub(_repl, text), mapping


def _restore_masked(raw: str, mapping: dict[str, tuple[str, bool]]) -> tuple[str, bool]:
    if not mapping:
        return raw, False
    had_cdata = False
    out = raw
    for token, (payload, _) in mapping.items():
        if token in out:
            had_cdata = True
            out = out.replace(token, payload)
    return out, had_cdata


def _xml_tag_value(text: str, tag: str, mapping: dict[str, tuple[str, bool]]) -> tuple[str, bool]:
    match = re.search(rf"(?is)<{tag}\b[^>]*>(.*?)</{tag}>", text)
    if not match:
        return "", False
    inner = match.group(1)
    restored, had_cdata = _restore_masked(inner, mapping)
    if had_cdata and re.fullmatch(r"\s*(?:__GEMINI_CDATA_\d+__\s*)+", inner):
        # Preserve exact payload (including indentation/newlines) when wrapped in CDATA.
        stripped = inner.strip()
        exact, _ = _restore_masked(stripped, mapping)
        return exact, True
    return html.unescape(restored).strip(), had_cdata


def _coerce_param_value(
    raw: str,
    had_cdata: bool,
    expected_type: str = "",
) -> Any:
    if expected_type == "string":
        return raw
    stripped = raw.strip()
    if not stripped:
        return raw
    if not had_cdata or expected_type in ("integer", "number", "boolean", "array", "object"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (dict, list, bool, int, float)) or parsed is None:
                return parsed
        except Exception:
            pass
    elif expected_type == "" and stripped[0] in "{[":
        # Structured objects/arrays wrapped in CDATA still deserialize cleanly if valid JSON.
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (dict, list)):
                return parsed
        except Exception:
            pass
    return raw


def _parse_params_block(
    raw_params: str,
    mapping: dict[str, tuple[str, bool]],
    schema_types: dict[str, str],
) -> dict[str, Any]:
    restored, _ = _restore_masked(raw_params, mapping)
    stripped = restored.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    args: dict[str, Any] = {}
    for m in _XML_PARAM_RE.finditer(raw_params):
        key = m.group(1)
        val_raw = m.group(2)
        val_restored, had_cdata = _restore_masked(val_raw, mapping)
        if had_cdata and re.fullmatch(r"\s*(?:__GEMINI_CDATA_\d+__\s*)+", val_raw):
            val_clean, _ = _restore_masked(val_raw.strip(), mapping)
        else:
            val_clean = html.unescape(val_restored).strip()
        args[key] = _coerce_param_value(
            val_clean,
            had_cdata=had_cdata,
            expected_type=schema_types.get(key, ""),
        )
    return args


def parse_tool_calls(
    text: str,
    allowed_names: set[str] | None = None,
    param_schemas: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Parse XML+CDATA (or JSON-in-parameters) tool calls into OpenAI `tool_calls` format."""
    if not text:
        return []

    masked, mapping = _mask_cdata(text)
    matches = _TOOL_BLOCK_RE.findall(masked)
    if not matches:
        return []

    calls: list[dict[str, Any]] = []
    for match in matches:
        block = next((part for part in match if part), "")
        if not block:
            continue
        name, _ = _xml_tag_value(block, "tool_name", mapping)
        if not name:
            name, _ = _xml_tag_value(block, "name", mapping)
        if not name:
            name, _ = _xml_tag_value(block, "function", mapping)
        name = name.strip()
        if not name:
            continue
        if allowed_names and name not in allowed_names:
            continue

        params_match = re.search(
            r"(?is)<(?:parameters|input|arguments)\b[^>]*>(.*?)</(?:parameters|input|arguments)>",
            block,
        )
        raw_params = params_match.group(1) if params_match else "{}"
        schema_types = (param_schemas or {}).get(name, {})
        args = _parse_params_block(raw_params, mapping, schema_types)
        calls.append(
            {
                "id": f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            }
        )
    return calls


def strip_tool_markup(text: str) -> str:
    """Remove tool-call XML blocks (and any wrapping XML fence) while keeping CDATA intact."""
    if not text:
        return ""
    masked, mapping = _mask_cdata(text)
    stripped = _STRIP_MARKUP_RE.sub("", masked)
    restored, _ = _restore_masked(stripped, mapping)
    return restored.strip()


def _pending_trigger_prefix_index(text: str) -> int | None:
    """If `text` ends with an incomplete prefix of a tool-call tag or ```xml fence, return its start."""
    last_lt = text.rfind("<")
    if last_lt != -1:
        tail = text[last_lt:]
        if len(tail) <= 16:
            low = tail.lower()
            if any(p.startswith(low) for p in _TRIGGER_PREFIXES):
                return last_lt

    last_fence = text.rfind("```")
    if last_fence != -1:
        tail = text[last_fence:]
        if len(tail) <= 48 and re.fullmatch(r"(?is)```[a-zA-Z0-9_-]*\s*(?:\n\s*<?[a-z_]*)?", tail):
            return last_fence

    return None


class ToolCallStreamFilter:
    """Hold back streaming text once `<tool_call>` markup (or a partial prefix) begins."""

    def __init__(
        self,
        allowed_names: set[str] | None = None,
        param_schemas: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.allowed_names = allowed_names
        self.param_schemas = param_schemas
        self.full_text = ""
        self.emitted_len = 0
        self.buffering = False

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        self.full_text += delta
        if self.buffering:
            return ""

        match = _TRIGGER_START_RE.search(self.full_text)
        if match:
            safe_end = max(self.emitted_len, match.start())
            out = self.full_text[self.emitted_len : safe_end]
            self.emitted_len = safe_end
            self.buffering = True
            return out

        pending = _pending_trigger_prefix_index(self.full_text)
        safe_end = pending if pending is not None else len(self.full_text)
        if safe_end <= self.emitted_len:
            return ""
        out = self.full_text[self.emitted_len : safe_end]
        self.emitted_len = safe_end
        return out

    def finish(self) -> tuple[str, list[dict[str, Any]]]:
        """Return `(remaining_visible_text, parsed_tool_calls)` at stream completion."""
        calls = parse_tool_calls(
            self.full_text,
            allowed_names=self.allowed_names,
            param_schemas=self.param_schemas,
        )
        if not calls:
            rem = self.full_text[self.emitted_len :]
            self.emitted_len = len(self.full_text)
            return rem, []

        visible = strip_tool_markup(self.full_text)
        rem = visible[self.emitted_len :] if len(visible) > self.emitted_len else ""
        self.emitted_len = len(self.full_text)
        return rem, calls

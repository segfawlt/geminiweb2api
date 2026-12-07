"""Gemini Web wire protocol, model discovery, request builders, and stream parser."""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any

_AUTO_NAMES = frozenset({"auto", "tự động", "tu dong", "tu-dong"})
_MODEL_SPEC_RE = re.compile(r"^(?:u(?P<account>\d+)/)?(?P<model>[^:]+?)(?::(?P<mode>[^:]+))?$")


def _slugify(text: str) -> str:
    """Normalize a model display name into a predictable ASCII slug."""
    low = text.strip().lower()
    if low in _AUTO_NAMES:
        return "auto"
    ascii_text = unicodedata.normalize("NFKD", low).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug or low


def _nested(data: Any, path: list[int], default: Any = None) -> Any:
    cur = data
    for idx in path:
        if isinstance(cur, list) and -len(cur) <= idx < len(cur):
            cur = cur[idx]
        else:
            return default
    return cur


@dataclass(frozen=True)
class ModelInfo:
    """A model discovered from Gemini Web's GET_USER_STATUS (otAQ7b) RPC."""

    model_id: str
    display_name: str
    description: str
    model_number: int
    capacity: int

    @property
    def slug(self) -> str:
        return _slugify(self.display_name)


@dataclass(frozen=True)
class StreamChunk:
    """Incremental delta emitted by StreamGenerate."""

    thoughts_delta: str = ""
    text_delta: str = ""
    cid: str | None = None
    rid: str | None = None
    rcid: str | None = None
    context: str | None = None


def app_url(account: int) -> str:
    return f"https://gemini.google.com/u/{account}/app"


def batchexecute_url(account: int) -> str:
    return f"https://gemini.google.com/u/{account}/_/BardChatUi/data/batchexecute"


def stream_generate_url(account: int) -> str:
    return (
        f"https://gemini.google.com/u/{account}/_/BardChatUi/data/"
        "assistant.lamda.BardFrontendService/StreamGenerate"
    )


def extract_access_token(html: str, final_url: str = "") -> str:
    """Extract the SNlM0e anti-XSRF token from the Gemini app page."""
    if "accounts.google.com" in final_url:
        raise RuntimeError("Not signed in: redirected to accounts.google.com.")
    match = re.search(r'"SNlM0e":"([^"]*)"', html)
    if not match or not match.group(1):
        raise RuntimeError("SNlM0e access token not found on Gemini app page.")
    return match.group(1)


def extract_masked_email(html: str) -> str | None:
    """Return a masked email hint (e.g. 'gi***@gmail.com') from page HTML if present."""
    match = re.search(r'"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"', html)
    if not match:
        return None
    user, domain = match.group(1).split("@", 1)
    prefix = user[:2] if len(user) >= 2 else user[:1]
    return f"{prefix}***@{domain}"


def extract_wrb_frames(raw_text: str) -> list[list[Any]]:
    """Extract all `[["wrb.fr", ...]]` JSON payloads from a Gemini RPC response."""
    decoder = json.JSONDecoder()
    frames: list[list[Any]] = []
    pos = 0
    marker = '[["wrb.fr"'
    while True:
        idx = raw_text.find(marker, pos)
        if idx < 0:
            break
        try:
            payload, end = decoder.raw_decode(raw_text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        pos = end
        if isinstance(payload, list):
            frames.append(payload)
    return frames


def parse_models_from_status(raw_text: str) -> list[ModelInfo]:
    """Parse available models from an `otAQ7b` (GET_USER_STATUS) batchexecute response."""
    models: list[ModelInfo] = []
    for payload in extract_wrb_frames(raw_text):
        for part in payload:
            if not (isinstance(part, list) and len(part) >= 3):
                continue
            if part[1] != "otAQ7b" or not isinstance(part[2], str):
                continue
            try:
                body = json.loads(part[2])
            except json.JSONDecodeError:
                continue
            models_list = _nested(body, [15])
            if not isinstance(models_list, list):
                continue
            for m in models_list:
                if not (isinstance(m, list) and len(m) >= 3):
                    continue
                model_id = str(m[0]) if m[0] else ""
                display_name = str(m[1]) if m[1] else ""
                description = str(m[2]) if m[2] else display_name
                if not model_id or not display_name:
                    continue
                capacity = m[4] if len(m) > 4 and isinstance(m[4], int) else 1
                model_number = m[17] if len(m) > 17 and isinstance(m[17], int) else 1
                models.append(
                    ModelInfo(
                        model_id=model_id,
                        display_name=display_name,
                        description=description,
                        model_number=model_number,
                        capacity=capacity,
                    )
                )
            if models:
                return models
    return models


def resolve_model(models: list[ModelInfo], query: str) -> ModelInfo:
    """Resolve a user model name/slug/id strictly against discovered account models.

    Raises ValueError on unknown models rather than silently falling back.
    """
    if not models:
        raise ValueError("No models were discovered for this account.")

    q = query.strip().lower()
    if not q:
        raise ValueError(
            "Model name cannot be empty. Available models: "
            + ", ".join(f"{m.slug} ({m.display_name})" for m in models)
        )

    # 1. Exact model_id
    for m in models:
        if m.model_id.lower() == q:
            return m

    # 2. Exact display_name
    for m in models:
        if m.display_name.lower() == q:
            return m

    # 3. Exact slug (also handles "auto" -> "Tự động")
    q_slug = _slugify(q)
    for m in models:
        if m.slug == q or m.slug == q_slug:
            return m

    # 4. Exact description or slugified description (e.g. "4-neon" -> Neon, "4-carbon" -> Carbon)
    for m in models:
        desc_low = m.description.lower()
        if desc_low == q or _slugify(m.description) == q_slug:
            return m

    # 5. Prefix-stripped unique match (e.g. "hydrogen" -> "4-hydrogen")
    matches = [
        m
        for m in models
        if m.slug.removeprefix("4-") == q_slug or _slugify(m.description).removeprefix("4-") == q_slug
    ]
    if len(matches) == 1:
        return matches[0]

    available = ", ".join(f"{m.slug} ({m.display_name})" for m in models)
    raise ValueError(f"Unknown model '{query}'. Available models for this account: {available}")


def parse_model_spec(
    spec: str,
    default_account: int,
    default_mode: str = "chat",
) -> tuple[int, str, str]:
    """Parse `[u<N>/]<model>[:<chat|tasks>]` into `(account_index, model_name, mode)`."""
    raw = spec.strip()
    match = _MODEL_SPEC_RE.match(raw)
    if not match:
        raise ValueError(f"Invalid model specifier: '{spec}'")

    acct_str = match.group("account")
    model_name = match.group("model").strip()
    mode = (match.group("mode") or default_mode).strip().lower()
    if mode not in ("chat", "tasks"):
        raise ValueError(f"Unsupported mode '{mode}' in '{spec}'. Expected 'chat' or 'tasks'.")

    account = int(acct_str) if acct_str is not None else default_account
    return account, model_name, mode


def build_generate_request(
    prompt: str,
    model: ModelInfo,
    mode: str = "chat",
    extended_thinking: bool = False,
    cid: str = "",
    rid: str = "",
    rcid: str = "",
    context: str = "",
    temporary: bool = False,
    lang: str = "en",
) -> tuple[dict[str, str], str]:
    """Build Gemini Web StreamGenerate headers and serialized `inner` payload."""
    if mode not in ("chat", "tasks"):
        raise ValueError(f"Unsupported mode '{mode}'. Expected 'chat' or 'tasks'.")

    uid = str(uuid.uuid4()).upper()
    # Tasks mode does not expose a separate reasoning-effort toggle.
    thinking_int = 1 if mode == "tasks" else (2 if extended_thinking else 1)

    inner: list[Any] = [None] * 85
    inner[0] = [prompt]
    inner[1] = [lang]
    inner[2] = [cid, rid, rcid, None, None, None, None, None, None, context]
    inner[6] = [1]
    inner[10] = 1
    inner[11] = 0
    inner[17] = [[0]]
    inner[18] = 0
    inner[27] = 1
    inner[30] = [4]
    inner[41] = [1]
    if temporary:
        inner[45] = 1
    if mode == "tasks":
        inner[49] = 40
    inner[53] = 0
    inner[59] = uid
    inner[61] = []
    inner[68] = 1
    inner[79] = model.model_number
    inner[80] = thinking_int
    if mode == "tasks":
        inner[83] = 1

    model_header = [
        1,
        None,
        None,
        None,
        model.model_id,
        None,
        None,
        0,
        [4, 5, 6, 8],
        None,
        None,
        model.capacity,
        None,
        None,
        model.model_number,
        thinking_int,
        uid,
    ]

    headers = {
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        "Origin": "https://gemini.google.com",
        "X-Same-Domain": "1",
        "x-goog-ext-525001261-jspb": json.dumps(model_header, separators=(",", ":")),
        "x-goog-ext-525005358-jspb": f'["{uid}",1]',
        "x-goog-ext-73010989-jspb": "[0]",
        "x-goog-ext-73010990-jspb": "[0,0,0]",
    }

    return headers, json.dumps(inner, separators=(",", ":"), ensure_ascii=False)


def _compute_delta(prev: str, curr: str) -> tuple[str, str]:
    if not curr or curr == prev:
        return "", prev
    if curr.startswith(prev):
        return curr[len(prev) :], curr
    if prev.startswith(curr):
        return "", prev
    i = 0
    limit = min(len(prev), len(curr))
    while i < limit and prev[i] == curr[i]:
        i += 1
    return curr[i:], curr


class IncrementalStreamParser:
    """Stateful parser turning chunked StreamGenerate text into incremental deltas."""

    _MARKER = '[["wrb.fr"'

    def __init__(self) -> None:
        self._buf = ""
        self._last_thoughts = ""
        self._last_text = ""
        self._last_cid: str | None = None
        self._last_rid: str | None = None
        self._last_rcid: str | None = None
        self._last_context: str | None = None
        self._decoder = json.JSONDecoder()

    def feed(self, chunk: str) -> list[StreamChunk]:
        if not chunk:
            return []
        self._buf += chunk
        emitted: list[StreamChunk] = []
        pos = 0

        while True:
            idx = self._buf.find(self._MARKER, pos)
            if idx < 0:
                # Keep trailing partial marker bytes in case `[["wrb.fr"` straddles chunks.
                tail_keep = len(self._MARKER) - 1
                if len(self._buf) - pos > tail_keep:
                    self._buf = self._buf[len(self._buf) - tail_keep :]
                else:
                    self._buf = self._buf[pos:]
                return emitted

            try:
                payload, end = self._decoder.raw_decode(self._buf, idx)
            except json.JSONDecodeError:
                self._buf = self._buf[idx:]
                return emitted

            pos = end
            if not isinstance(payload, list):
                continue

            for part in payload:
                if not (isinstance(part, list) and len(part) >= 3 and isinstance(part[2], str)):
                    continue
                try:
                    body = json.loads(part[2])
                except json.JSONDecodeError:
                    continue

                meta = _nested(body, [1])
                cid = meta[0] if isinstance(meta, list) and len(meta) > 0 and meta[0] else None
                rid = meta[1] if isinstance(meta, list) and len(meta) > 1 and meta[1] else None
                ctx_raw = _nested(body, [25])
                context = ctx_raw if isinstance(ctx_raw, str) and ctx_raw else None

                rcid: str | None = None
                thoughts_delta = ""
                text_delta = ""

                candidates = _nested(body, [4])
                if isinstance(candidates, list) and candidates:
                    cand = candidates[0]
                    rcid = cand[0] if isinstance(cand, list) and len(cand) > 0 and cand[0] else None
                    text_val = _nested(cand, [1, 0])
                    thoughts_val = _nested(cand, [37, 0, 0])

                    if isinstance(thoughts_val, str):
                        thoughts_delta, self._last_thoughts = _compute_delta(
                            self._last_thoughts, thoughts_val
                        )
                    if isinstance(text_val, str):
                        text_delta, self._last_text = _compute_delta(self._last_text, text_val)

                meta_changed = (
                    (cid is not None and cid != self._last_cid)
                    or (rid is not None and rid != self._last_rid)
                    or (rcid is not None and rcid != self._last_rcid)
                    or (context is not None and context != self._last_context)
                )
                if cid is not None:
                    self._last_cid = cid
                if rid is not None:
                    self._last_rid = rid
                if rcid is not None:
                    self._last_rcid = rcid
                if context is not None:
                    self._last_context = context

                if thoughts_delta or text_delta or meta_changed:
                    emitted.append(
                        StreamChunk(
                            thoughts_delta=thoughts_delta,
                            text_delta=text_delta,
                            cid=cid,
                            rid=rid,
                            rcid=rcid,
                            context=context,
                        )
                    )

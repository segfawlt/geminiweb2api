"""Multi-turn session continuity (named sessions + OpenAI prefix matching)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SESSIONS_FILE = Path.home() / ".config" / "geminiweb2api" / "sessions.json"


def _default_sessions_path() -> Path:
    override = os.getenv("GEMINI_SESSIONS_FILE", "").strip()
    return Path(override).expanduser() if override else DEFAULT_SESSIONS_FILE


@dataclass
class SessionState:
    """Server-side conversation pointer pinned to a specific account and cookie source."""

    entry_id: str
    account: int
    cookies_file: str | None
    cookies_db: str | None
    cid: str
    rid: str
    rcid: str
    context: str = ""
    temporary: bool = True
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "account": self.account,
            "cookies_file": self.cookies_file,
            "cookies_db": self.cookies_db,
            "cid": self.cid,
            "rid": self.rid,
            "rcid": self.rcid,
            "context": self.context,
            "temporary": self.temporary,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionState:
        return cls(
            entry_id=str(data["entry_id"]),
            account=int(data["account"]),
            cookies_file=data.get("cookies_file") or None,
            cookies_db=data.get("cookies_db") or None,
            cid=str(data.get("cid") or ""),
            rid=str(data.get("rid") or ""),
            rcid=str(data.get("rcid") or ""),
            context=str(data.get("context") or ""),
            temporary=bool(data.get("temporary", True)),
            updated_at=float(data.get("updated_at") or 0.0),
        )


def normalize_messages(messages: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Normalize (role, content) pairs for deterministic prefix hashing."""
    return [(role.strip().lower(), content.strip()) for role, content in messages]


def hash_message_list(messages: list[tuple[str, str]]) -> str:
    """Compute a SHA-256 hash of a normalized OpenAI message history."""
    norm = normalize_messages(messages)
    raw = json.dumps(norm, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SessionStore:
    """Tracks explicit named sessions and automatic OpenAI prefix-matched threads."""

    def __init__(
        self,
        named: dict[str, SessionState] | None = None,
        path: Path | None = None,
        max_prefixes: int = 500,
    ) -> None:
        self.named: dict[str, SessionState] = named or {}
        self.prefixes: OrderedDict[str, SessionState] = OrderedDict()
        self.path = path or _default_sessions_path()
        self.max_prefixes = max_prefixes

    @classmethod
    def load(cls, path: Path | None = None) -> SessionStore:
        target = path or _default_sessions_path()
        named: dict[str, SessionState] = {}
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                raw_named = data.get("named") or {}
                for k, v in raw_named.items():
                    if isinstance(v, dict) and v.get("cid"):
                        named[str(k)] = SessionState.from_dict(v)
            except Exception:
                named = {}
        return cls(named=named, path=target)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"named": {k: v.to_dict() for k, v in self.named.items()}}
        self.path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.path.chmod(0o600)

    def get_named(self, session_id: str) -> SessionState | None:
        return self.named.get(session_id)

    def put_named(self, session_id: str, state: SessionState) -> None:
        state.updated_at = state.updated_at or time.time()
        self.named[session_id] = state
        self.save()

    def delete_named(self, session_id: str) -> bool:
        if session_id in self.named:
            del self.named[session_id]
            self.save()
            return True
        return False

    def clear_all(self) -> None:
        self.named.clear()
        self.prefixes.clear()
        self.save()

    def match_prefix_index(self, messages: list[tuple[str, str]]) -> tuple[SessionState, int] | None:
        """Match leading prior turns against `self.prefixes`, allowing trailing `user`/`tool` turns."""
        norm = normalize_messages(messages)
        if len(norm) < 2:
            return None
        split_idx = len(norm)
        while split_idx > 0 and norm[split_idx - 1][0] in ("user", "tool"):
            split_idx -= 1
        if split_idx <= 0 or split_idx >= len(norm):
            return None
        prefix_key = hash_message_list(norm[:split_idx])
        state = self.prefixes.get(prefix_key)
        if state is None:
            return None
        self.prefixes.move_to_end(prefix_key)
        return state, split_idx

    def match_prefix(self, messages: list[tuple[str, str]]) -> tuple[SessionState, str] | None:
        """Match `messages[:-1]` against prior completions and return `(state, new_user_msg)`."""
        norm = normalize_messages(messages)
        if len(norm) < 2 or norm[-1][0] != "user":
            return None
        prefix_key = hash_message_list(norm[:-1])
        state = self.prefixes.get(prefix_key)
        if state is None:
            return None
        self.prefixes.move_to_end(prefix_key)
        return state, norm[-1][1]

    def record_prefix(
        self,
        messages: list[tuple[str, str]],
        assistant_reply: str,
        state: SessionState,
    ) -> str:
        """Store `messages + [(assistant, reply)]` -> `state` for next-turn prefix matching."""
        norm = normalize_messages(messages)
        full = norm + [("assistant", assistant_reply.strip())]
        key = hash_message_list(full)
        state.updated_at = state.updated_at or time.time()
        self.prefixes[key] = state
        self.prefixes.move_to_end(key)
        while len(self.prefixes) > self.max_prefixes:
            self.prefixes.popitem(last=False)
        return key

"""Persistent multi-account pool and routing for geminiweb2api."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

DEFAULT_POOL_FILE = Path.home() / ".config" / "geminiweb2api" / "pool.json"
VALID_STRATEGIES = ("single", "round_robin")


def _default_pool_path() -> Path:
    override = os.getenv("GEMINI_POOL_FILE", "").strip()
    return Path(override).expanduser() if override else DEFAULT_POOL_FILE


def _slug_label(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")


@dataclass
class PoolEntry:
    """A configured Google account slot (by /u/<N> index and optional cookie source)."""

    id: str
    account: int
    cookies_file: str | None = None
    cookies_db: str | None = None
    enabled: bool = True
    label: str = ""
    email: str = ""
    models: list[str] = field(default_factory=list)
    browser_profile: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account": self.account,
            "cookies_file": self.cookies_file,
            "cookies_db": self.cookies_db,
            "enabled": self.enabled,
            "label": self.label,
            "email": self.email,
            "models": list(self.models),
            "browser_profile": self.browser_profile,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PoolEntry:
        return cls(
            id=str(data["id"]),
            account=int(data["account"]),
            cookies_file=data.get("cookies_file") or None,
            cookies_db=data.get("cookies_db") or None,
            enabled=bool(data.get("enabled", True)),
            label=str(data.get("label") or ""),
            email=str(data.get("email") or ""),
            models=[str(m) for m in (data.get("models") or []) if m],
            browser_profile=data.get("browser_profile") or None,
        )


class AccountPool:
    """Manages active account selection and round-robin pool rotation."""

    def __init__(
        self,
        entries: list[PoolEntry],
        active_id: str,
        strategy: Literal["single", "round_robin"] = "single",
        config_path: Path | None = None,
        temporary_chat: bool = True,
        temporary_tasks: bool = True,
    ) -> None:
        if not entries:
            raise ValueError("AccountPool requires at least one entry.")
        if strategy not in VALID_STRATEGIES:
            raise ValueError(f"Unsupported strategy '{strategy}'. Expected one of {VALID_STRATEGIES}.")
        self.entries = entries
        self.active_id = active_id
        self.strategy: Literal["single", "round_robin"] = strategy
        self.config_path = config_path or _default_pool_path()
        self.temporary_chat = bool(temporary_chat)
        self.temporary_tasks = bool(temporary_tasks)
        self._rr_index = 0

    @classmethod
    def load(
        cls,
        default_account: int = 4,
        config_path: Path | None = None,
    ) -> AccountPool:
        path = config_path or _default_pool_path()
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_entries = data.get("entries") or []
            entries = [PoolEntry.from_dict(item) for item in raw_entries]
            if entries:
                active_id = str(data.get("active_id") or entries[0].id)
                if not any(e.id == active_id for e in entries):
                    active_id = entries[0].id
                strategy = data.get("strategy", "single")
                if strategy not in VALID_STRATEGIES:
                    strategy = "single"
                return cls(
                    entries=entries,
                    active_id=active_id,
                    strategy=strategy,
                    config_path=path,
                    temporary_chat=bool(data.get("temporary_chat", True)),
                    temporary_tasks=bool(data.get("temporary_tasks", True)),
                )

        default_id = f"u{default_account}"
        return cls(
            entries=[PoolEntry(id=default_id, account=default_account)],
            active_id=default_id,
            strategy="single",
            config_path=path,
        )

    def save(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_id": self.active_id,
            "strategy": self.strategy,
            "temporary_chat": self.temporary_chat,
            "temporary_tasks": self.temporary_tasks,
            "entries": [e.to_dict() for e in self.entries],
        }
        self.config_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self.config_path.chmod(0o600)

    def get_entry(self, entry_id: str) -> PoolEntry | None:
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        return None

    def active_entry(self) -> PoolEntry:
        found = self.get_entry(self.active_id)
        if found is not None:
            return found
        enabled = self.enabled_entries()
        return enabled[0] if enabled else self.entries[0]

    def enabled_entries(self) -> list[PoolEntry]:
        return [e for e in self.entries if e.enabled]

    def select(self, override_account: int | None = None) -> PoolEntry:
        if override_account is not None:
            default_src = [
                e
                for e in self.entries
                if e.account == override_account and e.cookies_file is None and e.cookies_db is None
            ]
            if default_src:
                return default_src[0]
            any_match = [e for e in self.entries if e.account == override_account]
            if any_match:
                return any_match[0]
            return PoolEntry(id=f"u{override_account}", account=override_account)

        if self.strategy == "round_robin":
            enabled = self.enabled_entries()
            if enabled:
                chosen = enabled[self._rr_index % len(enabled)]
                self._rr_index = (self._rr_index + 1) % len(enabled)
                return chosen

        return self.active_entry()

    def set_active(self, entry_id: str) -> PoolEntry:
        found = self.get_entry(entry_id)
        if found is None:
            raise KeyError(f"Pool entry '{entry_id}' not found.")
        self.active_id = found.id
        return found

    def set_strategy(self, strategy: str) -> Literal["single", "round_robin"]:
        if strategy not in VALID_STRATEGIES:
            raise ValueError(f"Unsupported strategy '{strategy}'. Expected 'single' or 'round_robin'.")
        self.strategy = strategy  # type: ignore[assignment]
        return self.strategy

    def set_temporary(
        self,
        chat: bool | None = None,
        tasks: bool | None = None,
    ) -> tuple[bool, bool]:
        if chat is not None:
            self.temporary_chat = bool(chat)
        if tasks is not None:
            self.temporary_tasks = bool(tasks)
        return self.temporary_chat, self.temporary_tasks

    def temporary_for_mode(self, mode: str) -> bool:
        env = os.getenv("GEMINI_TEMPORARY_CHAT", "").strip().lower()
        if env:
            return env in ("1", "true", "yes", "on")
        return self.temporary_tasks if mode == "tasks" else self.temporary_chat

    def _make_entry_id(self, account: int, label: str) -> str:
        slug = _slug_label(label)
        base = f"{slug}-u{account}" if slug else f"u{account}"
        if self.get_entry(base) is None:
            return base
        idx = 2
        while self.get_entry(f"{base}-{idx}") is not None:
            idx += 1
        return f"{base}-{idx}"

    def add_entry(
        self,
        account: int,
        cookies_file: str | None = None,
        cookies_db: str | None = None,
        label: str = "",
        entry_id: str | None = None,
        enabled: bool = True,
        email: str = "",
        models: list[str] | None = None,
        browser_profile: str | None = None,
    ) -> PoolEntry:
        c_file = cookies_file.strip() if isinstance(cookies_file, str) and cookies_file.strip() else None
        c_db = cookies_db.strip() if isinstance(cookies_db, str) and cookies_db.strip() else None
        c_prof = (
            browser_profile.strip()
            if isinstance(browser_profile, str) and browser_profile.strip()
            else None
        )
        clean_label = label.strip()
        clean_email = email.strip()
        clean_models = [str(m) for m in (models or []) if m]

        if entry_id:
            existing = self.get_entry(entry_id)
            if existing is not None:
                existing.account = account
                existing.cookies_file = c_file
                existing.cookies_db = c_db
                existing.label = clean_label
                existing.enabled = enabled
                if clean_email:
                    existing.email = clean_email
                if models is not None:
                    existing.models = clean_models
                if c_prof is not None:
                    existing.browser_profile = c_prof
                return existing
            new_id = entry_id
        else:
            new_id = self._make_entry_id(account, clean_label)

        entry = PoolEntry(
            id=new_id,
            account=account,
            cookies_file=c_file,
            cookies_db=c_db,
            enabled=enabled,
            label=clean_label,
            email=clean_email,
            models=clean_models,
            browser_profile=c_prof,
        )
        self.entries.append(entry)
        return entry

    def toggle_entry(self, entry_id: str) -> PoolEntry:
        found = self.get_entry(entry_id)
        if found is None:
            raise KeyError(f"Pool entry '{entry_id}' not found.")
        found.enabled = not found.enabled
        return found

    def remove_entry(self, entry_id: str) -> bool:
        if len(self.entries) <= 1:
            raise ValueError("Cannot remove the last remaining pool entry.")
        for i, entry in enumerate(self.entries):
            if entry.id == entry_id:
                del self.entries[i]
                if self.active_id == entry_id:
                    enabled = self.enabled_entries()
                    self.active_id = (enabled[0] if enabled else self.entries[0]).id
                return True
        raise KeyError(f"Pool entry '{entry_id}' not found.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_id": self.active_id,
            "strategy": self.strategy,
            "temporary_chat": self.temporary_chat,
            "temporary_tasks": self.temporary_tasks,
            "entries": [e.to_dict() for e in self.entries],
        }

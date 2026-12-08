"""In-memory live request tracking, stall detection, and cancellation for geminiweb2api."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

RequestState = Literal["running", "done", "error", "cancelled"]


def _preview_prompt(prompt: str, limit: int = 60) -> str:
    collapsed = " ".join(prompt.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


@dataclass
class TrackedRequest:
    """State and live progress metrics for a single server-handled request."""

    id: str
    account_id: str
    account: int
    model: str
    mode: str
    session_id: str
    stream: bool
    prompt_preview: str
    state: RequestState = "running"
    started_at: float = field(default_factory=time.time)
    started_mono: float = field(default_factory=time.monotonic)
    last_activity_mono: float = field(default_factory=time.monotonic)
    finished_mono: float | None = None
    chunks: int = 0
    chars: int = 0
    error: str = ""
    _task: asyncio.Task[Any] | None = field(default=None, repr=False, compare=False)
    _cancelled: bool = field(default=False, repr=False, compare=False)

    def effective_state(
        self,
        now_mono: float | None = None,
        stall_seconds: float = 30.0,
    ) -> str:
        """Return 'stalled' when an active request has exceeded stall_seconds without output."""
        if self.state != "running":
            return self.state
        now = time.monotonic() if now_mono is None else now_mono
        if (now - self.last_activity_mono) >= stall_seconds:
            return "stalled"
        return "running"

    def to_dict(
        self,
        now_mono: float | None = None,
        stall_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Serialize request status and timing fields for API and TUI inspection."""
        now = time.monotonic() if now_mono is None else now_mono
        end = self.finished_mono if self.finished_mono is not None else now
        elapsed_s = round(max(0.0, end - self.started_mono), 2)
        idle_s = (
            round(max(0.0, now - self.last_activity_mono), 2)
            if self.state == "running"
            else 0.0
        )
        return {
            "id": self.id,
            "account_id": self.account_id,
            "account": self.account,
            "model": self.model,
            "mode": self.mode,
            "session_id": self.session_id,
            "stream": self.stream,
            "prompt_preview": self.prompt_preview,
            "state": self.effective_state(now_mono=now, stall_seconds=stall_seconds),
            "elapsed_s": elapsed_s,
            "idle_s": idle_s,
            "chunks": self.chunks,
            "chars": self.chars,
            "error": self.error,
        }


class RequestTracker:
    """Tracks active and recent server requests with stall detection and cancellation."""

    def __init__(self, *, max_history: int = 30, stall_seconds: float = 30.0) -> None:
        self.max_history = max_history
        self.stall_seconds = stall_seconds
        self._active: dict[str, TrackedRequest] = {}
        self._history: deque[TrackedRequest] = deque(maxlen=max_history)
        self._seq = 0

    def is_active(self, req_id: str) -> bool:
        """Return True if req_id is currently active."""
        return req_id in self._active

    def start(
        self,
        *,
        account_id: str,
        account: int,
        model: str,
        mode: str,
        session_id: str = "",
        stream: bool = True,
        prompt: str = "",
    ) -> TrackedRequest:
        """Register and return a new active TrackedRequest."""
        self._seq += 1
        now = time.time()
        mono = time.monotonic()
        req = TrackedRequest(
            id=f"req-{self._seq}",
            account_id=account_id,
            account=account,
            model=model,
            mode=mode,
            session_id=session_id,
            stream=stream,
            prompt_preview=_preview_prompt(prompt),
            started_at=now,
            started_mono=mono,
            last_activity_mono=mono,
        )
        self._active[req.id] = req
        return req

    def attach_task(self, req_id: str, task: asyncio.Task[Any] | None) -> None:
        """Attach an asyncio.Task to an active request, cancelling immediately if pre-cancelled."""
        req = self._active.get(req_id)
        if req is None or task is None:
            return
        req._task = task
        if req._cancelled and not task.done():
            task.cancel()

    def record_activity(self, req_id: str, *, chars: int = 0) -> None:
        """Update chunk count, character count, and last-activity timestamp."""
        req = self._active.get(req_id)
        if req is None:
            return
        req.last_activity_mono = time.monotonic()
        req.chunks += 1
        if chars > 0:
            req.chars += chars

    def finish(
        self,
        req_id: str,
        *,
        state: RequestState = "done",
        error: str = "",
    ) -> TrackedRequest | None:
        """Finalize an active request and move it into bounded history (idempotent)."""
        req = self._active.pop(req_id, None)
        if req is None:
            return None
        req.state = state
        req.finished_mono = time.monotonic()
        if error:
            req.error = error
        req._task = None
        self._history.append(req)
        return req

    def cancel(self, req_id: str, reason: str = "Cancelled by operator") -> bool:
        """Mark an active request cancelled and cancel its underlying asyncio task."""
        req = self._active.get(req_id)
        if req is None:
            return False
        req._cancelled = True
        if reason:
            req.error = reason
        task = req._task
        if task is not None and not task.done():
            task.cancel()
        return True

    def cancel_all(self, *, stalled_only: bool = False) -> list[str]:
        """Cancel all active requests (or only stalled ones) and return their IDs."""
        now = time.monotonic()
        targets: list[str] = []
        for req in list(self._active.values()):
            if stalled_only and req.effective_state(now_mono=now, stall_seconds=self.stall_seconds) != "stalled":
                continue
            reason = "Cancelled stalled request" if stalled_only else "Cancelled by operator"
            if self.cancel(req.id, reason=reason):
                targets.append(req.id)
        return targets

    def clear_history(self) -> int:
        """Clear finished request history and return the number of cleared entries."""
        count = len(self._history)
        self._history.clear()
        return count

    def list_requests(self) -> list[TrackedRequest]:
        """Return active requests (oldest first) followed by recent history (newest first)."""
        return list(self._active.values()) + list(reversed(self._history))

    def summary(self, now_mono: float | None = None) -> dict[str, int]:
        """Return counts grouped by effective state across active and history entries."""
        now = time.monotonic() if now_mono is None else now_mono
        counts = {
            "active": len(self._active),
            "running": 0,
            "stalled": 0,
            "done": 0,
            "error": 0,
            "cancelled": 0,
        }
        for req in self._active.values():
            eff = req.effective_state(now_mono=now, stall_seconds=self.stall_seconds)
            if eff in counts:
                counts[eff] += 1
        for req in self._history:
            if req.state in counts:
                counts[req.state] += 1
        return counts

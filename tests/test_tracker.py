"""Unit and FastAPI integration tests for RequestTracker and /v1/requests endpoints."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from geminiweb2api.pool import AccountPool
from geminiweb2api.protocol import ModelInfo, StreamChunk
from geminiweb2api.server import create_app
from geminiweb2api.sessions import SessionStore
from geminiweb2api.tracker import RequestTracker


def test_request_tracker_lifecycle_stalls_and_history() -> None:
    tracker = RequestTracker(max_history=2, stall_seconds=10.0)

    r1 = tracker.start(
        account_id="u0",
        account=0,
        model="carbon:chat",
        mode="chat",
        session_id="s1",
        stream=True,
        prompt="  Hello   world \n test  ",
    )
    assert r1.id == "req-1"
    assert r1.prompt_preview == "Hello world test"
    assert tracker.is_active(r1.id) is True

    tracker.record_activity(r1.id, chars=12)
    assert r1.chunks == 1
    assert r1.chars == 12
    assert r1.effective_state(now_mono=r1.last_activity_mono + 5.0, stall_seconds=10.0) == "running"
    assert r1.effective_state(now_mono=r1.last_activity_mono + 12.0, stall_seconds=10.0) == "stalled"

    # Simulated stalled check in summary() and cancel_all(stalled_only=True)
    r2 = tracker.start(account_id="u0", account=0, model="neon:tasks", mode="tasks", prompt="Fast")
    r1.last_activity_mono -= 25.0  # r1 looks stalled, r2 stays active
    snap = tracker.summary()
    assert snap == {"active": 2, "running": 1, "stalled": 1, "done": 0, "error": 0, "cancelled": 0}

    stalled_ids = tracker.cancel_all(stalled_only=True)
    assert stalled_ids == [r1.id]
    assert tracker.finish(r1.id, state="cancelled", error=r1.error) is r1
    assert tracker.finish(r1.id, state="done") is None  # idempotent

    # bounded history eviction (max_history=2)
    r3 = tracker.start(account_id="u0", account=0, model="auto:chat", mode="chat", prompt="3")
    tracker.finish(r2.id, state="done")
    tracker.finish(r3.id, state="error", error="upstream 502")

    listed = tracker.list_requests()
    assert [r.id for r in listed] == [r3.id, r2.id]  # r1 evicted, newest first
    assert listed[0].error == "upstream 502"

    assert tracker.clear_history() == 2
    assert tracker.list_requests() == []


def test_attach_task_pre_cancelled_cancels_immediately() -> None:
    async def _run() -> None:
        tracker = RequestTracker()
        r = tracker.start(account_id="u0", account=0, model="carbon:chat", mode="chat")
        assert tracker.cancel(r.id) is True

        gate = asyncio.Event()
        task = asyncio.create_task(gate.wait())
        tracker.attach_task(r.id, task)
        try:
            await task
            raise AssertionError("Expected task to be cancelled")
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())


class FakeTrackerClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.stream_started = threading.Event()
        self.generate_started = threading.Event()
        self.hold_forever = False

    async def ensure_account(self, account: int, **_kwargs: Any) -> Any:
        class _Acct:
            models = [ModelInfo(model_id="m1", display_name="Carbon", description="", model_number=1, capacity=1)]

        return _Acct()

    async def stream(self, prompt: str, mode: str, **_kwargs: Any):
        if self.fail:
            raise RuntimeError("boom stream")
        yield StreamChunk(text_delta="Hello ", cid="c1", rid="r1", rcid="rc1", context="ctx")
        self.stream_started.set()
        if self.hold_forever:
            await asyncio.sleep(30.0)
        yield StreamChunk(text_delta="world", cid="c1", rid="r1", rcid="rc2", context="ctx")

    async def generate(self, prompt: str, mode: str, **_kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("boom generate")
        self.generate_started.set()
        if self.hold_forever:
            await asyncio.sleep(30.0)
        return {"text": "Done reply", "thoughts": "Thinking...", "cid": "c2", "rid": "r2", "rcid": "rc2", "context": ""}


def _make_app(tmp_path: Path, client: FakeTrackerClient, tracker: RequestTracker | None = None):
    return create_app(
        default_account=0,
        pool=AccountPool.load(default_account=0, config_path=tmp_path / "pool.json"),
        client=client,  # type: ignore[arg-type]
        session_store=SessionStore(path=tmp_path / "sessions.json"),
        tracker=tracker,
    )


def test_server_tracks_done_error_and_history_endpoints(tmp_path: Path) -> None:
    fake = FakeTrackerClient()
    tracker = RequestTracker(max_history=10, stall_seconds=30.0)
    app = _make_app(tmp_path, fake, tracker)
    client = TestClient(app)

    r_ok = client.post(
        "/v1/chat/completions",
        json={"model": "carbon", "stream": False, "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert r_ok.status_code == 200

    fake.fail = True
    r_err = client.post(
        "/v1/chat/completions",
        json={"model": "carbon", "stream": False, "messages": [{"role": "user", "content": "Fail"}]},
    )
    assert r_err.status_code == 502

    listing = client.get("/v1/requests").json()
    assert listing["summary"] == {"active": 0, "running": 0, "stalled": 0, "done": 1, "error": 1, "cancelled": 0}
    assert [item["state"] for item in listing["requests"]] == ["error", "done"]
    assert listing["requests"][1]["chars"] == len("Done reply") + len("Thinking...")

    assert client.post("/v1/requests/missing/cancel").status_code == 404
    assert client.delete("/v1/requests/history").json() == {"cleared": 2}
    assert client.get("/v1/requests").json()["requests"] == []


def test_server_cancels_active_stream_and_nonstream_without_persisting(tmp_path: Path) -> None:
    fake = FakeTrackerClient()
    fake.hold_forever = True
    tracker = RequestTracker(max_history=10, stall_seconds=30.0)
    sessions = SessionStore(path=tmp_path / "sessions.json")
    app = create_app(
        default_account=0,
        pool=AccountPool.load(default_account=0, config_path=tmp_path / "pool.json"),
        client=fake,  # type: ignore[arg-type]
        session_store=sessions,
        tracker=tracker,
    )

    with TestClient(app) as client:
        # 1. Cancel active streaming request
        stream_exc: list[BaseException] = []

        def _run_stream() -> None:
            try:
                with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json={
                        "model": "carbon",
                        "stream": True,
                        "session_id": "cancelled-stream",
                        "messages": [{"role": "user", "content": "Hang stream"}],
                    },
                ) as resp:
                    for _line in resp.iter_lines():
                        pass
            except BaseException as exc:  # stream aborts cleanly on cancel
                stream_exc.append(exc)

        t1 = threading.Thread(target=_run_stream, daemon=True)
        t1.start()
        assert fake.stream_started.wait(timeout=3.0)

        active_list = client.get("/v1/requests").json()["requests"]
        assert len(active_list) == 1
        req_id = active_list[0]["id"]
        assert active_list[0]["state"] == "running"

        cancel_resp = client.post(f"/v1/requests/{req_id}/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json() == {"cancelled": True, "id": req_id}

        t1.join(timeout=3.0)
        assert not t1.is_alive()
        assert not tracker.is_active(req_id)
        assert sessions.get_named("cancelled-stream") is None
        hist = client.get("/v1/requests").json()["requests"]
        assert hist[0]["id"] == req_id
        assert hist[0]["state"] == "cancelled"

        # 2. Cancel active non-streaming request
        nonstream_status: list[int] = []

        def _run_generate() -> None:
            resp = client.post(
                "/v1/chat/completions",
                json={
                    "model": "carbon",
                    "stream": False,
                    "session_id": "cancelled-nonstream",
                    "messages": [{"role": "user", "content": "Hang generate"}],
                },
            )
            nonstream_status.append(resp.status_code)

        t2 = threading.Thread(target=_run_generate, daemon=True)
        t2.start()
        assert fake.generate_started.wait(timeout=3.0)

        active2 = [r for r in client.get("/v1/requests").json()["requests"] if r["state"] == "running"]
        assert len(active2) == 1
        req2_id = active2[0]["id"]

        assert client.post(f"/v1/requests/{req2_id}/cancel").status_code == 200
        t2.join(timeout=3.0)
        assert not t2.is_alive()
        assert nonstream_status == [499]
        assert not tracker.is_active(req2_id)
        assert sessions.get_named("cancelled-nonstream") is None

        hist2 = client.get("/v1/requests").json()
        assert hist2["summary"]["cancelled"] == 2
        assert hist2["summary"]["active"] == 0

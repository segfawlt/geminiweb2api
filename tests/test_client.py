"""Tests for GeminiWebClient cookie reload and auth-failure recovery."""

import asyncio

from geminiweb2api import client as client_mod
from geminiweb2api.client import GeminiWebClient
from geminiweb2api.protocol import ModelInfo


class FakeResponse:
    """Minimal HTTP response stub for AsyncSession.get/post."""

    def __init__(self, status_code: int, text: str, url: str = "https://gemini.google.com/u/4/app") -> None:
        self.status_code = status_code
        self.text = text
        self.url = url


class FakeAsyncSession:
    """Fake curl_cffi AsyncSession recording cookie loads, closes, and responses."""

    created: list["FakeAsyncSession"] = []

    def __init__(self, impersonate: str = "chrome") -> None:
        self.impersonate = impersonate
        self.cookies = None
        self.closed = False
        self.index = len(FakeAsyncSession.created)
        FakeAsyncSession.created.append(self)

    async def get(self, url: str, timeout: int = 30, allow_redirects: bool = True) -> FakeResponse:
        if self.index == 0:
            # Stale session returns login/unauthenticated page without SNlM0e
            return FakeResponse(200, "<html>Sign in</html>", url)
        return FakeResponse(200, '{"SNlM0e":"fresh-token"}', url)

    async def post(self, url: str, **kwargs) -> FakeResponse:
        return FakeResponse(200, "unused", url)

    async def close(self) -> None:
        self.closed = True


def test_ensure_account_reloads_cookies_into_fresh_session_on_cached_auth_failure(monkeypatch) -> None:
    FakeAsyncSession.created.clear()
    load_calls = 0

    def fake_load_google_cookies(cookies_file=None, cookies_db=None):
        nonlocal load_calls
        load_calls += 1
        return {"gen": load_calls}

    monkeypatch.setattr(client_mod.creq, "AsyncSession", FakeAsyncSession)
    monkeypatch.setattr(client_mod, "load_google_cookies", fake_load_google_cookies)
    monkeypatch.setattr(
        client_mod,
        "parse_models_from_status",
        lambda _txt: [ModelInfo(model_id="m1", display_name="Carbon", description="", model_number=1, capacity=1)],
    )

    async def _run() -> None:
        c = GeminiWebClient(default_account=4)
        # Seed cached stale session (simulating a long-running server before cookie rotation)
        stale = await c._get_session()
        assert load_calls == 1
        assert stale.cookies == {"gen": 1}

        # ensure_account fails on stale session (no SNlM0e), closes it, reloads cookies, and succeeds
        info = await c.ensure_account(4)
        assert info.access_token == "fresh-token"
        assert stale.closed is True
        assert load_calls == 2
        assert len(FakeAsyncSession.created) == 2
        assert FakeAsyncSession.created[1].cookies == {"gen": 2}
        await c.close()

    asyncio.run(_run())


def test_stream_raises_idle_timeout_on_stalled_response(monkeypatch) -> None:
    import pytest

    attempts = 0

    class HangingStreamResp:
        status_code = 200

        async def aiter_content(self):
            yield b")]}\'\n"
            await asyncio.sleep(5.0)

        async def aclose(self) -> None:
            pass

    class HangingSession:
        async def post(self, _url: str, **_kwargs):
            nonlocal attempts
            attempts += 1
            return HangingStreamResp()

        async def close(self) -> None:
            pass

    async def fake_ensure_account(self, acct: int, **_kwargs):
        return client_mod.AccountSession(
            account=acct,
            access_token="tok",
            models=[ModelInfo(model_id="m1", display_name="Carbon", description="", model_number=1, capacity=1)],
            email_hint="gi***@gmail.com",
            initialized_at=0.0,
        )

    async def fake_get_session(self, **_kwargs):
        return HangingSession()

    monkeypatch.setattr(GeminiWebClient, "ensure_account", fake_ensure_account)
    monkeypatch.setattr(GeminiWebClient, "_get_session", fake_get_session)

    async def _run() -> None:
        c = GeminiWebClient(default_account=0, idle_timeout=0.08)
        with pytest.raises(TimeoutError, match="stalled"):
            async for _chunk in c.stream(prompt="Hi", model="carbon", mode="chat"):
                pass
        assert attempts == 2

    asyncio.run(_run())


def test_stream_retries_once_on_zero_token_stall_and_succeeds(monkeypatch) -> None:
    import json as _json

    attempts = 0

    class RetryStreamResp:
        status_code = 200

        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def aiter_content(self):
            if self.idx == 1:
                yield b")]}\'\n"
                await asyncio.sleep(5.0)
                return
            inner = _json.dumps([None, ["c1", "r1"], None, None, [["rc1", ["OK_RETRY"]]]])
            frame = _json.dumps([["wrb.fr", None, inner]])
            yield (")]}'\n" + frame + "\n").encode("utf-8")

        async def aclose(self) -> None:
            pass

    class RetrySession:
        async def post(self, _url: str, **_kwargs):
            nonlocal attempts
            attempts += 1
            return RetryStreamResp(attempts)

        async def close(self) -> None:
            pass

    async def fake_ensure_account(self, acct: int, **_kwargs):
        return client_mod.AccountSession(
            account=acct,
            access_token="tok",
            models=[ModelInfo(model_id="m1", display_name="Carbon", description="", model_number=1, capacity=1)],
            email_hint="gi***@gmail.com",
            initialized_at=0.0,
        )

    async def fake_get_session(self, **_kwargs):
        return RetrySession()

    monkeypatch.setattr(GeminiWebClient, "ensure_account", fake_ensure_account)
    monkeypatch.setattr(GeminiWebClient, "_get_session", fake_get_session)

    async def _run() -> None:
        c = GeminiWebClient(default_account=0, idle_timeout=0.08)
        chunks = [ch async for ch in c.stream(prompt="Hi", model="carbon", mode="chat")]
        assert attempts == 2
        assert "".join(ch.text_delta for ch in chunks) == "OK_RETRY"

    asyncio.run(_run())


def test_stream_enforces_per_account_concurrency_limit(monkeypatch) -> None:
    import json as _json

    in_flight = 0
    max_in_flight = 0

    class SerialStreamResp:
        status_code = 200

        async def aiter_content(self):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.05)
                inner = _json.dumps([None, ["c1", "r1"], None, None, [["rc1", ["OK"]]]])
                frame = _json.dumps([["wrb.fr", None, inner]])
                yield (")]}'\n" + frame + "\n").encode("utf-8")
            finally:
                in_flight -= 1

        async def aclose(self) -> None:
            pass

    class SerialSession:
        async def post(self, _url: str, **_kwargs):
            return SerialStreamResp()

        async def close(self) -> None:
            pass

    async def fake_ensure_account(self, acct: int, **_kwargs):
        return client_mod.AccountSession(
            account=acct,
            access_token="tok",
            models=[ModelInfo(model_id="m1", display_name="Carbon", description="", model_number=1, capacity=1)],
            email_hint="gi***@gmail.com",
            initialized_at=0.0,
        )

    async def fake_get_session(self, **_kwargs):
        return SerialSession()

    monkeypatch.setattr(GeminiWebClient, "ensure_account", fake_ensure_account)
    monkeypatch.setattr(GeminiWebClient, "_get_session", fake_get_session)

    async def _run() -> None:
        c = GeminiWebClient(default_account=0, max_concurrency=1)

        async def _consume() -> str:
            return "".join([ch.text_delta async for ch in c.stream(prompt="Hi", model="carbon", mode="chat")])

        r1, r2 = await asyncio.gather(_consume(), _consume())
        assert r1 == "OK" and r2 == "OK"
        assert max_in_flight == 1

    asyncio.run(_run())


def test_list_accounts_marks_duplicate_fallback_slots(monkeypatch) -> None:
    async def fake_ensure_account(self, acct: int, **_kwargs):
        if acct >= 2:
            raise RuntimeError("not signed in")
        return client_mod.AccountSession(
            account=acct,
            access_token="tok",
            models=[ModelInfo(model_id="m1", display_name="Carbon", description="", model_number=1, capacity=1)],
            email_hint="gi***@gmail.com",
            initialized_at=0.0,
        )

    monkeypatch.setattr(GeminiWebClient, "ensure_account", fake_ensure_account)

    async def _run() -> None:
        c = GeminiWebClient(default_account=0)
        res = await c.list_accounts(max_index=3)
        assert "duplicate_of" not in res[0]
        assert res[1]["duplicate_of"] == 0
        assert "error" in res[2]

    asyncio.run(_run())


def test_client_close_persists_rotated_cookies_to_json(tmp_path) -> None:
    import json as _json

    cookie_file = tmp_path / "cookies.json"
    cookie_file.write_text(
        _json.dumps(
            [
                {"name": "__Secure-1PSID", "value": "psid-1", "domain": ".google.com", "path": "/", "secure": True},
                {"name": "__Secure-1PSIDTS", "value": "old-ts", "domain": ".google.com", "path": "/", "secure": True},
            ]
        ),
        encoding="utf-8",
    )

    async def _run() -> None:
        c = GeminiWebClient(default_account=0, cookies_file=cookie_file)
        sess = await c._get_session(cookies_file=cookie_file)
        sess.cookies.set("__Secure-1PSIDTS", "rotated-ts", domain=".google.com", path="/", secure=True)
        await c.close()

    asyncio.run(_run())
    saved = {item["name"]: item["value"] for item in _json.loads(cookie_file.read_text(encoding="utf-8"))}
    assert saved["__Secure-1PSIDTS"] == "rotated-ts"

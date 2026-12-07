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

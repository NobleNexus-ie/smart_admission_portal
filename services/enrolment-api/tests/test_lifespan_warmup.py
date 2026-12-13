import sys
import threading
import types
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import main as app_main
from app.services import chatbot_observability, chatbot_service


def _make_fake_engine():
    fake_conn = MagicMock()
    fake_conn.run_sync = AsyncMock()

    @asynccontextmanager
    async def fake_begin():
        yield fake_conn

    fake_engine = MagicMock()
    fake_engine.begin = fake_begin
    fake_engine.dispose = AsyncMock()
    return fake_engine


@pytest.mark.asyncio
async def test_lifespan_startup_warmup_missing_keys_does_not_crash(monkeypatch):
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")

    fake_engine = _make_fake_engine()
    monkeypatch.setattr(app_main, "engine", fake_engine)
    monkeypatch.setattr(app_main, "get_storage_client", lambda: MagicMock())
    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: None)

    async with app_main.lifespan(app_main.app):
        pass


@pytest.mark.asyncio
async def test_lifespan_shutdown_completes_when_langsmith_flush_raises(monkeypatch):
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")

    fake_engine = _make_fake_engine()
    monkeypatch.setattr(app_main, "engine", fake_engine)
    monkeypatch.setattr(app_main, "get_storage_client", lambda: MagicMock())

    failing_client = MagicMock()
    failing_client.flush.side_effect = RuntimeError("langsmith flush boom")
    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: failing_client)

    async with app_main.lifespan(app_main.app):
        pass

    failing_client.flush.assert_called_once()
    fake_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_shutdown_completes_when_langsmith_flush_hangs(monkeypatch):
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(app_main, "_LANGSMITH_FLUSH_TIMEOUT_SECONDS", 0.05)

    fake_engine = _make_fake_engine()
    monkeypatch.setattr(app_main, "engine", fake_engine)
    monkeypatch.setattr(app_main, "get_storage_client", lambda: MagicMock())

    release_flush = threading.Event()
    blocking_client = MagicMock()
    blocking_client.flush.side_effect = lambda: release_flush.wait(timeout=5.0)
    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: blocking_client)

    try:
        async with app_main.lifespan(app_main.app):
            pass
    finally:
        release_flush.set()

    blocking_client.flush.assert_called_once()
    fake_engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_warms_both_providers_and_reuses_cached_instances(monkeypatch):
    monkeypatch.setattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", {})
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "test-google-key")

    openai_calls = []
    google_calls = []

    class FakeChatOpenAI:
        def __init__(self, **kwargs):
            openai_calls.append(kwargs)

    class FakeChatGoogle:
        def __init__(self, **kwargs):
            google_calls.append(kwargs)

    monkeypatch.setitem(sys.modules, "langchain_openai", types.SimpleNamespace(ChatOpenAI=FakeChatOpenAI))
    monkeypatch.setitem(
        sys.modules,
        "langchain_google_genai",
        types.SimpleNamespace(ChatGoogleGenerativeAI=FakeChatGoogle),
    )

    fake_engine = _make_fake_engine()
    monkeypatch.setattr(app_main, "engine", fake_engine)
    monkeypatch.setattr(app_main, "get_storage_client", lambda: MagicMock())
    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: None)

    async with app_main.lifespan(app_main.app):
        assert len(openai_calls) == 1
        assert len(google_calls) == 1
        first_openai = chatbot_service._get_langchain_llm("openai")
        second_openai = chatbot_service._get_langchain_llm("openai")
        first_google = chatbot_service._get_langchain_llm("google")
        second_google = chatbot_service._get_langchain_llm("google")
        assert first_openai is second_openai
        assert first_google is second_google
        assert len(openai_calls) == 1
        assert len(google_calls) == 1


@pytest.mark.parametrize(
    "openai_key,google_key,expected_warmed",
    [
        ("test-openai-key", "", ["openai"]),
        ("", "test-google-key", ["google"]),
    ],
)
def test_warmup_partial_credentials_initializes_configured_provider(
    monkeypatch, openai_key, google_key, expected_warmed
):
    monkeypatch.setattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", {})
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", openai_key)
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", google_key)

    class FakeChatOpenAI:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeChatGoogle:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setitem(sys.modules, "langchain_openai", types.SimpleNamespace(ChatOpenAI=FakeChatOpenAI))
    monkeypatch.setitem(
        sys.modules,
        "langchain_google_genai",
        types.SimpleNamespace(ChatGoogleGenerativeAI=FakeChatGoogle),
    )

    assert chatbot_service.warmup_llm_providers() == expected_warmed

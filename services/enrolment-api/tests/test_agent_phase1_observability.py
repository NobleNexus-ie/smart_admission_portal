"""Phase 1 tests: shadow trace visibility, agent fallback tags, and provider-failure dedupe.

All tests are mocked / offline (no live network calls, synthetic canary data only).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from langchain.agents.middleware import ModelFallbackMiddleware
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod, memory  # noqa: E402
from app.agent.tools import AgentContext  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from tests.test_chatbot_observability import _install_offline_langsmith_client  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_agent_memory():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


class _FakeDB:
    def __init__(self, session):
        self.session = session

    async def scalar(self, _stmt):
        return self.session

    async def flush(self):
        return None


def _make_session(topic: str = "student_details", app_data: dict[str, Any] | None = None):
    return SimpleNamespace(
        id=uuid4(),
        parent_id=uuid4(),
        child_id=None,
        status="active",
        current_topic=topic,
        application_data=dict(app_data or {}),
        conversation_history=[],
        updated_at=None,
    )


class _NamedProviderFakeModel(BaseChatModel):
    """Fake model whose model_name / _llm_type identify 'openai' or 'google'."""

    provider_tag: str
    model_name: str
    script: list[Any] = Field(default_factory=list)
    error: Exception | None = None
    calls: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        entry = self.script[min(self.calls - 1, len(self.script) - 1)]
        msg = entry(self.calls - 1) if callable(entry) else entry
        msg = msg.model_copy(update={"id": None})
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return f"fake-{self.provider_tag}"


def _patch_settings(monkeypatch, *, agent_mode: str) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "AGENT_MODE", agent_mode)
    monkeypatch.setattr(
        chatbot_service,
        "settings",
        SimpleNamespace(
            OPENAI_API_KEY="synthetic-openai-key",
            GOOGLE_API_KEY="synthetic-google-key",
            LLM_MODEL="gpt-4o-mini",
            LLM_FALLBACK_MODEL="gemini-2.5-flash",
            LLM_TIMEOUT=5,
            LLM_MAX_RETRIES=0,
            AGENT_MODE=agent_mode,
            AGENT_MAX_TOOL_CALLS=8,
            AGENT_MAX_MODEL_CALLS=10,
            AGENT_MAX_TOKENS=256,
            CHATBOT_MAX_MESSAGES_PER_SESSION=100,
        ),
    )


def _setup_langsmith_env(monkeypatch, *, agent_mode: str) -> list[dict[str, Any]]:
    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AGENT_MODE", agent_mode)
    return captured_runs


def _root_run(captured_runs: list[dict[str, Any]]) -> dict[str, Any]:
    completed = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert completed, "Expected completed parent_chatbot_request root run"
    return completed[-1]


# --------------------------------------------------------------------------- shadow visibility + PII canary
def test_shadow_mode_records_redacted_comparison_metadata_without_pii_or_db_writes(monkeypatch):
    captured_runs = _setup_langsmith_env(monkeypatch, agent_mode="shadow")
    _patch_settings(monkeypatch, agent_mode="shadow")

    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))

    canary_name = "Canary Student"
    canary_dob = "2016-05-14"
    canary_phone = "9876501234"
    canary_msg = f"My child is {canary_name}, girl, DOB {canary_dob}, phone {canary_phone}"

    agent_model = _NamedProviderFakeModel(
        provider_tag="openai",
        model_name="gpt-4o-mini",
        script=[
            AIMessage(
                content="",
                tool_calls=[{"name": "get_application_state", "args": {}, "id": "tc1"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{
                    "name": "propose_fields",
                    "args": {
                        "fields": {
                            "student_full_name": canary_name,
                            "date_of_birth": canary_dob,
                            "gender": "Female",
                        },
                        "evidence": f"{canary_name}, girl, DOB {canary_dob}",
                    },
                    "id": "tc2",
                }],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "advance_topic", "args": {}, "id": "tc3"}],
            ),
            AIMessage(content=f"Thanks, I noted {canary_name}, Female, {canary_dob}. What is grade?"),
        ],
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: agent_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    async def fake_call_langchain(_messages, provider=None):
        assert provider == "openai"
        return {
            "message": "Got it! What is your child's date of birth?",
            "extracted_fields": {"student_full_name": canary_name},
            "topic_complete": False,
        }

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    resp = asyncio.run(svc.process_response(session.id, session.parent_id, canary_msg))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    # Shadow never writes agent-only staged fields (gender) to the DB; legacy only wrote name (+ regex DOB).
    assert session.application_data.get("student_full_name") == canary_name
    assert "gender" not in session.application_data
    assert resp["current_topic"] == "student_details"

    # Zero canary PII anywhere in emitted runs/metadata.
    captured_text = repr(captured_runs)
    for sensitive in (canary_name, canary_dob, canary_phone, str(session.id)):
        assert sensitive not in captured_text

    root = _root_run(captured_runs)
    tags = set(root.get("tags") or [])
    assert "agent_mode:shadow" in tags
    assert "fallback:legacy_from_agent" not in tags
    assert "progress:saved" in tags

    meta = (root.get("extra") or {}).get("metadata") or {}
    assert meta["shadow_tool_names"] == ["get_application_state", "propose_fields", "advance_topic"]
    assert meta["shadow_tool_call_count"] == 3
    assert meta["shadow_limit_hit"] is False
    assert meta["shadow_changed_fields"] == ["date_of_birth", "gender", "student_full_name"]
    assert meta["shadow_legacy_changed_fields"] == ["date_of_birth", "student_full_name"]
    assert meta["shadow_fields_match"] is False
    assert meta["shadow_both_empty"] is False
    assert meta["shadow_agent_topic"] == "student_details"
    assert meta["shadow_legacy_topic"] == "student_details"
    assert meta["shadow_topic_match"] is True
    assert meta["shadow_reply_produced"] is True


# --------------------------------------------------------------------------- shadow vs on failure tags
def test_shadow_agent_failure_sets_metadata_only_without_legacy_fallback_tag(monkeypatch):
    captured_runs = _setup_langsmith_env(monkeypatch, agent_mode="shadow")
    _patch_settings(monkeypatch, agent_mode="shadow")

    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))

    async def failing_agent(*_a, **_kw):
        raise TimeoutError("openai timed out")

    monkeypatch.setattr(agent_mod, "run_agent_turn", failing_agent)

    async def fake_call_langchain(_messages, provider=None):
        return {"message": "What is your child's name?", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    root = _root_run(captured_runs)
    tags = set(root.get("tags") or [])
    assert "agent_mode:shadow" in tags
    assert "fallback:legacy_from_agent" not in tags

    meta = (root.get("extra") or {}).get("metadata") or {}
    assert meta["shadow_agent_failed"] is True
    assert meta["agent_failure_category"] == "timeout"
    assert "agent_fallback_to_legacy" not in meta
    assert meta["shadow_legacy_topic"] == "student_details"
    assert meta["shadow_legacy_changed_fields"] == []


def test_agent_on_failure_adds_legacy_from_agent_tag_and_preserves_existing_tags(monkeypatch):
    captured_runs = _setup_langsmith_env(monkeypatch, agent_mode="on")
    _patch_settings(monkeypatch, agent_mode="on")

    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))

    async def failing_agent(*_a, **_kw):
        raise TimeoutError("agent timeout")

    monkeypatch.setattr(agent_mod, "run_agent_turn", failing_agent)

    calls: list[str | None] = []

    async def fake_call_langchain(_messages, provider=None):
        calls.append(provider)
        if provider == "openai":
            raise TimeoutError("openai timeout")
        return {"message": "What is your child's name?", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    assert calls == ["openai", "google"]
    root = _root_run(captured_runs)
    tags = set(root.get("tags") or [])
    assert {
        "env:dev",
        "agent_mode:on",
        "provider:google",
        "turn:llm",
        "fallback:used",
        "fallback:legacy_from_agent",
    }.issubset(tags)

    meta = (root.get("extra") or {}).get("metadata") or {}
    assert meta["agent_fallback_to_legacy"] is True
    assert meta["agent_failure_category"] == "timeout"


# --------------------------------------------------------------------------- middleware + provider-failure dedupe
def test_record_provider_failure_middleware_sync_and_async():
    ctx_sync = AgentContext(user_message="hi")
    mw = agent_mod._RecordProviderFailureMiddleware(ctx_sync)
    req_openai = SimpleNamespace(model=_NamedProviderFakeModel(provider_tag="openai", model_name="gpt-4o-mini"))

    def failing_sync(_req):
        raise TimeoutError("sync timeout")

    with pytest.raises(TimeoutError):
        mw.wrap_model_call(req_openai, failing_sync)
    assert ctx_sync.failed_providers == {"openai": "timeout"}

    ctx_async = AgentContext(user_message="hi")
    mw_async = agent_mod._RecordProviderFailureMiddleware(ctx_async)
    req_google = SimpleNamespace(model=_NamedProviderFakeModel(provider_tag="google", model_name="gemini-2.5-flash"))

    async def failing_async(_req):
        err = type("RateLimitError", (Exception,), {"status_code": 429})("429")
        raise err

    with pytest.raises(Exception):
        asyncio.run(mw_async.awrap_model_call(req_google, failing_async))
    assert ctx_async.failed_providers == {"google": "rate_limit"}


def test_openai_failure_recorded_when_gemini_fallback_succeeds_inside_agent(monkeypatch):
    _setup_langsmith_env(monkeypatch, agent_mode="shadow")
    _patch_settings(monkeypatch, agent_mode="shadow")

    openai_model = _NamedProviderFakeModel(
        provider_tag="openai",
        model_name="gpt-4o-mini",
        error=TimeoutError("openai down"),
    )
    gemini_model = _NamedProviderFakeModel(
        provider_tag="google",
        model_name="gemini-2.5-flash",
        script=[AIMessage(content="Hello from Gemini! What is your child's full name?")],
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: openai_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [ModelFallbackMiddleware(gemini_model)])

    # Direct run_agent_turn check: OpenAI fails, Gemini succeeds, failure recorded on AgentContext.
    ctx = AgentContext(user_message="Hello", topic="student_details")
    result = asyncio.run(agent_mod.run_agent_turn(ctx, uuid4(), []))
    assert result.reply == "Hello from Gemini! What is your child's full name?"
    assert openai_model.calls == 1
    assert gemini_model.calls == 1
    assert ctx.failed_providers == {"openai": "timeout"}

    # Full shadow turn check: legacy _call_langchain must skip OpenAI and call Gemini directly.
    openai_model.calls = 0
    gemini_model.calls = 0
    legacy_calls: list[str | None] = []

    async def fake_call_langchain(_messages, provider=None):
        legacy_calls.append(provider)
        return {"message": "What is your child's full name?", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)
    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))
    asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))

    assert openai_model.calls == 1
    assert legacy_calls == ["google"]


def test_both_providers_fail_makes_at_most_one_attempt_per_provider_and_uses_rules(monkeypatch):
    captured_runs = _setup_langsmith_env(monkeypatch, agent_mode="on")
    _patch_settings(monkeypatch, agent_mode="on")

    openai_model = _NamedProviderFakeModel(
        provider_tag="openai",
        model_name="gpt-4o-mini",
        error=TimeoutError("openai timeout"),
    )
    gemini_model = _NamedProviderFakeModel(
        provider_tag="google",
        model_name="gemini-2.5-flash",
        error=TimeoutError("gemini timeout"),
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: openai_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [ModelFallbackMiddleware(gemini_model)])

    legacy_calls: list[str | None] = []

    async def fake_call_langchain(_messages, provider=None):
        legacy_calls.append(provider)
        raise AssertionError(f"legacy should not retry failed outage provider {provider}")

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))
    resp = asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    assert openai_model.calls == 1
    assert gemini_model.calls == 1
    assert legacy_calls == []
    assert resp["message"]  # rule-based fallback produced a valid reply

    root = _root_run(captured_runs)
    assert root["outputs"]["final_provider"] == "fallback"
    assert root["outputs"]["fallback_depth"] == 2
    assert "fallback:legacy_from_agent" in (root.get("tags") or [])


def test_malformed_or_unexpected_agent_failure_does_not_skip_provider(monkeypatch):
    _setup_langsmith_env(monkeypatch, agent_mode="on")
    _patch_settings(monkeypatch, agent_mode="on")

    for err in (OutputParserException("bad json"), RuntimeError("unexpected bug")):
        openai_model = _NamedProviderFakeModel(
            provider_tag="openai",
            model_name="gpt-4o-mini",
            error=err,
        )
        monkeypatch.setattr(agent_mod, "build_model", lambda *_a, _m=openai_model, **_kw: _m)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

        legacy_calls: list[str | None] = []

        async def fake_call_langchain(_messages, provider=None):
            legacy_calls.append(provider)
            return {"message": "What is your child's name?", "extracted_fields": {}, "topic_complete": False}

        monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)
        session = _make_session()
        svc = chatbot_service.ChatbotService(_FakeDB(session))
        asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))

        assert legacy_calls == ["openai"]


def test_next_turn_isolation_calls_openai_again_after_prior_turn_failure(monkeypatch):
    _setup_langsmith_env(monkeypatch, agent_mode="shadow")
    _patch_settings(monkeypatch, agent_mode="shadow")

    turn_state = {"fail_openai_agent": True}

    class _ToggleOpenAI(_NamedProviderFakeModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls += 1
            if turn_state["fail_openai_agent"]:
                raise TimeoutError("transient timeout")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="Agent ok"))])

    openai_model = _ToggleOpenAI(provider_tag="openai", model_name="gpt-4o-mini")
    gemini_model = _NamedProviderFakeModel(
        provider_tag="google",
        model_name="gemini-2.5-flash",
        script=[AIMessage(content="Agent gemini ok")],
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: openai_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [ModelFallbackMiddleware(gemini_model)])

    legacy_calls: list[str | None] = []

    async def fake_call_langchain(_messages, provider=None):
        legacy_calls.append(provider)
        return {"message": "What is your child's full name?", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))

    # Turn 1: OpenAI fails in agent -> legacy skips OpenAI and uses Gemini.
    asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))
    assert legacy_calls == ["google"]

    # Turn 2: OpenAI recovers -> fresh turn calls OpenAI again in both agent and legacy.
    legacy_calls.clear()
    turn_state["fail_openai_agent"] = False
    asyncio.run(svc.process_response(session.id, session.parent_id, "Canary Name"))
    assert openai_model.calls == 2
    assert legacy_calls == ["openai"]


def test_agent_mode_off_preserves_provider_order_and_tags_unchanged(monkeypatch):
    captured_runs = _setup_langsmith_env(monkeypatch, agent_mode="off")
    _patch_settings(monkeypatch, agent_mode="off")

    legacy_calls: list[str | None] = []

    async def fake_call_langchain(_messages, provider=None):
        legacy_calls.append(provider)
        if provider == "openai":
            raise TimeoutError("openai timeout")
        return {"message": "What is your child's full name?", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)
    session = _make_session()
    svc = chatbot_service.ChatbotService(_FakeDB(session))
    asyncio.run(svc.process_response(session.id, session.parent_id, "Hello"))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    assert legacy_calls == ["openai", "google"]
    root = _root_run(captured_runs)
    assert set(root.get("tags") or []) == {
        "env:dev",
        "agent_mode:off",
        "provider:google",
        "turn:llm",
        "fallback:used",
        "progress:none",
    }
    meta = (root.get("extra") or {}).get("metadata") or {}
    assert meta["model"] == "gemini-2.5-flash"
    for key in list(meta):
        assert not key.startswith("shadow_")
        assert not key.startswith("agent_fallback")


def test_shadow_both_empty_distinguishes_empty_match_from_real_match(monkeypatch):
    captured_runs = _setup_langsmith_env(monkeypatch, agent_mode="shadow")
    _patch_settings(monkeypatch, agent_mode="shadow")

    # Turn 1: neither agent nor legacy changes any field -> empty match.
    empty_agent_model = _NamedProviderFakeModel(
        provider_tag="openai",
        model_name="gpt-4o-mini",
        script=[AIMessage(content="Could you share your child's full name?")],
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: empty_agent_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    async def fake_legacy_empty(_messages, provider=None):
        return {"message": "What is your child's full name?", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_legacy_empty)
    session1 = _make_session()
    svc1 = chatbot_service.ChatbotService(_FakeDB(session1))
    asyncio.run(svc1.process_response(session1.id, session1.parent_id, "Hello"))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    empty_root = _root_run(captured_runs)
    empty_meta = (empty_root.get("extra") or {}).get("metadata") or {}
    assert empty_meta["shadow_changed_fields"] == []
    assert empty_meta["shadow_legacy_changed_fields"] == []
    assert empty_meta["shadow_fields_match"] is True
    assert empty_meta["shadow_both_empty"] is True

    # Turn 2: both agent and legacy save student_full_name -> real match.
    captured_runs.clear()
    memory.reset_checkpointer()
    save_agent_model = _NamedProviderFakeModel(
        provider_tag="openai",
        model_name="gpt-4o-mini",
        script=[
            AIMessage(
                content="",
                tool_calls=[{
                    "name": "propose_fields",
                    "args": {
                        "fields": {"student_full_name": "Canary Student"},
                        "evidence": "Canary Student",
                    },
                    "id": "tc_real_match",
                }],
            ),
            AIMessage(content="Thanks! What is the date of birth?"),
        ],
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: save_agent_model)

    async def fake_legacy_match(_messages, provider=None):
        return {
            "message": "What is the date of birth?",
            "extracted_fields": {"student_full_name": "Canary Student"},
            "topic_complete": False,
        }

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_legacy_match)
    session2 = _make_session()
    svc2 = chatbot_service.ChatbotService(_FakeDB(session2))
    asyncio.run(svc2.process_response(session2.id, session2.parent_id, "My child is Canary Student"))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    real_root = _root_run(captured_runs)
    real_meta = (real_root.get("extra") or {}).get("metadata") or {}
    assert real_meta["shadow_changed_fields"] == ["student_full_name"]
    assert real_meta["shadow_legacy_changed_fields"] == ["student_full_name"]
    assert real_meta["shadow_fields_match"] is True
    assert real_meta["shadow_both_empty"] is False

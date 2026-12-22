"""Offline regression tests for start/respond message building and provider fallback."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.models.chatbot_session import ChatbotSession
from app.services import chatbot_service


class _ScalarsResult:
    def __init__(self, rows: list):
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


class _StartTestDB:
    """Minimal in-memory AsyncSession double for start_conversation and process_response."""

    def __init__(self, parent_id):
        self.parent_id = parent_id
        self.session: ChatbotSession | None = None

    def add(self, obj) -> None:
        if isinstance(obj, ChatbotSession):
            if obj.id is None:
                obj.id = uuid4()
            now = datetime.now(timezone.utc)
            if obj.created_at is None:
                obj.created_at = now
            if obj.updated_at is None:
                obj.updated_at = now
            self.session = obj

    async def scalar(self, statement):
        if "count(" in str(statement).lower():
            return 0
        return self.session

    async def scalars(self, _statement):
        return _ScalarsResult([])

    async def flush(self) -> None:
        return None


class _FakeStructuredLLM:
    def __init__(self, provider: str, handler, recorded_calls: list[tuple[str, list]]):
        self._provider = provider
        self._handler = handler
        self._recorded_calls = recorded_calls

    async def ainvoke(self, lc_messages):
        self._recorded_calls.append((self._provider, list(lc_messages)))
        if self._provider == "google" and not any(
            not isinstance(m, SystemMessage) for m in lc_messages
        ):
            raise ValueError(
                "No content messages found. The Gemini API requires at least one non-system message"
            )
        return self._handler(lc_messages)


class _FakeLLM:
    def __init__(self, provider: str, handler, recorded_calls: list[tuple[str, list]]):
        self._provider = provider
        self._handler = handler
        self._recorded_calls = recorded_calls

    def with_structured_output(self, _schema, method=None):  # noqa: ARG002
        return _FakeStructuredLLM(self._provider, self._handler, self._recorded_calls)


def _synthetic_profile():
    return SimpleNamespace(
        full_name="Priya Verma",
        phone="9876543210",
        city="Pune",
        state="Maharashtra",
    )


def _synthetic_children():
    return [
        SimpleNamespace(
            id=uuid4(),
            full_name="Aarav Verma",
            date_of_birth="2017-05-12",
            gender="Male",
            nationality="Indian",
            previous_school_name=None,
            previous_board=None,
            previous_grade=None,
            previous_marks=None,
            medical_conditions=None,
            special_needs=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            full_name="Diya Verma",
            date_of_birth="2019-08-20",
            gender="Female",
            nationality="Indian",
            previous_school_name=None,
            previous_board=None,
            previous_grade=None,
            previous_marks=None,
            medical_conditions=None,
            special_needs=None,
        ),
    ]


def _setup_fake_providers(monkeypatch, handlers: dict[str, object]):
    recorded_calls: list[tuple[str, list]] = []

    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "test-google-key")
    monkeypatch.setattr(chatbot_service.settings, "AGENT_MODE", "off")

    def fake_get_llm(provider: str | None = None):
        selected = provider or "openai"
        return _FakeLLM(selected, handlers[selected], recorded_calls)

    monkeypatch.setattr(chatbot_service, "_get_langchain_llm", fake_get_llm)
    return recorded_calls


@pytest.mark.asyncio
async def test_start_with_children_sends_non_system_message_and_hides_neutral_prompt(
    monkeypatch,
):
    parent_id = uuid4()
    db = _StartTestDB(parent_id)
    service = chatbot_service.ChatbotService(db)

    async def fake_load_context(_pid):
        return _synthetic_profile(), _synthetic_children()

    monkeypatch.setattr(service, "_load_parent_context", fake_load_context)

    recorded = _setup_fake_providers(
        monkeypatch,
        {
            "openai": lambda _msgs: chatbot_service.ChatbotExtraction(
                message="Hi Priya! Which child are you applying for — Aarav or Diya?",
                extracted_fields=[],
                topic_complete=True,
            ),
        },
    )

    resp = await service.start_conversation(parent_id)

    assert len(recorded) == 1
    provider, lc_messages = recorded[0]
    assert provider == "openai"
    assert isinstance(lc_messages[0], SystemMessage)
    assert "Aarav Verma" in lc_messages[0].content
    assert "Diya Verma" in lc_messages[0].content
    assert "Awaiting field: student_full_name" in lc_messages[0].content
    assert len(lc_messages) == 2
    assert isinstance(lc_messages[1], HumanMessage)
    assert lc_messages[1].content == chatbot_service._START_CONVERSATION_USER_PROMPT

    assert resp["conversation_history"] == [
        {
            "role": "assistant",
            "content": "Hi Priya! Which child are you applying for — Aarav or Diya?",
        }
    ]
    assert db.session.conversation_history == resp["conversation_history"]
    assert chatbot_service._START_CONVERSATION_USER_PROMPT not in repr(resp)
    assert chatbot_service._START_CONVERSATION_USER_PROMPT not in repr(
        db.session.conversation_history
    )


@pytest.mark.asyncio
async def test_start_without_children_sends_non_system_message_and_hides_neutral_prompt(
    monkeypatch,
):
    parent_id = uuid4()
    db = _StartTestDB(parent_id)
    service = chatbot_service.ChatbotService(db)

    async def fake_load_context(_pid):
        return _synthetic_profile(), []

    monkeypatch.setattr(service, "_load_parent_context", fake_load_context)

    recorded = _setup_fake_providers(
        monkeypatch,
        {
            "openai": lambda _msgs: chatbot_service.ChatbotExtraction(
                message="Hi Priya! Tell me about your child — what is their full name?",
                extracted_fields=[],
                topic_complete=True,
            ),
        },
    )

    resp = await service.start_conversation(parent_id)

    assert len(recorded) == 1
    _provider, lc_messages = recorded[0]
    assert [type(m) for m in lc_messages] == [SystemMessage, HumanMessage]
    assert lc_messages[1].content == chatbot_service._START_CONVERSATION_USER_PROMPT
    assert resp["conversation_history"] == [
        {
            "role": "assistant",
            "content": "Hi Priya! Tell me about your child — what is their full name?",
        }
    ]
    assert db.session.conversation_history == resp["conversation_history"]
    assert chatbot_service._START_CONVERSATION_USER_PROMPT not in repr(resp)


@pytest.mark.asyncio
async def test_start_ignores_extracted_fields_from_model(monkeypatch):
    parent_id = uuid4()
    db = _StartTestDB(parent_id)
    service = chatbot_service.ChatbotService(db)

    async def fake_load_context(_pid):
        return _synthetic_profile(), []

    monkeypatch.setattr(service, "_load_parent_context", fake_load_context)

    _setup_fake_providers(
        monkeypatch,
        {
            "openai": lambda _msgs: chatbot_service.ChatbotExtraction(
                message="Hi Priya! What is your child's full name?",
                extracted_fields=[
                    chatbot_service.ExtractedFieldItem(
                        field="student_full_name",
                        value="Spurious Child",
                    )
                ],
                topic_complete=True,
            ),
        },
    )

    resp = await service.start_conversation(parent_id)

    assert "student_full_name" not in db.session.application_data
    assert resp["application_data"] == {}


def test_build_messages_assistant_only_history_does_not_add_neutral_message():
    session = ChatbotSession(
        parent_id=uuid4(),
        current_topic="student_details",
        status="active",
        conversation_history=[
            {"role": "assistant", "content": "Hi Priya! Who are we applying for?"}
        ],
        application_data={
            "_parent_context": {"name": "Priya Verma"},
            "_children": [],
            "_awaiting_field": "student_full_name",
        },
    )

    messages = chatbot_service._build_messages(session)

    assert [m["role"] for m in messages] == ["system", "assistant"]
    assert messages[1]["content"] == "Hi Priya! Who are we applying for?"
    assert all(
        m["content"] != chatbot_service._START_CONVERSATION_USER_PROMPT
        for m in messages
    )


@pytest.mark.asyncio
async def test_normal_respond_turns_send_exact_same_messages(monkeypatch):
    parent_id = uuid4()
    db = _StartTestDB(parent_id)
    service = chatbot_service.ChatbotService(db)

    async def fake_load_context(_pid):
        return _synthetic_profile(), []

    monkeypatch.setattr(service, "_load_parent_context", fake_load_context)

    greeting = "Hi Priya! What is your child's full name?"
    recorded = _setup_fake_providers(
        monkeypatch,
        {
            "openai": lambda msgs: (
                chatbot_service.ChatbotExtraction(
                    message=greeting,
                    extracted_fields=[],
                    topic_complete=True,
                )
                if len(msgs) == 2
                else chatbot_service.ChatbotExtraction(
                    message="Thanks! What is Aarav's date of birth?",
                    extracted_fields=[
                        chatbot_service.ExtractedFieldItem(
                            field="student_full_name",
                            value="Aarav Verma",
                        )
                    ],
                    topic_complete=False,
                )
            ),
        },
    )

    start_resp = await service.start_conversation(parent_id)
    session_id = db.session.id
    assert start_resp["session_id"] == str(session_id)

    direct_messages = chatbot_service._build_messages(
        db.session, "His name is Aarav Verma"
    )
    assert [m["role"] for m in direct_messages] == ["system", "assistant", "user"]
    assert direct_messages[1]["content"] == greeting
    assert direct_messages[2]["content"] == "His name is Aarav Verma"

    await service.process_response(session_id, parent_id, "His name is Aarav Verma")

    assert len(recorded) == 2
    _provider, respond_lc_messages = recorded[1]
    assert [type(m) for m in respond_lc_messages] == [
        SystemMessage,
        AIMessage,
        HumanMessage,
    ]
    assert respond_lc_messages[1].content == greeting
    assert respond_lc_messages[2].content == "His name is Aarav Verma"
    assert all(
        m.content != chatbot_service._START_CONVERSATION_USER_PROMPT
        for m in respond_lc_messages
    )


@pytest.mark.asyncio
async def test_start_gemini_fallback_succeeds_when_openai_fails(monkeypatch):
    parent_id = uuid4()
    db = _StartTestDB(parent_id)
    service = chatbot_service.ChatbotService(db)

    async def fake_load_context(_pid):
        return _synthetic_profile(), _synthetic_children()

    monkeypatch.setattr(service, "_load_parent_context", fake_load_context)

    def openai_fail(_msgs):
        raise ValueError("malformed_response")

    gemini_greeting = "Hello Priya! Would you like to apply for Aarav or Diya today?"
    recorded = _setup_fake_providers(
        monkeypatch,
        {
            "openai": openai_fail,
            "google": lambda _msgs: chatbot_service.ChatbotExtraction(
                message=gemini_greeting,
                extracted_fields=[],
                topic_complete=True,
            ),
        },
    )

    resp = await service.start_conversation(parent_id)

    assert [provider for provider, _ in recorded] == ["openai", "google"]
    for _provider, lc_messages in recorded:
        assert any(not isinstance(m, SystemMessage) for m in lc_messages)
        assert lc_messages[-1].content == chatbot_service._START_CONVERSATION_USER_PROMPT
    assert resp["message"] == gemini_greeting


@pytest.mark.asyncio
async def test_start_generic_greeting_used_only_when_both_providers_fail(monkeypatch):
    parent_id = uuid4()
    db = _StartTestDB(parent_id)
    service = chatbot_service.ChatbotService(db)

    async def fake_load_context(_pid):
        return _synthetic_profile(), _synthetic_children()

    monkeypatch.setattr(service, "_load_parent_context", fake_load_context)

    def openai_fail(_msgs):
        raise ValueError("malformed_response")

    def google_fail(_msgs):
        raise RuntimeError("transient_outage")

    recorded = _setup_fake_providers(
        monkeypatch,
        {
            "openai": openai_fail,
            "google": google_fail,
        },
    )

    resp = await service.start_conversation(parent_id)

    assert [provider for provider, _ in recorded] == ["openai", "google"]
    assert resp["message"].startswith("Welcome to VedaAcademy!")

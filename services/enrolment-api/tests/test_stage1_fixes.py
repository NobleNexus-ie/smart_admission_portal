"""Offline regression tests for Stage 1 fixes (1a-1e)."""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field, ValidationError

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app import main as app_main  # noqa: E402
from app.agent import memory  # noqa: E402
from app.agent.agent import SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext, build_agent_tools  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from app.services.chatbot_validation import (  # noqa: E402
    APPLICATION_REQUIRED_FIELDS,
    _message_targets_field,
    is_decline_marker,
    merge_validated_fields,
    validate_field,
)
from tests.test_lifespan_warmup import _make_fake_engine  # noqa: E402


class _FakeToolModel(BaseChatModel):
    script: list
    seen: list = Field(default_factory=list)
    idx: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        entry = self.script[min(self.idx, len(self.script) - 1)]
        msg = entry(self.idx) if callable(entry) else entry
        msg = msg.model_copy(update={"id": None})
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "fake-stage1-model"


# ---- 1a: ChatbotExtraction.extracted_fields validator ----------------------
def test_chatbot_extraction_coerces_dict_none_and_rejects_unknown_fields():
    empty_dict = chatbot_service.ChatbotExtraction.model_validate(
        {"message": "Hello!", "extracted_fields": {}, "topic_complete": False}
    )
    assert empty_dict.extracted_fields == []

    none_val = chatbot_service.ChatbotExtraction.model_validate(
        {"message": "Hello!", "extracted_fields": None, "topic_complete": False}
    )
    assert none_val.extracted_fields == []

    mapped = chatbot_service.ChatbotExtraction.model_validate(
        {
            "message": "Got it!",
            "extracted_fields": {"student_full_name": "Aarav Test", "gender": None},
            "topic_complete": False,
        }
    )
    assert [(i.field, i.value) for i in mapped.extracted_fields] == [
        ("student_full_name", "Aarav Test")
    ]

    as_list = chatbot_service.ChatbotExtraction.model_validate(
        {
            "message": "Got it!",
            "extracted_fields": [{"field": "gender", "value": "Male"}],
            "topic_complete": False,
        }
    )
    assert [(i.field, i.value) for i in as_list.extracted_fields] == [("gender", "Male")]

    with pytest.raises(ValidationError):
        chatbot_service.ChatbotExtraction.model_validate(
            {
                "message": "Bad",
                "extracted_fields": {"not_a_real_field": "abc"},
                "topic_complete": False,
            }
        )


@pytest.mark.asyncio
async def test_call_llm_accepts_empty_dict_from_openai_without_gemini_fallback(monkeypatch):
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "sk-synthetic")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "g-synthetic")
    called_providers: list[str] = []

    class _Structured:
        def __init__(self, provider: str):
            self._provider = provider

        async def ainvoke(self, _msgs):
            called_providers.append(self._provider)
            return chatbot_service.ChatbotExtraction.model_validate(
                {"message": "What is your child's name?", "extracted_fields": {}, "topic_complete": False}
            )

    class _FakeLLM:
        def __init__(self, provider: str):
            self._provider = provider

        def with_structured_output(self, _schema, method=None):  # noqa: ARG002
            return _Structured(self._provider)

    monkeypatch.setattr(chatbot_service, "_get_langchain_llm", lambda provider=None: _FakeLLM(provider or "openai"))
    recorded_exec: list[dict] = []
    monkeypatch.setattr(chatbot_service, "record_chatbot_execution", lambda **kw: recorded_exec.append(kw))

    res = await chatbot_service._call_llm([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ])
    assert res == {
        "message": "What is your child's name?",
        "extracted_fields": {},
        "topic_complete": False,
    }
    assert called_providers == ["openai"]
    assert recorded_exec[-1]["final_provider"] == "openai"
    assert recorded_exec[-1]["fallback_depth"] == 0


# ---- 1b: decline markers + rule-based conversational tokens ----------------
@pytest.mark.parametrize("marker", ["none", "None", "NONE", "skip", "Skip", " SKIP. "])
def test_decline_markers_rejected_on_required_and_accepted_on_optional(marker):
    assert is_decline_marker(marker)
    for req_field in sorted(APPLICATION_REQUIRED_FIELDS):
        vr = validate_field(req_field, marker, raw_input=marker)
        assert not vr.valid
        assert vr.reason == "required_field_cannot_be_declined"
        assert _message_targets_field(req_field, marker, marker, vr.reason)
        reask = chatbot_service._rejection_message(req_field, marker, vr.reason)
        assert "required" in reask.lower() and "skip" in reask.lower()

    for opt_field in sorted(chatbot_service.OPTIONAL_FIELDS):
        vr = validate_field(opt_field, marker, raw_input=marker)
        assert vr.valid, (opt_field, marker, vr)


def test_rejected_decline_marker_does_not_block_later_valid_name():
    state1, rej1 = merge_validated_fields(
        {}, {"student_full_name": "skip"}, raw_input="skip", allow_bare_name=True
    )
    assert "student_full_name" not in state1
    assert rej1["student_full_name"] == ("skip", "required_field_cannot_be_declined")

    state2, rej2 = merge_validated_fields(
        state1, {"student_full_name": "Meera Test"}, raw_input="Meera Test", allow_bare_name=True
    )
    assert state2["student_full_name"] == "Meera Test"
    assert rej2 == {}


@pytest.mark.parametrize("token", ["hi", "Hi", "hello", "Hello!", "hey", "yes", "no", "ok", "thanks"])
def test_rule_based_fallback_never_saves_conversational_tokens_as_name(token):
    messages = [
        {"role": "system", "content": "CURRENT TOPIC: student_details\nAlready have: []\nAwaiting field: student_full_name"},
        {"role": "assistant", "content": "What is your child's full name?"},
        {"role": "user", "content": token},
    ]
    out = chatbot_service._extract_student_details_fallback(messages)
    assert "student_full_name" not in out["extracted_fields"]


# ---- 1c: grade normaliser + grade-only agent grounding ---------------------
@pytest.mark.parametrize(
    ("raw_val", "expected"),
    [
        ("6th", "Grade 6"),
        ("class 6th", "Grade 6"),
        ("6th standard", "Grade 6"),
        ("six", "Grade 6"),
        ("sixth", "Grade 6"),
        ("grade six", "Grade 6"),
        ("VI", "Grade 6"),
        ("class VI", "Grade 6"),
        ("1st", "Grade 1"),
        ("twelfth", "Grade 12"),
        ("XII", "Grade 12"),
        ("Nursery", "Nursery"),
        ("pre-nursery", "Nursery"),
        ("LKG", "LKG"),
        ("lower kindergarten", "LKG"),
        ("UKG", "UKG"),
        ("upper kg", "UKG"),
    ],
)
def test_grade_normaliser_accepts_ordinals_words_roman_and_kg_aliases(raw_val, expected):
    res = validate_field("grade_applying_for", raw_val, raw_input=raw_val)
    assert res.valid and res.value == expected


@pytest.mark.parametrize("bad_val", ["6 years", "age 6", "6 yrs old", "Grade 0", "Grade 13", "XIII", "thirteen", "15th"])
def test_grade_normaliser_rejects_ages_and_out_of_range(bad_val):
    res = validate_field("grade_applying_for", bad_val, raw_input=bad_val)
    assert not res.valid and res.reason == "unsupported_grade"


@pytest.mark.parametrize("evidence_msg", ["sixth", "6th", "VI", "class six"])
def test_propose_fields_accepts_canonical_grade_6_for_grade_variants(evidence_msg):
    ctx = AgentContext(user_message=evidence_msg, topic="academic_history")
    tools = {t.name: t for t in build_agent_tools(ctx)}
    out = tools["propose_fields"].invoke({
        "fields": {"grade_applying_for": "Grade 6"},
        "evidence": evidence_msg,
    })
    assert out["ok"] is True
    assert out["accepted"] == {"grade_applying_for": "Grade 6"}
    assert ctx.fields["grade_applying_for"] == "Grade 6"


@pytest.mark.parametrize("age_msg", ["6 years", "age 6"])
def test_propose_fields_rejects_age_phrases_for_grade_6(age_msg):
    ctx = AgentContext(user_message=age_msg, topic="academic_history")
    tools = {t.name: t for t in build_agent_tools(ctx)}
    out = tools["propose_fields"].invoke({
        "fields": {"grade_applying_for": "Grade 6"},
        "evidence": age_msg,
    })
    assert out["ok"] is False
    assert out["rejected"]["grade_applying_for"] == "value_not_stated_by_parent"
    assert "grade_applying_for" not in ctx.fields


# ---- 1d: advance_topic guidance --------------------------------------------
def test_advance_topic_guidance_when_required_done_but_optional_missing():
    memory.reset_checkpointer()
    tools = {t.name: t for t in build_agent_tools(AgentContext())}
    assert "Call advance_topic only when TOPIC COMPLETE is shown" in " ".join(tools["advance_topic"].description.split())

    ctx = AgentContext(
        user_message="Female",
        topic="student_details",
        fields={"student_full_name": "Meera Test", "date_of_birth": "2015-06-20"},
    )
    fake = _FakeToolModel(
        script=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "propose_fields",
                        "args": {"fields": {"gender": "Female"}, "evidence": "Female"},
                        "id": uuid4().hex[:12],
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "advance_topic", "args": {}, "id": uuid4().hex[:12]}],
            ),
            AIMessage(content="What is your child's nationality? You can say 'skip' if you prefer not to provide it."),
        ]
    )
    res = asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))

    second_sys = str(next(m for m in fake.seen[1] if isinstance(m, SystemMessage)).content)
    assert "NEXT FIELD BEING ASKED: nationality" in second_sys
    assert "Do not call advance_topic yet" in second_sys
    assert "TOPIC COMPLETE" not in second_sys
    assert "TOPIC COMPLETE" not in SYSTEM_PROMPT
    assert res.topic == "student_details"
    assert res.fields["gender"] == "Female"


# ---- 1e: dependency_missing + startup agent import check -------------------
def test_dependency_missing_category_and_not_outage():
    assert chatbot_service._provider_failure_category(ImportError("missing dep")) == "dependency_missing"
    assert chatbot_service._provider_failure_category(ModuleNotFoundError("No module named 'x'")) == "dependency_missing"
    assert "dependency_missing" not in chatbot_service._OUTAGE_FAILURE_CATEGORIES
    assert chatbot_observability._safe_value("failure_category", "dependency_missing") == "dependency_missing"
    assert chatbot_observability._safe_value("agent_failure_category", "dependency_missing") == "dependency_missing"


@pytest.mark.asyncio
async def test_lifespan_logs_one_warning_when_agent_imports_fail_and_agent_mode_on(monkeypatch, caplog):
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")
    monkeypatch.setenv("AGENT_MODE", "shadow")
    monkeypatch.setattr(app_main, "engine", _make_fake_engine())
    monkeypatch.setattr(app_main, "get_storage_client", lambda: MagicMock())
    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: None)

    monkeypatch.setitem(sys.modules, "app.agent.agent", None)

    with caplog.at_level(logging.WARNING):
        async with app_main.lifespan(app_main.app):
            pass

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Agent imports unavailable" in r.message]
    assert len(warnings) == 1

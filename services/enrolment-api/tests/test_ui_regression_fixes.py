"""Regression tests for manual UI test fixes (previous_marks routing,
previous_school_name numeric rejection, single_word_name prompt clarity).

NOTE: Uses deterministic validators and scripted fake models only (no live LLM calls).
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import memory  # noqa: E402
from app.agent.agent import STATE_PROMPT_TEMPLATES, SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from app.services.chatbot_validation import (  # noqa: E402
    extract_self_intro_name,
    is_bare_numeric_value,
    merge_validated_fields,
    validate_field,
)


class _FakeModel(BaseChatModel):
    script: list[Any]
    seen: list[Any] = Field(default_factory=list)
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
        return "fake-ui-regression-model"


def _call(name: str, args: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": uuid4().hex[:12]}],
    )


def _say(text: str) -> AIMessage:
    return AIMessage(content=text)


class _Session:
    def __init__(self, topic: str = "academic_history", data: dict | None = None, history: list | None = None):
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = topic
        self.status = "active"
        self.application_data = dict(data or {})
        self.conversation_history = list(
            history or [{"role": "assistant", "content": "What were the previous marks or percentage?"}]
        )
        self.created_at = self.updated_at = datetime.now(timezone.utc)


class _DB:
    def __init__(self, session: _Session):
        self.session = session
        self.flushes = 0

    async def scalar(self, _stmt):
        return self.session

    async def flush(self):
        self.flushes += 1


def _use_fake_agent(monkeypatch, fake: _FakeModel) -> None:
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])


def _respond(session: _Session, text: str) -> dict[str, Any]:
    svc = chatbot_service.ChatbotService(_DB(session))
    return asyncio.run(svc._process_response(session.id, session.parent_id, text))


@pytest.fixture(autouse=True)
def _reset_mem():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


def test_previous_school_name_rejects_bare_numeric_values():
    for bad in ("-18", "- 18", "18", "+18", "-18%", "85%", "minus 18"):
        assert is_bare_numeric_value(bad) is True, bad
        res = validate_field("previous_school_name", bad)
        assert not res.valid and res.reason == "invalid_school_name", bad

    for ok in ("None", "PS 118", "St. Mary's 2nd School", "Lotus Public School"):
        assert is_bare_numeric_value(ok) is False, ok
        res = validate_field("previous_school_name", ok)
        assert res.valid and res.value == ok, ok


def test_merge_never_overwrites_declined_or_empty_school_with_negative_number():
    merged_declined, rej_declined = merge_validated_fields(
        {"previous_school_name": "None"},
        {"previous_school_name": "-18"},
        raw_input="-18",
    )
    assert merged_declined["previous_school_name"] == "None"
    assert rej_declined["previous_school_name"][1] == "invalid_school_name"

    merged_empty, rej_empty = merge_validated_fields(
        {},
        {"previous_school_name": "-18"},
        raw_input="-18",
    )
    assert "previous_school_name" not in merged_empty
    assert rej_empty["previous_school_name"][1] == "invalid_school_name"


def test_propose_fields_reroutes_bare_number_when_awaiting_previous_marks(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    ctx = AgentContext(
        fields={
            "student_full_name": "Aarav Test",
            "date_of_birth": "2015-04-12",
            "gender": "Male",
            "grade_applying_for": "Grade 5",
            "previous_school_name": "None",
            "previous_board": "None",
        },
        user_message="-18",
        topic="academic_history",
        awaiting_field="previous_marks",
        strict_field_validation=True,
    )
    propose = next(t for t in build_agent_tools(ctx) if t.name == "propose_fields")
    out = propose.invoke({"fields": {"previous_school_name": "-18"}, "evidence": "-18"})
    assert out["rejected"] == {"previous_marks": "negative_marks"}
    assert "previous_school_name" not in out["rejected"]
    assert ctx.fields["previous_school_name"] == "None"
    assert "previous_marks" not in ctx.fields


def test_e2e_awaiting_previous_marks_with_negative_and_unsigned_numbers(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    base_data = {
        "student_full_name": "Aarav Test",
        "date_of_birth": "2015-04-12",
        "gender": "Male",
        "nationality": "Indian",
        "grade_applying_for": "Grade 5",
        "previous_school_name": "None",
        "previous_board": "None",
        "_awaiting_field": "previous_marks",
    }

    # Case A: fake agent misproposes previous_school_name="-18"
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"previous_school_name": "-18"}, "evidence": "-18"}),
            _say("Marks cannot be negative. Please share valid marks or say none."),
        ]),
    )
    s_a = _Session(data=base_data)
    r_a = _respond(s_a, "-18")
    assert r_a["application_data"]["previous_school_name"] == "None"
    assert "previous_marks" not in r_a["application_data"]
    assert s_a.application_data["_awaiting_field"] == "previous_marks"
    assert "previous_school_name" not in s_a.application_data.get("_rejected_corrections", {})

    # Case B: fake agent makes zero tool calls (safety net)
    memory.reset_checkpointer()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Marks cannot be negative. Please share valid marks or say none.")]),
    )
    s_b = _Session(data=base_data)
    r_b = _respond(s_b, "-18")
    assert r_b["application_data"]["previous_school_name"] == "None"
    assert "previous_marks" not in r_b["application_data"]
    assert s_b.application_data["_awaiting_field"] == "previous_marks"

    # Case C: previous_school_name empty/absent and "-18" arrives
    memory.reset_checkpointer()
    empty_school_data = {k: v for k, v in base_data.items() if k != "previous_school_name"}
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"previous_school_name": "-18"}, "evidence": "-18"}),
            _say("Marks cannot be negative. Please share valid marks or say none."),
        ]),
    )
    s_c = _Session(data=empty_school_data)
    r_c = _respond(s_c, "-18")
    assert "previous_school_name" not in r_c["application_data"]
    assert "previous_marks" not in r_c["application_data"]
    assert s_c.application_data["_awaiting_field"] == "previous_marks"

    # Case D: bare unsigned "85" while awaiting previous_marks (even if misproposed as school name)
    memory.reset_checkpointer()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"previous_school_name": "85"}, "evidence": "85"}),
            _say("Thanks, I noted 85 as the previous marks."),
        ]),
    )
    s_d = _Session(data=base_data)
    r_d = _respond(s_d, "85")
    assert r_d["application_data"]["previous_marks"] == "85"
    assert r_d["application_data"]["previous_school_name"] == "None"


def test_single_word_name_confirmation_template_clarity_and_budget():
    tpl = STATE_PROMPT_TEMPLATES["pending_confirmation"]
    assert len(tpl.split()) < 60, f"Template too long: {len(tpl.split())} words"
    assert "child's full name" in tpl
    assert "parent/guardian" in tpl
    assert "surname or middle name" in tpl
    assert "parent/guardian" not in SYSTEM_PROMPT
    assert "single_word_name" not in SYSTEM_PROMPT

    ctx = AgentContext(
        user_message="Sam",
        topic="student_details",
        pending_confirmation={"field": "student_full_name", "value": "Sam", "reason": "single_word_name"},
    )
    fake = _FakeModel(script=[_say("Is Sam your child's full name?")])
    asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))
    sys_msg = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
    assert "PENDING CONFIRMATION (single_word_name): student_full_name='Sam'" in sys_msg


def test_invalid_school_name_in_observability_safe_codes():
    assert "invalid_school_name" in chatbot_observability._SAFE_CODES


def test_extract_self_intro_name_patterns():
    assert extract_self_intro_name("im hazel") == "Hazel"
    assert extract_self_intro_name("I'm Hazel") == "Hazel"
    assert extract_self_intro_name("I am Hazel") == "Hazel"
    assert extract_self_intro_name("my name is Hazel") == "Hazel"
    assert extract_self_intro_name("hi im hazel") == "Hazel"
    assert extract_self_intro_name("My name is Priya Sharma") == "Priya Sharma"

    for non_intro in (
        "Hazel",
        "I am applying for Grade 5",
        "I'm here for admission",
        "I'm Ravi, my son's name is Aarav",
        "im fine",
    ):
        assert extract_self_intro_name(non_intro) is None, non_intro


@pytest.mark.parametrize("topic", ["welcome", "student_details"])
def test_im_hazel_triggers_confirm_child_vs_parent_and_does_not_save(monkeypatch, topic):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    base_data = {"_awaiting_field": "student_full_name"}
    init_history = [{"role": "assistant", "content": "What is your child's full name?"}]

    # Case 1: zero tool calls -> turn_signal rendered, nothing saved or staged as single_word_name
    fake_zero = _FakeModel(script=[_say("Is Hazel your name or your child's name?")])
    _use_fake_agent(monkeypatch, fake_zero)
    s1 = _Session(topic=topic, data=base_data, history=init_history)
    r1 = _respond(s1, "im hazel")
    sys1 = next(str(m.content) for m in fake_zero.seen[0] if isinstance(m, SystemMessage))
    assert "TURN SIGNAL (confirm_child_vs_parent_name): name='Hazel' is not saved." in sys1
    assert "student_full_name" not in r1["application_data"]
    assert "_pending_confirmation" not in s1.application_data
    assert s1.application_data["_awaiting_field"] == "student_full_name"

    # Case 2: model erroneously proposes student_full_name="Hazel" -> rejected as parent_name_not_student_name
    memory.reset_checkpointer()
    seen_rejections: dict[str, str] = {}
    orig_run = agent_mod.run_agent_turn

    async def capture_run(ctx, sid, hist, **kw):
        res = await orig_run(ctx, sid, hist, **kw)
        seen_rejections.update(ctx.rejections)
        return res

    monkeypatch.setattr(agent_mod, "run_agent_turn", capture_run)
    fake_err = _FakeModel(script=[
        _call("propose_fields", {"fields": {"student_full_name": "Hazel"}, "evidence": "im hazel"}),
        _say("Is Hazel your name or your child's name? If it's your child's, is there a surname?"),
    ])
    _use_fake_agent(monkeypatch, fake_err)
    s2 = _Session(topic=topic, data=base_data, history=init_history)
    r2 = _respond(s2, "im hazel")
    sys2 = next(str(m.content) for m in fake_err.seen[0] if isinstance(m, SystemMessage))
    assert "TURN SIGNAL (confirm_child_vs_parent_name): name='Hazel' is not saved." in sys2
    assert seen_rejections.get("student_full_name") == "parent_name_not_student_name"
    assert "student_full_name" not in r2["application_data"]
    assert "_pending_confirmation" not in s2.application_data
    assert s2.application_data["_awaiting_field"] == "student_full_name"


def test_confirm_child_vs_parent_template_budget_and_safe_code():
    tpl = STATE_PROMPT_TEMPLATES["turn_signal_confirm_child_vs_parent"]
    assert len(tpl.split()) < 60, f"Template too long: {len(tpl.split())} words"
    assert "confirm_child_vs_parent_name" not in SYSTEM_PROMPT
    assert "confirm_child_vs_parent_name" in chatbot_observability._SAFE_CODES

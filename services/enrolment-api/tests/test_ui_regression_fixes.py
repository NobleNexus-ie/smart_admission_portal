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
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import memory  # noqa: E402
from app.agent.agent import STATE_PROMPT_TEMPLATES, SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext, _state_snapshot, build_agent_tools  # noqa: E402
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


def test_marks_routing_is_llm_driven_with_snapshot_and_prompt_context(monkeypatch):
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
        user_message="its -16",
        topic="academic_history",
        awaiting_field="previous_marks",
        strict_field_validation=True,
    )
    snap = _state_snapshot(ctx)
    assert snap["current_topic"] == "academic_history"
    assert snap["awaiting_field"] == "previous_marks"
    assert snap["filled_in_topic"] == {
        "grade_applying_for": "Grade 5",
        "previous_school_name": "None",
        "previous_board": "None",
    }

    fake = _FakeModel(script=[_say("Marks cannot be negative. Please share valid marks or say none.")])
    asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))
    sys_msg = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
    assert "CURRENT TOPIC: academic_history" in sys_msg
    assert "AWAITING FIELD: previous_marks" in sys_msg
    assert "'previous_school_name': 'None'" in sys_msg
    assert "'previous_board': 'None'" in sys_msg

    # propose_fields must NOT silently reroute previous_school_name into previous_marks
    propose = next(t for t in build_agent_tools(ctx) if t.name == "propose_fields")
    out = propose.invoke({"fields": {"previous_school_name": "-16"}, "evidence": "its -16"})
    assert out["rejected"] == {"previous_school_name": "invalid_school_name"}
    assert "previous_marks" not in out["rejected"]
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
    base_fields = {k: v for k, v in base_data.items() if not k.startswith("_")}

    # Pre-model detector must not hijack natural marks replies via regex/phrase stripping
    for msg in ("its -16", "sorry its 90"):
        assert (
            chatbot_service._compute_pre_model_finding(
                msg,
                before=base_fields,
                awaiting_field="previous_marks",
                existing_pending=None,
                confirm_single_word_name=False,
                strict_validation=True,
            )
            is None
        )

    # Case A: "its -16" while awaiting previous_marks -> LLM proposes previous_marks="-16"
    seen_rejections: dict[str, str] = {}
    orig_run = agent_mod.run_agent_turn

    async def capture_run(ctx, sid, hist, **kw):
        res = await orig_run(ctx, sid, hist, **kw)
        seen_rejections.update(ctx.rejections)
        return res

    monkeypatch.setattr(agent_mod, "run_agent_turn", capture_run)
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"previous_marks": "-16"}, "evidence": "its -16"}),
            _say("Marks cannot be negative. Please share valid marks or say none."),
        ]),
    )
    s_a = _Session(data=base_data)
    r_a = _respond(s_a, "its -16")
    assert seen_rejections == {"previous_marks": "negative_marks"}
    assert "previous_school_name" not in seen_rejections
    assert r_a["application_data"]["previous_school_name"] == "None"
    assert "previous_marks" not in r_a["application_data"]
    assert s_a.application_data["_awaiting_field"] == "previous_marks"
    assert "previous_school_name" not in s_a.application_data.get("_rejected_corrections", {})

    # Case B: "sorry its 90" while awaiting previous_marks -> updates marks, preserves school/board
    memory.reset_checkpointer()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"previous_marks": "90"}, "evidence": "sorry its 90"}),
            _say("Thanks, I noted 90 as the previous marks."),
        ]),
    )
    s_b = _Session(data=base_data)
    r_b = _respond(s_b, "sorry its 90")
    assert r_b["application_data"]["previous_marks"] == "90"
    assert r_b["application_data"]["previous_school_name"] == "None"
    assert r_b["application_data"]["previous_board"] == "None"
    assert r_b["current_topic"] == "additional_info"
    assert s_b.application_data["_awaiting_field"] == "emergency_contact_name"

    # Case C: zero-tool-call turn on "its -16" -> safety net must not hijack into previous_school_name
    memory.reset_checkpointer()
    seen_rejections.clear()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Marks cannot be negative. Please share valid marks or say none.")]),
    )
    s_c = _Session(data=base_data)
    r_c = _respond(s_c, "its -16")
    assert "previous_school_name" not in seen_rejections
    assert "previous_school_name" not in s_c.application_data.get("_rejected_corrections", {})
    assert r_c["application_data"]["previous_school_name"] == "None"
    assert "previous_marks" not in r_c["application_data"]
    assert s_c.application_data["_awaiting_field"] == "previous_marks"

    # Case D: validate_field("previous_marks", ...) domain checks under strict mode
    for ok_val in ("90", "90%", "N/A"):
        vr = validate_field("previous_marks", ok_val)
        assert vr.valid and vr.value == ok_val, ok_val
    vr_neg = validate_field("previous_marks", "-16")
    assert not vr_neg.valid and vr_neg.reason == "negative_marks"
    vr_high = validate_field("previous_marks", "150%")
    assert not vr_high.valid and vr_high.reason == "marks_out_of_range"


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


def test_resh_to_reshma_keeps_student_full_name_unsaved_with_structured_note(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # Direct tool check: "my child name is resh" -> "reshma"
    ctx = AgentContext(
        fields={},
        user_message="my child name is resh",
        topic="student_details",
        awaiting_field="student_full_name",
        confirm_single_word_name=True,
        strict_field_validation=True,
    )
    propose = next(t for t in build_agent_tools(ctx) if t.name == "propose_fields")
    out1 = propose.invoke({"fields": {"student_full_name": "Resh"}, "evidence": "my child name is resh"})
    assert out1["ok"] is True
    assert out1["accepted"] == {}
    assert out1["saved"] is False
    assert "NOT SAVED YET" in out1["confirmation_required_note"]
    assert "Resh" in out1["confirmation_required_note"]
    assert ctx.pending_confirmation == {
        "field": "student_full_name",
        "value": "Resh",
        "reason": "single_word_name",
    }

    ctx.user_message = "reshma"
    ctx.needs_confirmation.clear()
    out2 = propose.invoke({"fields": {"student_full_name": "Reshma"}, "evidence": "reshma"})
    assert out2["ok"] is True
    assert out2["accepted"] == {}
    assert out2["saved"] is False
    assert "NOT SAVED YET" in out2["confirmation_required_note"]
    assert "Reshma" in out2["confirmation_required_note"]
    assert "student_full_name" not in ctx.fields
    assert ctx.pending_confirmation == {
        "field": "student_full_name",
        "value": "Reshma",
        "reason": "single_word_name",
    }

    # End-to-end via _respond
    memory.reset_checkpointer()
    s = _Session(
        topic="student_details",
        data={"_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "What is your child's full name?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"student_full_name": "Resh"}, "evidence": "my child name is resh"}),
            _say("Is Resh your child's full name or is there a surname?"),
            _call("propose_fields", {"fields": {"student_full_name": "Reshma"}, "evidence": "reshma"}),
            _say("Is Reshma your child's full name or is there a surname?"),
        ]),
    )
    r1 = _respond(s, "my child name is resh")
    assert "student_full_name" not in r1["application_data"]
    assert s.application_data["_pending_confirmation"]["value"] == "Resh"

    r2 = _respond(s, "reshma")
    assert "student_full_name" not in r2["application_data"]
    assert s.application_data["_pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Reshma",
        "reason": "single_word_name",
    }


def test_no_bogus_single_word_name_staging_on_gender_or_emergency_contact(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    s = _Session(
        topic="student_details",
        data={"date_of_birth": "2007-07-07", "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "What is your child's gender?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"gender": "female"}, "evidence": "female"}),
            _say("I've recorded female. Could you confirm your child's full name?"),
        ]),
    )
    r_gender = _respond(s, "female")
    assert r_gender["application_data"]["gender"] == "Female"
    assert "student_full_name" not in r_gender["application_data"]
    assert "_pending_confirmation" not in s.application_data

    memory.reset_checkpointer()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"emergency_contact_name": "Sam"}, "evidence": "sam"}),
            _say("I've noted Sam as the emergency contact. What is your child's full name?"),
        ]),
    )
    r_ec = _respond(s, "sam")
    assert r_ec["application_data"]["emergency_contact_name"] == "Sam"
    assert "student_full_name" not in r_ec["application_data"]
    assert "_pending_confirmation" not in s.application_data

    # Zero-tool-call safety net still stages when awaiting_field is student_full_name.
    memory.reset_checkpointer()
    s_zero = _Session(
        topic="student_details",
        data={"_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "What is your child's full name?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Is Sam your child's full name?")]),
    )
    _respond(s_zero, "sam")
    assert s_zero.application_data["_pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Sam",
        "reason": "single_word_name",
    }


def test_state_snapshot_surfaces_nationality_after_gender():
    ctx = AgentContext(
        fields={"student_full_name": "Reshma Devi", "date_of_birth": "2007-07-07"},
        user_message="female",
        topic="student_details",
        strict_field_validation=True,
    )
    propose = next(t for t in build_agent_tools(ctx) if t.name == "propose_fields")
    out = propose.invoke({"fields": {"gender": "female"}, "evidence": "female"})
    assert out["topic"] == "student_details"
    assert out["missing_in_topic"] == ["nationality"]
    assert out["current_topic_remaining"] == ["nationality"]
    assert out["next_field"] == "nationality"
    assert out["next_field_required_before_advancing"] == "nationality"
    assert "grade_applying_for" in out["future_topic_missing_required"]
    assert "nationality" not in out["future_topic_missing_required"]
    assert "nationality" in out["ask_next_instruction"]


def test_state_snapshot_surfaces_previous_school_name_after_grade_applying_for():
    ctx = AgentContext(
        fields={
            "student_full_name": "Reshma Devi",
            "date_of_birth": "2007-07-07",
            "gender": "Female",
            "nationality": "Indian",
        },
        user_message="5th grade",
        topic="academic_history",
        strict_field_validation=True,
    )
    propose = next(t for t in build_agent_tools(ctx) if t.name == "propose_fields")
    out = propose.invoke({"fields": {"grade_applying_for": "Grade 5"}, "evidence": "5th grade"})
    assert out["topic"] == "academic_history"
    assert out["missing_in_topic"] == ["previous_school_name", "previous_board", "previous_marks"]
    assert out["current_topic_remaining"] == ["previous_school_name", "previous_board", "previous_marks"]
    assert out["next_field"] == "previous_school_name"
    assert out["next_field_required_before_advancing"] == "previous_school_name"
    assert "emergency_contact_name" in out["future_topic_missing_required"]
    assert "previous_school_name" in out["ask_next_instruction"]


def test_flag_off_parity_for_single_word_name_and_state_snapshot(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", False)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", False)

    ctx_snap = AgentContext(
        fields={"student_full_name": "Reshma Devi", "date_of_birth": "2007-07-07", "gender": "Female"},
        topic="student_details",
        strict_field_validation=False,
    )
    snap = _state_snapshot(ctx_snap)
    for key in (
        "current_topic",
        "awaiting_field",
        "filled_in_topic",
        "current_topic_remaining",
        "future_topic_missing_required",
        "next_field_required_before_advancing",
        "ask_next_instruction",
    ):
        assert key not in snap

    # confirm_single_word_name=True with strict_field_validation=False omits saved/note.
    ctx_confirm_only = AgentContext(
        fields={},
        user_message="my child name is resh",
        topic="student_details",
        awaiting_field="student_full_name",
        confirm_single_word_name=True,
        strict_field_validation=False,
    )
    propose_confirm = next(t for t in build_agent_tools(ctx_confirm_only) if t.name == "propose_fields")
    out_confirm = propose_confirm.invoke({"fields": {"student_full_name": "Resh"}, "evidence": "my child name is resh"})
    assert out_confirm["ok"] is True
    assert "saved" not in out_confirm
    assert "confirmation_required_note" not in out_confirm

    # Both flags False: saves "Resh" directly without pending_confirmation.
    ctx_off = AgentContext(
        fields={},
        user_message="my child name is resh",
        topic="student_details",
        awaiting_field="student_full_name",
        confirm_single_word_name=False,
        strict_field_validation=False,
    )
    propose_off = next(t for t in build_agent_tools(ctx_off) if t.name == "propose_fields")
    out_off = propose_off.invoke({"fields": {"student_full_name": "Resh"}, "evidence": "my child name is resh"})
    assert out_off["ok"] is True
    assert out_off["accepted"] == {"student_full_name": "Resh"}
    assert ctx_off.pending_confirmation is None


def test_decline_previous_marks_then_sam_saves_emergency_contact_on_first_try(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    s = _Session(
        topic="academic_history",
        data={
            "student_full_name": "Kriti Sanon",
            "date_of_birth": "2006-11-08",
            "gender": "Female",
            "nationality": "Russian",
            "grade_applying_for": "Grade 7",
            "previous_school_name": "St. Anna",
            "previous_board": "ICSE",
            "_awaiting_field": "previous_marks",
        },
        history=[{"role": "assistant", "content": "What were the previous marks or percentage?"}],
    )

    # Turn 1: "-19" rejected as negative_marks, populating the LangGraph checkpointer.
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"previous_marks": "-19"}, "evidence": "-19"}),
            _say("Marks cannot be negative. Please share valid marks or say no."),
        ]),
    )
    r1 = _respond(s, "-19")
    assert "previous_marks" not in r1["application_data"]
    assert s.application_data["_awaiting_field"] == "previous_marks"

    # Turn 2: "no" handled out-of-band by pre-agent is_skip -> declines previous_marks & advances.
    r2 = _respond(s, "no")
    assert r2["application_data"]["previous_marks"] == "None"
    assert r2["current_topic"] == "additional_info"
    assert r2["awaiting_field"] == "emergency_contact_name"

    # Direct check: decline_optional refuses re-declining an already-set optional field in strict mode.
    ctx_dup = AgentContext(
        fields=dict(r2["application_data"]),
        user_message="no",
        topic="additional_info",
        awaiting_field="emergency_contact_name",
        strict_field_validation=True,
    )
    decline_tool = next(t for t in build_agent_tools(ctx_dup) if t.name == "decline_optional")
    dup_out = decline_tool.invoke({"field": "previous_marks", "evidence": "no"})
    assert dup_out["ok"] is False
    assert dup_out["error"]["code"] == "already_set"

    # Turn 3: "sam" -> checkpointer MUST receive synced "no" + emergency_contact_name prompt before "sam".
    fake_t3 = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_name": "Sam"}, "evidence": "sam"}),
        _say("Thanks! What is the emergency contact phone number?"),
    ])
    _use_fake_agent(monkeypatch, fake_t3)
    r3 = _respond(s, "sam")

    seen_t3 = fake_t3.seen[0]
    sys_t3 = next(str(m.content) for m in seen_t3 if isinstance(m, SystemMessage))
    assert "CURRENT TOPIC: additional_info" in sys_t3
    assert "AWAITING FIELD: emergency_contact_name" in sys_t3

    conv_pairs = [
        ("user" if isinstance(m, HumanMessage) else "assistant", str(m.content))
        for m in seen_t3
        if isinstance(m, HumanMessage) or (isinstance(m, AIMessage) and not m.tool_calls and str(m.content).strip())
    ]
    assert ("user", "no") in conv_pairs
    no_idx = conv_pairs.index(("user", "no"))
    assert no_idx + 1 < len(conv_pairs)
    assert conv_pairs[no_idx + 1][0] == "assistant"
    assert "emergency contact" in conv_pairs[no_idx + 1][1].lower()
    assert conv_pairs[-1] == ("user", "sam")

    assert r3["application_data"]["emergency_contact_name"] == "Sam"
    assert r3["application_data"]["previous_marks"] == "None"
    assert r3["awaiting_field"] == "emergency_contact_phone"


def test_russian_nationality_irish_phone_region_mismatch_confirms_cleanly(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    base_data = {
        "student_full_name": "Kriti Sanon",
        "date_of_birth": "2006-11-08",
        "gender": "Female",
        "nationality": "Russian",
        "grade_applying_for": "Grade 7",
        "previous_school_name": "St. Anna",
        "previous_board": "ICSE",
        "previous_marks": "None",
        "emergency_contact_name": "Sam",
        "_awaiting_field": "emergency_contact_phone",
    }

    # Variant A: confirmation turn calls propose_fields
    s_a = _Session(
        topic="additional_info",
        data=dict(base_data),
        history=[{"role": "assistant", "content": "What is the emergency contact phone number?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"emergency_contact_phone": "+353878798299"}, "evidence": "+353878798299"}),
            _say("That looks like an Ireland (+353) number while nationality is Russian (+7). Please confirm."),
            _call("propose_fields", {"fields": {"emergency_contact_phone": "+353878798299"}, "evidence": "Yes, keep +353878798299"}),
            _say("Saved! Does your child have any medical conditions?"),
        ]),
    )
    r1_a = _respond(s_a, "+353878798299")
    assert "emergency_contact_phone" not in r1_a["application_data"]
    assert r1_a["pending_confirmation"] == {
        "e164": "+353878798299",
        "field": "emergency_contact_phone",
        "value": "+353878798299",
        "reason": "phone_region_mismatch",
        "nationality": "Russian",
        "phone_region": "IE",
        "nationality_region": "RU",
        "phone_country_code": "+353",
        "nationality_country_code": "+7",
    }
    r2_a = _respond(s_a, "Yes, keep +353878798299")
    assert r2_a["application_data"]["emergency_contact_phone"] == "+353878798299"
    assert "pending_confirmation" not in r2_a
    assert "_pending_confirmation" not in s_a.application_data
    assert r2_a["awaiting_field"] == "medical_conditions"

    # Variant B: confirmation turn makes zero tool calls (commit gate confirms cleanly)
    memory.reset_checkpointer()
    s_b = _Session(
        topic="additional_info",
        data=dict(base_data),
        history=[{"role": "assistant", "content": "What is the emergency contact phone number?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"emergency_contact_phone": "+353878798299"}, "evidence": "+353878798299"}),
            _say("Please confirm +353878798299."),
            _say("Saved! Does your child have any medical conditions?"),
        ]),
    )
    r1_b = _respond(s_b, "+353878798299")
    assert r1_b["pending_confirmation"]["reason"] == "phone_region_mismatch"
    r2_b = _respond(s_b, "Yes, keep +353878798299")
    assert r2_b["application_data"]["emergency_contact_phone"] == "+353878798299"
    assert "pending_confirmation" not in r2_b
    assert "_pending_confirmation" not in s_b.application_data
    assert r2_b["awaiting_field"] == "medical_conditions"


def test_welcome_greeting_includes_child_selection_context_and_hint(monkeypatch):
    tpl = STATE_PROMPT_TEMPLATES["welcome_child_selection"]
    assert len(tpl.split()) < 40, f"Template too long: {len(tpl.split())} words"
    assert "welcome_child_selection" not in SYSTEM_PROMPT
    assert "Awaiting child selection" not in SYSTEM_PROMPT

    saved = ["Aarav Sharma", "Meera Sharma"]

    # _state_snapshot exposes awaiting_child_selection on welcome/student_details with saved children only
    snap_welcome = _state_snapshot(AgentContext(topic="welcome", saved_children=saved))
    assert snap_welcome["awaiting_child_selection"] is True
    assert snap_welcome["saved_children_count"] == 2
    assert snap_welcome["saved_children"] == saved

    snap_sd = _state_snapshot(AgentContext(topic="student_details", saved_children=saved))
    assert snap_sd["awaiting_child_selection"] is True

    for inactive_ctx in (
        AgentContext(topic="welcome", saved_children=[]),
        AgentContext(topic="welcome", saved_children=saved, skip_child_match=True),
        AgentContext(topic="welcome", saved_children=saved, fields={"student_full_name": "Aarav Sharma"}),
        AgentContext(topic="academic_history", saved_children=saved),
    ):
        assert "awaiting_child_selection" not in _state_snapshot(inactive_ctx)

    # run_agent_turn includes the hint on greeting turns ("hi", "helo")
    for greeting in ("hi", "helo"):
        fake = _FakeModel(script=[_say("Hi! Would you like to pick Aarav Sharma, Meera Sharma, or add a new child?")])
        asyncio.run(
            run_agent_turn(
                AgentContext(topic="welcome", user_message=greeting, saved_children=saved),
                uuid4(),
                [],
                model=fake,
            )
        )
        sys_msg = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
        assert "Awaiting child selection (2 saved: Aarav Sharma, Meera Sharma)." in sys_msg
        assert "How can I assist you today?" in sys_msg

    # End-to-end _respond in AGENT_MODE=on passes _children names and preserves reply verbatim
    memory.reset_checkpointer()
    reply = "Hey there! Which child should we apply for — Aarav Sharma, Meera Sharma, or a new child?"
    fake_e2e = _FakeModel(script=[_say(reply)])
    _use_fake_agent(monkeypatch, fake_e2e)
    s = _Session(
        topic="welcome",
        data={
            "_children": [
                {"id": "c1", "name": "Aarav Sharma"},
                {"id": "c2", "name": "Meera Sharma"},
            ]
        },
        history=[{"role": "assistant", "content": "Hi! Which child would you like to apply for?"}],
    )
    resp = _respond(s, "helo")
    sys_e2e = next(str(m.content) for m in fake_e2e.seen[0] if isinstance(m, SystemMessage))
    assert "Awaiting child selection (2 saved: Aarav Sharma, Meera Sharma)." in sys_e2e
    assert resp["application_data"] == {}
    assert resp["message"] == reply


def test_new_child_persists_skip_child_match_and_hides_children_before_name_saved(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    saved_children = [
        {"id": "c1", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"},
        {"id": "c2", "name": "Meera Sharma", "dob": "2017-08-19", "gender": "Female"},
    ]
    s = _Session(
        topic="welcome",
        data={"_children": saved_children, "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Hi! Would you like to select a saved child or add a new child?"}],
    )
    svc = chatbot_service.ChatbotService(_DB(s))
    init_resp = svc._session_to_response(s)
    assert len(init_resp["children"]) == 2
    assert init_resp["skip_child_match"] is False

    # Turn 1: parent types "new child" -> skip_child_match persisted, children cleared, reply verbatim
    new_child_reply = "Sure! Let's add a new child. What is your child's full name?"
    fake_t1 = _FakeModel(script=[_say(new_child_reply)])
    _use_fake_agent(monkeypatch, fake_t1)
    r1 = _respond(s, "new child")
    sys_t1 = next(str(m.content) for m in fake_t1.seen[0] if isinstance(m, SystemMessage))
    assert "Awaiting child selection" not in sys_t1
    assert s.application_data["_skip_child_match"] is True
    assert r1["skip_child_match"] is True
    assert r1["children"] == []
    assert r1["current_topic"] == "student_details"
    assert r1["awaiting_field"] == "student_full_name"
    assert r1["message"] == new_child_reply

    # Turn 2: parent enters single-word name "jenner" -> still unsaved, card stays hidden
    fake_t2 = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Jenner"}, "evidence": "jenner"}),
            _say("Is Jenner your child's full name, or is there a surname or middle name?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_t2)
    r2 = _respond(s, "jenner")
    assert "student_full_name" not in r2["application_data"]
    assert s.application_data["_skip_child_match"] is True
    assert r2["skip_child_match"] is True
    assert r2["children"] == []

    # Turn 3: parent confirms "yes" -> name saved, card remains hidden
    fake_t3 = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Jenner"}, "evidence": "yes"}),
            _say("Great! What is Jenner's date of birth?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_t3)
    r3 = _respond(s, "yes")
    assert r3["application_data"]["student_full_name"] == "Jenner"
    assert r3["skip_child_match"] is True
    assert r3["children"] == []
    assert r3["awaiting_field"] == "date_of_birth"


def test_structured_new_child_tool_call_and_limit_hit_rollback(monkeypatch):
    saved_children = [{"id": "c1", "name": "Aarav Sharma"}]
    s = _Session(
        topic="welcome",
        data={"_children": saved_children, "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Would you like to apply for a saved child or someone new?"}],
    )
    reply = "Of course! What is the new child's full name?"
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {}, "new_child": True, "evidence": "someone else today"}),
                _say(reply),
            ]
        ),
    )
    resp = _respond(s, "someone else today")
    assert s.application_data["_skip_child_match"] is True
    assert resp["skip_child_match"] is True
    assert resp["children"] == []
    assert resp["current_topic"] == "student_details"
    assert resp["message"] == reply

    # Verify limit-hit rolls back ctx.skip_child_match
    monkeypatch.setattr(get_settings(), "AGENT_MAX_TOOL_CALLS", 1)
    ctx_rb = AgentContext(
        topic="welcome",
        saved_children=["Aarav Sharma"],
        user_message="someone else today",
        skip_child_match=False,
    )
    fake_rb = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {}, "new_child": True, "evidence": "someone else today"}),
            _call("get_application_state", {}),
            _say("Done."),
        ]
    )
    res_rb = asyncio.run(run_agent_turn(ctx_rb, uuid4(), [], model=fake_rb))
    assert res_rb.limit_hit is True
    assert ctx_rb.skip_child_match is False


def test_new_child_command_resume_and_bare_no_behavior(monkeypatch):
    saved_children = [{"id": "c1", "name": "Aarav Sharma"}]

    # __new_child__ sets skip_child_match and persists across resume_session
    s_cmd = _Session(
        topic="welcome",
        data={
            "_parent_context": {"name": "Test Parent"},
            "_children": saved_children,
            "_awaiting_field": "student_full_name",
        },
    )
    r_cmd = _respond(s_cmd, "__new_child__")
    assert s_cmd.application_data["_skip_child_match"] is True
    assert r_cmd["skip_child_match"] is True
    assert r_cmd["children"] == []

    svc = chatbot_service.ChatbotService(_DB(s_cmd))
    r_resume = asyncio.run(svc._resume_session(s_cmd.id, s_cmd.parent_id))
    assert r_resume["skip_child_match"] is True
    assert r_resume["children"] == []

    # Bare "no" must NOT falsely set _skip_child_match
    memory.reset_checkpointer()
    s_no = _Session(
        topic="welcome",
        data={"_children": saved_children, "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Would you like to select Aarav Sharma or add a new child?"}],
    )
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say("Would you like to add a new child instead?")]))
    r_no = _respond(s_no, "no")
    assert not s_no.application_data.get("_skip_child_match")
    assert r_no["skip_child_match"] is False
    assert len(r_no["children"]) == 1


def test_new_child_tool_hint_not_in_system_prompt_and_conditional():
    tpl = STATE_PROMPT_TEMPLATES["new_child_tool_hint"]
    assert tpl not in SYSTEM_PROMPT
    assert "new_child" not in SYSTEM_PROMPT

    fake_on = _FakeModel(script=[_say("ok")])
    asyncio.run(
        run_agent_turn(
            AgentContext(
                topic="welcome",
                user_message="hi",
                saved_children=["Aarav Sharma"],
                skip_child_match=False,
            ),
            uuid4(),
            [],
            model=fake_on,
        )
    )
    sys_on = next(str(m.content) for m in fake_on.seen[0] if isinstance(m, SystemMessage))
    assert tpl in sys_on

    fake_off = _FakeModel(script=[_say("ok")])
    asyncio.run(
        run_agent_turn(
            AgentContext(
                topic="welcome",
                user_message="hi",
                saved_children=["Aarav Sharma"],
                skip_child_match=True,
            ),
            uuid4(),
            [],
            model=fake_off,
        )
    )
    sys_off = next(str(m.content) for m in fake_off.seen[0] if isinstance(m, SystemMessage))
    assert tpl not in sys_off


def test_welcome_helo_then_yes_keeps_child_selection_and_never_opens_dob_picker(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    tpl = STATE_PROMPT_TEMPLATES["welcome_child_selection"]
    assert len(tpl.split()) < 40, f"Template too long: {len(tpl.split())} words"
    assert "yes" in tpl.lower()
    assert tpl not in SYSTEM_PROMPT
    assert "welcome_child_selection" not in SYSTEM_PROMPT

    saved_children = [
        {"id": "c1", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"},
        {"id": "c2", "name": "Meera Sharma", "dob": "2017-08-19", "gender": "Female"},
    ]
    s = _Session(
        topic="student_details",
        data={"_children": saved_children, "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Hi! Would you like to select a saved child or add a new child?"}],
    )
    svc = chatbot_service.ChatbotService(_DB(s))
    init_resp = svc._session_to_response(s)
    assert init_resp["awaiting_child_selection"] is True
    assert init_resp["awaiting_field"] is None
    assert init_resp["completeness"] == 0
    assert len(init_resp["children"]) == 2

    # Turn 1: "helo" (zero tool calls) must not stage a single-word name confirmation
    helo_reply = "Hello! Would you like to apply for Aarav Sharma, Meera Sharma, or add a new child?"
    fake_t1 = _FakeModel(script=[_say(helo_reply)])
    _use_fake_agent(monkeypatch, fake_t1)
    r1 = _respond(s, "helo")
    assert r1["awaiting_child_selection"] is True
    assert r1["application_data"] == {}
    assert "_pending_confirmation" not in s.application_data
    assert r1["completeness"] == 0
    assert r1["awaiting_field"] is None
    assert len(r1["children"]) == 2
    assert r1["skip_child_match"] is False
    assert r1["message"] == helo_reply

    # Turn 2: ambiguous "yes" right after "helo" (zero tool calls) keeps awaiting_child_selection
    yes_reply = "Could you please clarify — would you like to select Aarav Sharma, Meera Sharma, or add a new child?"
    fake_t2 = _FakeModel(script=[_say(yes_reply)])
    _use_fake_agent(monkeypatch, fake_t2)
    r2 = _respond(s, "yes")
    assert r2["awaiting_child_selection"] is True
    assert "student_full_name" not in r2["application_data"]
    assert "_pending_confirmation" not in s.application_data
    assert r2["completeness"] == 0
    assert r2["awaiting_field"] is None
    assert len(r2["children"]) == 2
    assert r2["skip_child_match"] is False
    assert r2["message"] == yes_reply
    sys_t2 = next(str(m.content) for m in fake_t2.seen[0] if isinstance(m, SystemMessage))
    assert "Awaiting child selection (2 saved: Aarav Sharma, Meera Sharma)." in sys_t2
    assert "yes" in sys_t2.lower()

    # Adversarial check: model tries to propose "Yes" as student_full_name -> rejected
    fake_adv = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Yes"}, "evidence": "yes"}),
            _say(yes_reply),
        ]
    )
    _use_fake_agent(monkeypatch, fake_adv)
    r_adv = _respond(s, "yes")
    assert r_adv["awaiting_child_selection"] is True
    assert r_adv["application_data"] == {}
    assert "_pending_confirmation" not in s.application_data
    assert r_adv["completeness"] == 0
    assert r_adv["awaiting_field"] is None

    # Adversarial check: model tries new_child=True on ambiguous "yes" -> rejected
    fake_adv_new = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Yes"}, "new_child": True, "evidence": "yes"}),
            _say(yes_reply),
        ]
    )
    _use_fake_agent(monkeypatch, fake_adv_new)
    r_adv_new = _respond(s, "yes")
    assert r_adv_new["skip_child_match"] is False
    assert r_adv_new["awaiting_child_selection"] is True
    assert r_adv_new["application_data"] == {}
    assert "_pending_confirmation" not in s.application_data
    assert r_adv_new["completeness"] == 0
    assert r_adv_new["awaiting_field"] is None

    # Unlisted greeting typo ("heloo") when bot replies with saved-child list must not stage
    fake_heloo = _FakeModel(script=[_say(helo_reply)])
    _use_fake_agent(monkeypatch, fake_heloo)
    r_heloo = _respond(s, "heloo")
    assert r_heloo["awaiting_child_selection"] is True
    assert "_pending_confirmation" not in s.application_data
    assert r_heloo["completeness"] == 0
    assert r_heloo["awaiting_field"] is None

    # Confirming "new child" exits child selection -> awaiting_field is student_full_name (not DOB)
    fake_new = _FakeModel(script=[_say("Sure! What is your new child's full name?")])
    _use_fake_agent(monkeypatch, fake_new)
    r_new = _respond(s, "new child")
    assert r_new["skip_child_match"] is True
    assert r_new["awaiting_child_selection"] is False
    assert r_new["children"] == []
    assert r_new["awaiting_field"] == "student_full_name"

    # Only after student_full_name is saved does awaiting_field become date_of_birth
    fake_name = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Aarav Patel"}, "evidence": "Aarav Patel"}),
            _say("Great! What is Aarav Patel's date of birth?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_name)
    r_name = _respond(s, "Aarav Patel")
    assert r_name["application_data"]["student_full_name"] == "Aarav Patel"
    assert r_name["awaiting_child_selection"] is False
    assert r_name["awaiting_field"] == "date_of_birth"


def test_welcome_hello_then_ahaan_stages_and_confirms_new_child_opening_dob_picker(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    saved_children = [
        {"id": "c1", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"},
        {"id": "c2", "name": "Hema", "dob": "2017-08-19", "gender": "Female"},
        {"id": "c3", "name": "Arjun", "dob": "2016-01-10", "gender": "Male"},
    ]

    def _new_session():
        return _Session(
            topic="student_details",
            data={"_children": list(saved_children), "_awaiting_field": "student_full_name"},
            history=[{"role": "assistant", "content": "Hi! Which child would you like to apply for?"}],
        )

    # Sub-scenario A: LLM calls propose_fields(fields={"student_full_name": "Ahaan"}, new_child=True)
    s_a = _new_session()
    hello_reply = "Hello! Would you like to apply for Aarav Sharma, Hema, Arjun, or add a new child?"
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say(hello_reply)]))
    r1_a = _respond(s_a, "hello")
    assert r1_a["awaiting_child_selection"] is True
    assert r1_a["awaiting_field"] is None
    assert r1_a["completeness"] == 0
    assert "_pending_confirmation" not in s_a.application_data

    memory.reset_checkpointer()
    fake_a2 = _FakeModel(
        script=[
            _call(
                "propose_fields",
                {"fields": {"student_full_name": "Ahaan"}, "new_child": True, "evidence": "ahaan"},
            ),
            _say("Got it, we'll add Ahaan as a new child! Is Ahaan their full name, or is there a surname?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_a2)
    r2_a = _respond(s_a, "ahaan")
    sys_a2 = next(str(m.content) for m in fake_a2.seen[0] if isinstance(m, SystemMessage))
    assert STATE_PROMPT_TEMPLATES["new_child_tool_hint"] in sys_a2
    assert STATE_PROMPT_TEMPLATES["single_word_name_hint"] in sys_a2
    assert r2_a["pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Ahaan",
        "reason": "single_word_name",
    }
    assert r2_a["skip_child_match"] is False
    assert r2_a["awaiting_child_selection"] is False
    assert r2_a["awaiting_field"] == "student_full_name"

    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Ahaan"}, "evidence": "yes, new child"}),
                _say("Great! What is Ahaan's date of birth?"),
            ]
        ),
    )
    r3_a = _respond(s_a, "yes, new child")
    assert r3_a["application_data"]["student_full_name"] == "Ahaan"
    assert r3_a["completeness"] == 5
    assert r3_a["skip_child_match"] is True
    assert r3_a["awaiting_child_selection"] is False
    assert r3_a["children"] == []
    assert r3_a["awaiting_field"] == "date_of_birth"

    # Sub-scenario B: LLM calls propose_fields(fields={"student_full_name": "Ahaan"}) WITHOUT new_child=True
    memory.reset_checkpointer()
    s_b = _new_session()
    fake_b2 = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Ahaan"}, "evidence": "ahaan"}),
            _say("I'd be happy to add Ahaan! Is Ahaan their full name, or is there a surname or middle name?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_b2)
    r2_b = _respond(s_b, "ahaan")
    assert len(fake_b2.seen) >= 2
    sys_b2_post = next(str(m.content) for m in fake_b2.seen[1] if isinstance(m, SystemMessage))
    assert "Awaiting child selection" not in sys_b2_post
    assert "Resolve child selection first" not in sys_b2_post
    assert r2_b["pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Ahaan",
        "reason": "single_word_name",
    }
    assert r2_b["awaiting_child_selection"] is False
    assert r2_b["awaiting_field"] == "student_full_name"

    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Ahaan"}, "evidence": "yes"}),
                _say("Thanks! What is Ahaan's date of birth?"),
            ]
        ),
    )
    r3_b = _respond(s_b, "yes")
    assert r3_b["application_data"]["student_full_name"] == "Ahaan"
    assert r3_b["completeness"] == 5
    assert r3_b["awaiting_child_selection"] is False
    assert r3_b["children"] == []
    assert r3_b["awaiting_field"] == "date_of_birth"

    # Sub-scenario C: zero-tool-call fallback when LLM echoes "Ahaan" in its clarification reply
    memory.reset_checkpointer()
    s_c = _new_session()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Would you like to add Ahaan as a new child, and is Ahaan their full name?")]),
    )
    r2_c = _respond(s_c, "ahaan")
    assert r2_c["pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Ahaan",
        "reason": "single_word_name",
    }
    assert r2_c["awaiting_child_selection"] is False
    assert r2_c["awaiting_field"] == "student_full_name"

    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Ahaan"}, "evidence": "yes"}),
                _say("Thanks! What is Ahaan's date of birth?"),
            ]
        ),
    )
    r3_c = _respond(s_c, "yes")
    assert r3_c["application_data"]["student_full_name"] == "Ahaan"
    assert r3_c["completeness"] == 5
    assert r3_c["awaiting_child_selection"] is False
    assert r3_c["children"] == []
    assert r3_c["awaiting_field"] == "date_of_birth"


def test_opening_turn_casual_bro_uncommitted_no_dob_picker_and_privacy_guardrails(monkeypatch):
    from app.agent.guardrails import redact_text

    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    assert STATE_PROMPT_TEMPLATES["pending_confirmation_child_selection"] not in SYSTEM_PROMPT
    assert STATE_PROMPT_TEMPLATES["privacy_guardrail"] not in SYSTEM_PROMPT

    saved_children = [
        {"id": "11111111-1111-1111-1111-111111111111", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"},
        {"id": "22222222-2222-2222-2222-222222222222", "name": "Hema", "dob": "2017-08-19", "gender": "Female"},
        {"id": "33333333-3333-3333-3333-333333333333", "name": "Arjun", "dob": "2016-01-10", "gender": "Male"},
    ]
    s = _Session(
        topic="student_details",
        data={
            "_parent_context": {"name": "Parent Test", "phone": "+919876543210"},
            "_children": saved_children,
            "_awaiting_field": "student_full_name",
        },
        history=[{"role": "assistant", "content": "Hi! Which child would you like to apply for today?"}],
    )

    # Opening turn -> "bro" with LLM proposing student_full_name="Bro" and new_child=True TWICE in same turn
    fake_bro = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"student_full_name": "Bro"}, "new_child": True, "evidence": "bro"}),
            _call("propose_fields", {"fields": {"student_full_name": "Bro"}, "new_child": True, "evidence": "bro"}),
            _say("Just to clarify — is 'Bro' a new child's name, one of Aarav Sharma, Hema, or Arjun, or a casual remark?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_bro)
    r_bro = _respond(s, "bro")
    assert r_bro["application_data"] == {}
    assert r_bro["completeness"] == 0
    assert r_bro["awaiting_field"] != "date_of_birth"
    assert r_bro["awaiting_field"] == "student_full_name"
    assert r_bro["skip_child_match"] is False
    assert r_bro["pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Bro",
        "reason": "single_word_name",
    }
    sys_post = next(str(m.content) for m in fake_bro.seen[1] if isinstance(m, SystemMessage))
    assert "casual/non-name remark" in sys_post
    assert STATE_PROMPT_TEMPLATES["privacy_guardrail"] in sys_post

    # Declining "no" clears staged candidate and restores awaiting_child_selection (no resurrection on "yes")
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("No problem! Would you like to select Aarav Sharma, Hema, Arjun, or add a new child?")]),
    )
    r_no = _respond(s, "no")
    assert "_pending_confirmation" not in s.application_data
    assert "_single_word_name_candidate" not in s.application_data
    assert r_no["awaiting_child_selection"] is True
    assert r_no["awaiting_field"] is None
    assert r_no["completeness"] == 0

    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Could you clarify — Aarav Sharma, Hema, Arjun, or a new child?")]),
    )
    r_yes = _respond(s, "yes")
    assert r_yes["application_data"] == {}
    assert r_yes["completeness"] == 0
    assert r_yes["awaiting_child_selection"] is True
    assert r_yes["awaiting_field"] is None

    # Even with AGENT_CONFIRM_SINGLE_WORD_NAME=False, strict mode still guards child selection
    memory.reset_checkpointer()
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", False)
    s_strict = _Session(
        topic="student_details",
        data={"_children": saved_children, "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Which child would you like to apply for?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Bro"}, "new_child": True, "evidence": "bro"}),
                _say("Is 'Bro' a new child's name, a saved child, or a casual remark?"),
            ]
        ),
    )
    r_strict = _respond(s_strict, "bro")
    assert r_strict["application_data"] == {}
    assert r_strict["completeness"] == 0
    assert r_strict["awaiting_field"] != "date_of_birth"
    assert r_strict["skip_child_match"] is False

    # Real new child name confirmation still advances to date_of_birth
    memory.reset_checkpointer()
    s_real = _Session(
        topic="student_details",
        data={"_children": saved_children, "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Which child would you like to apply for?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Ahaan"}, "evidence": "ahaan"}),
                _say("Should I add Ahaan as a new child? Is Ahaan their full name?"),
            ]
        ),
    )
    r_real_1 = _respond(s_real, "ahaan")
    assert r_real_1["application_data"] == {}
    assert r_real_1["awaiting_field"] == "student_full_name"

    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Ahaan"}, "evidence": "yes, new child"}),
                _say("Great! What is Ahaan's date of birth?"),
            ]
        ),
    )
    r_real_2 = _respond(s_real, "yes, new child")
    assert r_real_2["application_data"]["student_full_name"] == "Ahaan"
    assert r_real_2["completeness"] == 5
    assert r_real_2["children"] == []
    assert r_real_2["awaiting_field"] == "date_of_birth"

    # Privacy & grounding checks: _state_snapshot, _session_to_response, and redact_text
    raw_uuid = "11111111-1111-1111-1111-111111111111"
    snap = _state_snapshot(
        AgentContext(
            topic="student_details",
            fields={"student_full_name": "Ahaan", "_parent_context": {"id": raw_uuid}, "_children": saved_children},
            pending_confirmation={
                "field": "student_full_name",
                "value": "Hema Vathi",
                "reason": "possible_existing_child",
                "child_index": 1,
                "child_id": raw_uuid,
                "_internal": "secret",
            },
        )
    )
    assert "_parent_context" not in snap["fields"]
    assert "_children" not in snap["fields"]
    assert "child_index" not in snap["pending_confirmation"]
    assert "child_id" not in snap["pending_confirmation"]
    assert "_internal" not in snap["pending_confirmation"]

    s_priv = _Session(
        topic="student_details",
        data={
            "_parent_context": {"id": raw_uuid},
            "_children": saved_children,
            "_pending_confirmation": {
                "field": "student_full_name",
                "value": "Hema Vathi",
                "reason": "possible_existing_child",
                "child_index": 1,
                "child_id": raw_uuid,
            },
        },
    )
    resp_priv = chatbot_service.ChatbotService(_DB(s_priv))._session_to_response(s_priv)
    assert "_parent_context" not in resp_priv["application_data"]
    assert "_children" not in resp_priv["application_data"]
    assert "child_index" not in resp_priv["pending_confirmation"]
    assert "child_id" not in resp_priv["pending_confirmation"]
    assert raw_uuid not in redact_text(f"Internal record {raw_uuid}")
    assert "[ID]" in redact_text(f"Internal record {raw_uuid}")


def test_zero_saved_children_snapshot_prompt_hint_and_no_forced_picker_lock(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # 1. Template budget & SYSTEM_PROMPT / TOPIC_PROMPTS invariance
    tpl = STATE_PROMPT_TEMPLATES["welcome_no_saved_children"]
    assert len(tpl.split()) < 45, f"Template too long: {len(tpl.split())} words"
    assert "chat" in tpl.lower()
    assert "children section" in tpl.lower()
    for forbidden in (tpl, "Children section", "welcome_no_saved_children", "no_saved_children"):
        assert forbidden not in SYSTEM_PROMPT
        assert forbidden not in chatbot_service.SYSTEM_PROMPT
        assert forbidden not in chatbot_service.TOPIC_PROMPTS["welcome"]

    # 2. _state_snapshot flags on welcome/student_details with zero saved children (when checked)
    snap_unchecked = _state_snapshot(AgentContext(topic="welcome"))
    assert "no_saved_children" not in snap_unchecked

    snap_welcome = _state_snapshot(
        AgentContext(topic="welcome", saved_children=[], saved_children_checked=True)
    )
    assert snap_welcome["no_saved_children"] is True
    assert snap_welcome["saved_children_count"] == 0
    assert "awaiting_child_selection" not in snap_welcome

    snap_sd = _state_snapshot(
        AgentContext(
            topic="student_details",
            saved_children=[],
            saved_children_checked=True,
            strict_field_validation=True,
        )
    )
    assert snap_sd["no_saved_children"] is True
    assert snap_sd["saved_children_count"] == 0
    assert snap_sd["awaiting_field"] == "student_full_name"
    assert "awaiting_child_selection" not in snap_sd

    for inactive_ctx in (
        AgentContext(topic="welcome", saved_children=[]),
        AgentContext(topic="welcome", saved_children=["Aarav Sharma"], saved_children_checked=True),
        AgentContext(
            topic="welcome",
            saved_children=[],
            saved_children_checked=True,
            fields={"student_full_name": "Rohan Singh"},
        ),
        AgentContext(
            topic="student_details",
            saved_children=[],
            saved_children_checked=True,
            pending_confirmation={"field": "student_full_name", "value": "Rohan", "reason": "single_word_name"},
        ),
        AgentContext(topic="welcome", saved_children=[], saved_children_checked=True, skip_child_match=True),
        AgentContext(topic="academic_history", saved_children=[], saved_children_checked=True),
    ):
        assert "no_saved_children" not in _state_snapshot(inactive_ctx)

    # 3. run_agent_turn injects hint ONLY on welcome with 0 saved children (checked) and no progress
    fake_welcome_zero = _FakeModel(script=[_say("Hi! I don't see any saved children yet.")])
    asyncio.run(
        run_agent_turn(
            AgentContext(topic="welcome", user_message="hi", saved_children=[], saved_children_checked=True),
            uuid4(),
            [],
            model=fake_welcome_zero,
        )
    )
    sys_welcome_zero = next(str(m.content) for m in fake_welcome_zero.seen[0] if isinstance(m, SystemMessage))
    assert tpl in sys_welcome_zero

    for label, ctx_no_hint in (
        ("unchecked", AgentContext(topic="welcome", user_message="hi")),
        ("has_children", AgentContext(topic="welcome", user_message="hi", saved_children=["Aarav Sharma"], saved_children_checked=True)),
        ("student_details", AgentContext(topic="student_details", user_message="hi", saved_children=[], saved_children_checked=True)),
        ("has_name", AgentContext(topic="welcome", user_message="hi", saved_children=[], saved_children_checked=True, fields={"student_full_name": "Rohan Singh"})),
    ):
        fake_no_hint = _FakeModel(script=[_say("ok")])
        asyncio.run(run_agent_turn(ctx_no_hint, uuid4(), [], model=fake_no_hint))
        sys_no_hint = next(str(m.content) for m in fake_no_hint.seen[0] if isinstance(m, SystemMessage))
        assert tpl not in sys_no_hint, label

    # End-to-end AGENT_MODE=on welcome turn with "_children": [] wires saved_children_checked=True
    memory.reset_checkpointer()
    s_welcome_agent = _Session(
        topic="welcome",
        data={"_children": [], "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "Hi Amit!"}],
    )
    fake_welcome_agent = _FakeModel(
        script=[_say("No saved children found yet — we can continue in chat or you can add one in Children.")]
    )
    _use_fake_agent(monkeypatch, fake_welcome_agent)
    r_welcome_agent = _respond(s_welcome_agent, "hi")
    sys_welcome_agent = next(str(m.content) for m in fake_welcome_agent.seen[0] if isinstance(m, SystemMessage))
    assert tpl in sys_welcome_agent
    assert r_welcome_agent["no_saved_children"] is True
    assert r_welcome_agent["saved_children_count"] == 0

    # 4. start_conversation & ChatbotResponse E2E (Amit Singh, zero saved children)
    class _ScalarsResult:
        def all(self):
            return []

    class _StartDB:
        def __init__(self):
            self.session = None

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            now = datetime.now(timezone.utc)
            if getattr(obj, "created_at", None) is None:
                obj.created_at = now
            if getattr(obj, "updated_at", None) is None:
                obj.updated_at = now
            self.session = obj

        async def scalar(self, statement):
            if "count(" in str(statement).lower():
                return 0
            return self.session

        async def scalars(self, _statement):
            return _ScalarsResult()

        async def flush(self):
            return None

    parent_id = uuid4()
    start_db = _StartDB()
    svc = chatbot_service.ChatbotService(start_db)

    async def fake_load_zero(_pid):
        return SimpleNamespace(full_name="Amit Singh", phone="9876543210", city="Delhi", state="Delhi"), []

    monkeypatch.setattr(svc, "_load_parent_context", fake_load_zero)

    seen_start_messages: list[list[dict[str, str]]] = []
    opening_reply = (
        "Hi Amit! I checked your profile and didn't find any saved children yet. "
        "We can continue right here in chat — what is your child's full name? "
        "You can also add them in the Children section."
    )

    async def fake_call_llm(messages, **_kw):
        seen_start_messages.append(list(messages))
        return {"message": opening_reply, "extracted_fields": {}, "topic_complete": True}

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_call_llm)

    start_resp = asyncio.run(svc.start_conversation(parent_id))
    assert len(seen_start_messages) == 1
    assert tpl in seen_start_messages[0][0]["content"]
    assert start_resp["message"] == opening_reply
    assert start_resp["no_saved_children"] is True
    assert start_resp["saved_children_count"] == 0
    assert start_resp["awaiting_child_selection"] is False
    assert start_resp["awaiting_field"] == "student_full_name"
    assert start_resp["children"] == []

    # Entering a full child name clears no_saved_children and advances to date_of_birth
    memory.reset_checkpointer()
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Rohan Singh"}, "evidence": "Rohan Singh"}),
                _say("Great! What is Rohan Singh's date of birth?"),
            ]
        ),
    )
    r_name = asyncio.run(svc._process_response(start_db.session.id, parent_id, "Rohan Singh"))
    assert r_name["application_data"]["student_full_name"] == "Rohan Singh"
    assert r_name["no_saved_children"] is False
    assert r_name["saved_children_count"] == 0
    assert r_name["awaiting_field"] == "date_of_birth"

    # Staging a single-word name clears no_saved_children without locking a picker
    memory.reset_checkpointer()
    s_single = _Session(
        topic="student_details",
        data={"_children": [], "_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "What is your child's full name?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Rohan"}, "evidence": "Rohan"}),
                _say("Is Rohan your child's full name, or is there a surname?"),
            ]
        ),
    )
    r_single = _respond(s_single, "Rohan")
    assert r_single["pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Rohan",
        "reason": "single_word_name",
    }
    assert r_single["no_saved_children"] is False
    assert r_single["saved_children_count"] == 0
    assert r_single["awaiting_field"] == "student_full_name"

    # Parent with saved children gets no_saved_children=False and NO zero-children welcome hint
    saved_db = _StartDB()
    svc_saved = chatbot_service.ChatbotService(saved_db)

    async def fake_load_one(_pid):
        return (
            SimpleNamespace(full_name="Priya Verma", phone="9876543210", city="Pune", state="Maharashtra"),
            [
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
                )
            ],
        )

    monkeypatch.setattr(svc_saved, "_load_parent_context", fake_load_one)
    seen_saved_messages: list[list[dict[str, str]]] = []

    async def fake_call_llm_saved(messages, **_kw):
        seen_saved_messages.append(list(messages))
        return {"message": "Hi Priya! Would you like to apply for Aarav?", "extracted_fields": {}, "topic_complete": True}

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_call_llm_saved)
    saved_resp = asyncio.run(svc_saved.start_conversation(uuid4()))
    assert len(seen_saved_messages) == 1
    assert tpl not in seen_saved_messages[0][0]["content"]
    assert saved_resp["no_saved_children"] is False
    assert saved_resp["saved_children_count"] == 1
    assert saved_resp["awaiting_child_selection"] is True


@pytest.mark.parametrize("affirmative", ["yes", "yeah", "yep", "sure", "ok"])
@pytest.mark.parametrize("mode", ["fields_and_new_child", "empty_fields_new_child", "zero_tool_calls"])
def test_bare_affirmative_confirms_active_pending_single_word_name(monkeypatch, affirmative, mode):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    saved_children = [
        {"id": "c1", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"},
        {"id": "c2", "name": "Meera Sharma", "dob": "2017-08-19", "gender": "Female"},
    ]
    s = _Session(
        topic="student_details",
        data={
            "_children": saved_children,
            "_awaiting_field": "student_full_name",
            "_pending_confirmation": {
                "field": "student_full_name",
                "value": "Ahaan",
                "reason": "single_word_name",
            },
        },
        history=[{"role": "assistant", "content": "Is Ahaan a new child's full name to add?"}],
    )
    if mode == "fields_and_new_child":
        script = [
            _call(
                "propose_fields",
                {"fields": {"student_full_name": "Ahaan"}, "new_child": True, "evidence": affirmative},
            ),
            _say("Great! What is Ahaan's date of birth?"),
        ]
    elif mode == "empty_fields_new_child":
        script = [
            _call(
                "propose_fields",
                {"fields": {}, "new_child": True, "evidence": affirmative},
            ),
            _say("Great! What is Ahaan's date of birth?"),
        ]
    else:
        script = [_say("Great! What is Ahaan's date of birth?")]

    fake = _FakeModel(script=script)
    _use_fake_agent(monkeypatch, fake)
    resp = _respond(s, affirmative)

    sys_msg = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
    assert "Saved children exist (" not in sys_msg
    assert resp["application_data"]["student_full_name"] == "Ahaan"
    assert "pending_confirmation" not in resp
    assert "_pending_confirmation" not in s.application_data
    assert resp["awaiting_field"] == "date_of_birth"
    assert resp["children"] == []


@pytest.mark.parametrize("affirmative", ["yes", "sure", "ok"])
def test_bare_affirmative_without_pending_confirmation_does_not_invent_or_commit(monkeypatch, affirmative):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    saved_children = [{"id": "c1", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"}]

    # A) awaiting_child_selection with no pending confirmation: empty new_child or field="Yes" blocked
    for tool_args in (
        {"fields": {}, "new_child": True, "evidence": affirmative},
        {"fields": {"student_full_name": affirmative.title()}, "new_child": True, "evidence": affirmative},
    ):
        memory.reset_checkpointer()
        s_child = _Session(
            topic="student_details",
            data={"_children": saved_children, "_awaiting_field": "student_full_name"},
            history=[{"role": "assistant", "content": "Would you like Aarav Sharma or a new child?"}],
        )
        _use_fake_agent(
            monkeypatch,
            _FakeModel(
                script=[
                    _call("propose_fields", tool_args),
                    _say("Could you clarify whether to select Aarav Sharma or add a new child?"),
                ]
            ),
        )
        r_child = _respond(s_child, affirmative)
        assert r_child["application_data"] == {}
        assert r_child["skip_child_match"] is False
        assert r_child["awaiting_child_selection"] is True
        assert "_pending_confirmation" not in s_child.application_data

    # B) mid-form awaiting date_of_birth with no pending confirmation
    memory.reset_checkpointer()
    s_dob = _Session(
        topic="student_details",
        data={"student_full_name": "Ahaan Patel", "_awaiting_field": "date_of_birth"},
        history=[{"role": "assistant", "content": "What is Ahaan Patel's date of birth?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Could you please share Ahaan Patel's date of birth?")]),
    )
    r_dob = _respond(s_dob, affirmative)
    assert "date_of_birth" not in r_dob["application_data"]
    assert r_dob["awaiting_field"] == "date_of_birth"
    assert "_pending_confirmation" not in s_dob.application_data


@pytest.mark.parametrize("negated_reply", ["no", "wait, don't add", "yes, wait, don't add"])
def test_negated_reply_does_not_confirm_pending_and_clears_state(monkeypatch, negated_reply):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    # A) single_word_name pending confirmation with saved children
    saved_children = [{"id": "c1", "name": "Aarav Sharma", "dob": "2015-03-14", "gender": "Male"}]
    s_name = _Session(
        topic="student_details",
        data={
            "_children": saved_children,
            "_awaiting_field": "student_full_name",
            "_pending_confirmation": {
                "field": "student_full_name",
                "value": "Ahaan",
                "reason": "single_word_name",
            },
        },
        history=[{"role": "assistant", "content": "Is Ahaan a new child's full name to add?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {}, "new_child": True, "evidence": negated_reply}),
                _say("No problem, I won't add Ahaan."),
            ]
        ),
    )
    r_name = _respond(s_name, negated_reply)
    assert "student_full_name" not in r_name["application_data"]
    assert r_name["skip_child_match"] is False
    assert "_pending_confirmation" not in s_name.application_data
    assert "_single_word_name_candidate" not in s_name.application_data

    # Subsequent bare "yes" must NOT commit cancelled Ahaan
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Would you like to select Aarav Sharma or add a new child?")]),
    )
    r_follow = _respond(s_name, "yes")
    assert "student_full_name" not in r_follow["application_data"]
    assert r_follow["skip_child_match"] is False

    # B) possible_typo pending confirmation
    memory.reset_checkpointer()
    s_typo = _Session(
        topic="student_details",
        data={
            "student_full_name": "Udhay Kumar",
            "_awaiting_field": "date_of_birth",
            "_pending_confirmation": {
                "field": "date_of_birth",
                "value": "2006-09-08",
                "raw_value": "8september 2006",
                "candidates": ["2006-09-08"],
                "reason": "possible_typo",
            },
        },
        history=[{"role": "assistant", "content": "Did you mean 8 September 2006?"}],
    )
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say("Okay, I won't save that date.")]))
    r_typo = _respond(s_typo, negated_reply)
    assert "date_of_birth" not in r_typo["application_data"]
    assert "_pending_confirmation" not in s_typo.application_data

    # C) phone_region_mismatch pending confirmation
    memory.reset_checkpointer()
    s_phone = _Session(
        topic="additional_info",
        data={
            "student_full_name": "Kriti Sanon",
            "date_of_birth": "2006-11-08",
            "gender": "Female",
            "nationality": "Russian",
            "grade_applying_for": "Grade 7",
            "previous_school_name": "St. Anna",
            "previous_board": "ICSE",
            "previous_marks": "None",
            "emergency_contact_name": "Sam",
            "_awaiting_field": "emergency_contact_phone",
            "_pending_confirmation": {
                "field": "emergency_contact_phone",
                "value": "+353878798299",
                "reason": "phone_region_mismatch",
                "nationality": "Russian",
                "phone_region": "IE",
                "nationality_region": "RU",
                "phone_country_code": "+353",
                "nationality_country_code": "+7",
            },
        },
        history=[{"role": "assistant", "content": "Confirm +353878798299?"}],
    )
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say("Okay, please share another phone number.")]))
    r_phone = _respond(s_phone, negated_reply)
    assert "emergency_contact_phone" not in r_phone["application_data"]
    assert "_pending_confirmation" not in s_phone.application_data




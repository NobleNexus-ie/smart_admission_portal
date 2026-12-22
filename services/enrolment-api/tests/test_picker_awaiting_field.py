"""Mocked unit tests for ChatbotResponse.awaiting_field and structured edit_field.

Uses deterministic validators and scripted fake models only (no live LLM calls).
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
from app.services import chatbot_service  # noqa: E402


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
        return "fake-picker-awaiting-field-model"


def _call(name: str, args: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": uuid4().hex[:12]}],
    )


def _say(text: str) -> AIMessage:
    return AIMessage(content=text)


class _Session:
    def __init__(
        self,
        topic: str = "student_details",
        data: dict | None = None,
        history: list | None = None,
        status: str = "active",
    ):
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = topic
        self.status = status
        self.application_data = dict(data or {})
        self.conversation_history = list(
            history or [{"role": "assistant", "content": "Hello! Let's continue."}]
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


_COMPLETE_FIELDS = {
    "student_full_name": "Aarav Verma",
    "date_of_birth": "2016-04-12",
    "gender": "Male",
    "nationality": "Indian",
    "grade_applying_for": "Grade 5",
    "previous_school_name": "Lotus School",
    "previous_board": "CBSE",
    "previous_marks": "88%",
    "emergency_contact_name": "Priya Verma",
    "emergency_contact_phone": "+919876543210",
    "medical_conditions": "None",
    "special_needs": "None",
}


def test_no_regex_edit_intent_helper_remains():
    assert not hasattr(chatbot_service, "_requested_picker_edit_field")
    assert not hasattr(chatbot_service, "_EDIT_INTENT_RE")
    assert not hasattr(chatbot_service, "_PICKER_FIELD_PATTERNS")
    assert "_edit_field" in chatbot_service._INTERNAL_KEYS


def test_awaiting_field_progresses_across_picker_fields_in_agent_mode(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    s = _Session(
        topic="student_details",
        data={"_awaiting_field": "student_full_name"},
        history=[{"role": "assistant", "content": "What is your child's full name?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"student_full_name": "Aarav Verma"}, "evidence": "Aarav Verma"}),
                _say("What is Aarav's date of birth?"),
                _call("propose_fields", {"fields": {"date_of_birth": "2016-04-12"}, "evidence": "2016-04-12"}),
                _say("What is Aarav's gender?"),
                _call("propose_fields", {"fields": {"gender": "Male"}, "evidence": "Male"}),
                _say("What is Aarav's nationality?"),
            ]
        ),
    )

    r1 = _respond(s, "Aarav Verma")
    assert r1["awaiting_field"] == "date_of_birth"

    r2 = _respond(s, "2016-04-12")
    assert r2["awaiting_field"] == "gender"

    r3 = _respond(s, "Male")
    assert r3["awaiting_field"] == "nationality"

    # Additional info: emergency_contact_name -> emergency_contact_phone -> medical_conditions
    memory.reset_checkpointer()
    s2 = _Session(
        topic="additional_info",
        data={
            "student_full_name": "Aarav Verma",
            "date_of_birth": "2016-04-12",
            "gender": "Male",
            "nationality": "Indian",
            "grade_applying_for": "Grade 5",
            "previous_school_name": "None",
            "previous_board": "None",
            "previous_marks": "None",
            "_awaiting_field": "emergency_contact_name",
        },
        history=[{"role": "assistant", "content": "Who is the emergency contact?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"emergency_contact_name": "Priya Verma"}, "evidence": "Priya Verma"}),
                _say("What is the emergency contact phone number?"),
                _call("propose_fields", {"fields": {"emergency_contact_phone": "+919876543210"}, "evidence": "+919876543210"}),
                _say("Any medical conditions?"),
            ]
        ),
    )

    r4 = _respond(s2, "Priya Verma")
    assert r4["awaiting_field"] == "emergency_contact_phone"

    r5 = _respond(s2, "+919876543210")
    assert r5["awaiting_field"] == "medical_conditions"


def test_session_to_response_derives_awaiting_field_for_legacy_sessions_and_clears_when_submitted():
    svc_dob = chatbot_service.ChatbotService(_DB(_Session()))
    s_dob = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Verma"},
    )
    assert svc_dob._session_to_response(s_dob)["awaiting_field"] == "date_of_birth"

    s_gender = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Verma", "date_of_birth": "2016-04-12"},
    )
    assert svc_dob._session_to_response(s_gender)["awaiting_field"] == "gender"

    s_phone = _Session(
        topic="additional_info",
        data={
            "student_full_name": "Aarav Verma",
            "date_of_birth": "2016-04-12",
            "gender": "Male",
            "nationality": "Indian",
            "grade_applying_for": "Grade 5",
            "previous_school_name": "None",
            "previous_board": "None",
            "previous_marks": "None",
            "emergency_contact_name": "Priya Verma",
        },
    )
    assert svc_dob._session_to_response(s_phone)["awaiting_field"] == "emergency_contact_phone"

    # Explicit None is preserved
    s_explicit_none = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Verma", "_awaiting_field": None},
    )
    assert svc_dob._session_to_response(s_explicit_none)["awaiting_field"] is None

    # Submitted session always returns None and omits edit_field
    s_submitted = _Session(
        topic="documents",
        status="submitted",
        data={**_COMPLETE_FIELDS, "_awaiting_field": "date_of_birth", "_edit_field": "date_of_birth"},
    )
    submitted_resp = svc_dob._session_to_response(s_submitted)
    assert submitted_resp["awaiting_field"] is None
    assert "edit_field" not in submitted_resp


def test_select_child_exposes_awaiting_field_for_dob_and_gender():
    child_no_dob_id = str(uuid4())
    s1 = _Session(
        topic="welcome",
        data={
            "_edit_field": "gender",
            "_children": [
                {
                    "id": child_no_dob_id,
                    "name": "Meera Rao",
                    "dob": None,
                    "gender": None,
                    "nationality": None,
                }
            ]
        },
    )
    svc1 = chatbot_service.ChatbotService(_DB(s1))
    r1 = asyncio.run(svc1._select_child(s1.id, s1.parent_id, child_no_dob_id))
    assert r1["awaiting_field"] == "date_of_birth"
    assert "edit_field" not in r1
    assert "_edit_field" not in s1.application_data

    child_no_gender_id = str(uuid4())
    s2 = _Session(
        topic="welcome",
        data={
            "_children": [
                {
                    "id": child_no_gender_id,
                    "name": "Meera Rao",
                    "dob": "2017-08-19",
                    "gender": None,
                    "nationality": None,
                }
            ]
        },
    )
    svc2 = chatbot_service.ChatbotService(_DB(s2))
    r2 = asyncio.run(svc2._select_child(s2.id, s2.parent_id, child_no_gender_id))
    assert r2["awaiting_field"] == "gender"


def test_rejected_unsaved_dob_and_gender_preserve_awaiting_field(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    s_dob = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Verma", "_awaiting_field": "date_of_birth"},
        history=[{"role": "assistant", "content": "What is the date of birth?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"date_of_birth": "2099-01-01"}, "evidence": "2099-01-01"}),
                _say("Future dates cannot be accepted. Please share a valid date of birth."),
            ]
        ),
    )
    r_dob = _respond(s_dob, "2099-01-01")
    assert "date_of_birth" not in r_dob["application_data"]
    assert r_dob["awaiting_field"] == "date_of_birth"

    memory.reset_checkpointer()
    s_gender = _Session(
        topic="student_details",
        data={
            "student_full_name": "Aarav Verma",
            "date_of_birth": "2016-04-12",
            "_awaiting_field": "gender",
        },
        history=[{"role": "assistant", "content": "What is the gender?"}],
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"gender": "unknown"}, "evidence": "unknown"}),
                _say("Please pick Male, Female, or Other."),
            ]
        ),
    )
    r_gender = _respond(s_gender, "unknown")
    assert "gender" not in r_gender["application_data"]
    assert r_gender["awaiting_field"] == "gender"


@pytest.mark.parametrize(
    ("topic", "user_msg", "expected_field", "agent_reply"),
    [
        ("additional_info", "i want to change the emergency number", "emergency_contact_phone", "Sure, what is the new emergency phone number?"),
        ("review", "i want to change the emergency number", "emergency_contact_phone", "Of course—please enter the updated emergency number."),
        ("academic_history", "actually let's swap the birth date", "date_of_birth", "Sure! What should the new date of birth be?"),
        ("review", "actually let's swap the birth date", "date_of_birth", "No problem—pick the updated date of birth."),
        ("academic_history", "different gender please", "gender", "Sure, would you like Male, Female, or Other?"),
        ("review", "different gender please", "gender", "Happy to update that—please choose Male, Female, or Other."),
    ],
)
def test_structured_edit_field_reopens_picker_in_agent_mode_without_regexes(
    monkeypatch, topic, user_msg, expected_field, agent_reply
):
    data = dict(_COMPLETE_FIELDS)
    if topic == "academic_history":
        data.pop("previous_marks", None)
        data["_awaiting_field"] = "previous_marks"
    elif topic == "additional_info":
        data.pop("medical_conditions", None)
        data["_awaiting_field"] = "medical_conditions"
    else:
        data["_awaiting_field"] = None

    original_value = data[expected_field]
    s = _Session(topic=topic, data=data)
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call(
                    "propose_fields",
                    {"fields": {}, "edit_field": expected_field, "evidence": user_msg},
                ),
                _say(agent_reply),
            ]
        ),
    )

    resp = _respond(s, user_msg)
    assert resp["awaiting_field"] == expected_field
    assert resp["edit_field"] == expected_field
    assert resp["application_data"][expected_field] == original_value
    assert "_edit_field" not in resp["application_data"]
    assert resp["message"] == agent_reply


@pytest.mark.parametrize(
    ("topic", "user_msg", "expected_field", "agent_reply"),
    [
        ("academic_history", "actually let's swap the birth date", "date_of_birth", "Sure! What is the new birth date?"),
        ("review", "i want to change the emergency number", "emergency_contact_phone", "Sure—what is the new emergency phone number?"),
    ],
)
def test_structured_edit_field_in_legacy_agent_mode_off(
    monkeypatch, topic, user_msg, expected_field, agent_reply
):
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "off")

    async def fake_llm(_messages, **_kw):
        return {
            "message": agent_reply,
            "extracted_fields": {},
            "topic_complete": False,
            "edit_field": expected_field,
        }

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)

    data = dict(_COMPLETE_FIELDS)
    if topic == "academic_history":
        data.pop("previous_marks", None)
        data["_awaiting_field"] = "previous_marks"
    else:
        data["_awaiting_field"] = None

    s = _Session(topic=topic, data=data)
    resp = _respond(s, user_msg)
    assert resp["awaiting_field"] == expected_field
    assert resp["edit_field"] == expected_field
    assert resp["message"] == agent_reply
    assert resp["application_data"][expected_field] == _COMPLETE_FIELDS[expected_field]


def test_edit_field_clears_on_update_same_value_or_next_turn(monkeypatch):
    # Changing DOB in review clears _edit_field and awaiting_field
    s_change = _Session(
        topic="review",
        data={**_COMPLETE_FIELDS, "_awaiting_field": "date_of_birth", "_edit_field": "date_of_birth"},
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"date_of_birth": "2015-03-10"}, "evidence": "2015-03-10"}),
                _say("Updated date of birth to 10 March 2015."),
            ]
        ),
    )
    r_change = _respond(s_change, "Update date of birth to 2015-03-10")
    assert r_change["application_data"]["date_of_birth"] == "2015-03-10"
    assert r_change["awaiting_field"] is None
    assert "edit_field" not in r_change
    assert "_edit_field" not in s_change.application_data

    # Re-submitting the SAME DOB without edit_field clears _edit_field and awaiting_field
    memory.reset_checkpointer()
    s_same = _Session(
        topic="review",
        data={
            **_COMPLETE_FIELDS,
            "date_of_birth": "2015-03-10",
            "_awaiting_field": "date_of_birth",
            "_edit_field": "date_of_birth",
        },
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[_say("Got it, keeping 10 March 2015.")]),
    )
    r_same = _respond(s_same, "Update date of birth to 2015-03-10")
    assert r_same["application_data"]["date_of_birth"] == "2015-03-10"
    assert r_same["awaiting_field"] is None
    assert "edit_field" not in r_same
    assert "_edit_field" not in s_same.application_data

    # Updating gender in academic_history returns awaiting_field to next missing field in topic
    memory.reset_checkpointer()
    acad_data = dict(_COMPLETE_FIELDS)
    acad_data.pop("previous_marks", None)
    acad_data["_awaiting_field"] = "gender"
    acad_data["_edit_field"] = "gender"
    s_gender = _Session(topic="academic_history", data=acad_data)
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"gender": "Female"}, "evidence": "Female"}),
                _say("Updated gender to Female. What were the previous marks?"),
            ]
        ),
    )
    r_gender = _respond(s_gender, "Update gender to Female")
    assert r_gender["application_data"]["gender"] == "Female"
    assert r_gender["awaiting_field"] == "previous_marks"
    assert "edit_field" not in r_gender
    assert "_edit_field" not in s_gender.application_data


def test_edit_field_rolled_back_on_limit_hit(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_MAX_TOOL_CALLS", 1)
    ctx = AgentContext(
        topic="review",
        fields=dict(_COMPLETE_FIELDS),
        user_message="i want to change the emergency number",
        edit_field=None,
    )
    fake = _FakeModel(
        script=[
            _call(
                "propose_fields",
                {
                    "fields": {},
                    "edit_field": "emergency_contact_phone",
                    "evidence": "i want to change the emergency number",
                },
            ),
            _call("get_application_state", {}),
            _say("Done."),
        ]
    )
    res = asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))
    assert res.limit_hit is True
    assert ctx.edit_field is None


def test_policy_question_without_edit_field_does_not_hijack_awaiting_field(monkeypatch):
    data = dict(_COMPLETE_FIELDS)
    data.pop("previous_marks", None)
    data["_awaiting_field"] = "previous_marks"

    s = _Session(topic="academic_history", data=data)
    policy_reply = "I don't have information on changing DOB after submission in the policy documents."
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("search_policy", {"query": "changing date of birth after submission"}),
                _say(policy_reply),
            ]
        ),
    )

    resp = _respond(s, "What is the policy for changing date of birth after submitting?")
    assert resp["awaiting_field"] == "previous_marks"
    assert "edit_field" not in resp
    assert resp["message"] == policy_reply


def test_propose_fields_edit_field_validation_and_pending_guard():
    # Invalid edit_field rejected
    ctx_bad = AgentContext(
        fields=dict(_COMPLETE_FIELDS),
        user_message="change secret",
    )
    propose_bad = next(t for t in build_agent_tools(ctx_bad) if t.name == "propose_fields")
    out_bad = propose_bad.func(fields={}, evidence="change secret", edit_field="nonexistent_field")
    assert out_bad["ok"] is False
    assert out_bad["error"]["code"] == "unknown_field"
    assert ctx_bad.edit_field is None

    # Blocked when another strict pending confirmation is active
    ctx_pending = AgentContext(
        fields=dict(_COMPLETE_FIELDS),
        user_message="change birth date",
        strict_field_validation=True,
        pending_confirmation={
            "field": "emergency_contact_phone",
            "value": "+14155552671",
            "reason": "phone_region_mismatch",
        },
    )
    propose_pending = next(t for t in build_agent_tools(ctx_pending) if t.name == "propose_fields")
    out_pending = propose_pending.invoke(
        {"fields": {}, "edit_field": "date_of_birth", "evidence": "change birth date"}
    )
    assert out_pending["ok"] is False
    assert out_pending["rejected"]["date_of_birth"] == "pending_confirmation_active"
    assert ctx_pending.edit_field is None


def test_edit_field_hint_template_not_in_system_prompt_and_flag_gated():
    tpl = STATE_PROMPT_TEMPLATES["edit_field_hint"]
    assert tpl not in SYSTEM_PROMPT
    assert "edit_field" not in SYSTEM_PROMPT

    # Omitted when strict_field_validation=False
    fake_off = _FakeModel(script=[_say("ok")])
    asyncio.run(
        run_agent_turn(
            AgentContext(
                user_message="hi",
                topic="review",
                fields=dict(_COMPLETE_FIELDS),
                strict_field_validation=False,
            ),
            uuid4(),
            [],
            model=fake_off,
        )
    )
    sys_off = next(str(m.content) for m in fake_off.seen[0] if isinstance(m, SystemMessage))
    assert "edit_field=" not in sys_off

    # Included when strict_field_validation=True and a picker field is saved
    fake_on = _FakeModel(script=[_say("ok")])
    asyncio.run(
        run_agent_turn(
            AgentContext(
                user_message="hi",
                topic="review",
                fields=dict(_COMPLETE_FIELDS),
                strict_field_validation=True,
            ),
            uuid4(),
            [],
            model=fake_on,
        )
    )
    sys_on = next(str(m.content) for m in fake_on.seen[0] if isinstance(m, SystemMessage))
    assert tpl in sys_on


def test_age_grade_warning_exposes_structured_fields_keeps_awaiting_clear_and_clears_on_fix(monkeypatch):
    from app.agent.tools import _state_snapshot
    from app.services import chatbot_validation

    monkeypatch.setattr(chatbot_validation, "_now_utc", lambda: datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGE_GRADE_MODE", "warn")

    base_data = {
        "student_full_name": "Riya Verma",
        "date_of_birth": "2013-01-11",
        "gender": "Female",
        "nationality": "Indian",
        "_awaiting_field": "grade_applying_for",
    }

    # Path A: Fix by updating DOB to 2010-01-11
    s_dob = _Session(topic="academic_history", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"grade_applying_for": "Grade 11"}, "evidence": "Grade 11"}),
                _say("Please check the date of birth or grade."),
                _call("propose_fields", {"fields": {"date_of_birth": "2010-01-11"}, "evidence": "2010-01-11"}),
                _say("Updated DOB! Did your child attend a previous school?"),
            ]
        ),
    )

    r1 = _respond(s_dob, "Grade 11")
    warn = r1["age_grade_warning"]
    assert warn["dob"] == "2013-01-11"
    assert warn["grade"] == "Grade 11"
    assert warn["min_age"] == warn["min_age_years"] == 16
    assert warn["cutoff_date"] == "2027-03-31"
    assert warn["age_label"] == "14 years and 2 months"
    assert warn["status"] == "pending"
    assert r1["awaiting_field"] is None

    snap = _state_snapshot(
        AgentContext(
            topic="academic_history",
            fields=dict(r1["application_data"]),
            strict_field_validation=True,
            age_grade_acknowledged=False,
        )
    )
    assert snap["awaiting_field"] is None
    assert "age_grade_warning" in snap
    assert snap["age_grade_warning"]["age_label"] == "14 years and 2 months"
    assert "previous_school_name" not in snap["ask_next_instruction"]

    r2 = _respond(s_dob, "Update date of birth to 2010-01-11")
    assert r2["application_data"]["date_of_birth"] == "2010-01-11"
    assert "age_grade_warning" not in r2
    assert r2["awaiting_field"] == "previous_school_name"

    # Path B: Fix by updating grade to Grade 8
    memory.reset_checkpointer()
    s_grade = _Session(topic="academic_history", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"grade_applying_for": "Grade 11"}, "evidence": "Grade 11"}),
                _say("Please check the date of birth or grade."),
                _call("propose_fields", {"fields": {"grade_applying_for": "Grade 8"}, "evidence": "Grade 8"}),
                _say("Updated grade to Grade 8! Did your child attend a previous school?"),
            ]
        ),
    )
    r3 = _respond(s_grade, "Grade 11")
    assert r3["age_grade_warning"]["status"] == "pending"
    assert r3["awaiting_field"] is None

    r4 = _respond(s_grade, "Update grade applying for to Grade 8")
    assert r4["application_data"]["grade_applying_for"] == "Grade 8"
    assert "age_grade_warning" not in r4
    assert r4["awaiting_field"] == "previous_school_name"


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        ("Non-binary", "Non-binary"),
        ("non-binary", "Non-binary"),
        ("Prefer not to say", "Prefer not to say"),
        ("Other", "Other"),
        ("Third gender", "Third gender"),
        ("Other: Two-Spirit", "Other: Two-Spirit"),
        ("Other (Genderqueer)", "Genderqueer"),
    ],
)
def test_gender_other_presets_and_custom_values_accepted(raw_input, expected):
    from app.services.chatbot_validation import validate_field

    res = validate_field("gender", raw_input, raw_input=raw_input)
    assert res.valid, (raw_input, res.reason)
    assert res.value == expected

    res_update = validate_field("gender", raw_input, raw_input=f"Update gender to {raw_input}")
    assert res_update.valid, (raw_input, res_update.reason)
    assert res_update.value == expected


@pytest.mark.parametrize(
    ("candidate", "raw_input", "expected_reason"),
    [
        ("mixed", "Gender is mixed.", "unsupported_gender"),
        ("unknown", "Gender: unknown.", "unsupported_gender"),
        ("Other: mixed", "Other: mixed", "unsupported_gender"),
        ("Other: 12345", "Other: 12345", "unsupported_gender"),
        ("Male", "not a boy", "negated_gender_mention"),
        ("Male", "My son is Arjun.", "gender_inference_requires_confirmation"),
    ],
)
def test_gender_existing_rejections_preserved(candidate, raw_input, expected_reason):
    from app.services.chatbot_validation import validate_field

    res = validate_field("gender", candidate, raw_input=raw_input)
    assert not res.valid
    assert res.reason == expected_reason


def test_gender_prefer_not_to_say_zero_tool_call_safety_net(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    s = _Session(
        topic="student_details",
        data={
            "student_full_name": "Aarav Verma",
            "date_of_birth": "2016-04-12",
            "_awaiting_field": "gender",
        },
        history=[{"role": "assistant", "content": "What is your child's gender?"}],
    )
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say("Noted! What is the nationality?")]))
    resp = _respond(s, "Prefer not to say")
    assert resp["application_data"]["gender"] == "Prefer not to say"
    assert resp["awaiting_field"] == "nationality"


@pytest.mark.parametrize(
    "preset",
    [
        "Non-binary",
        "Prefer not to say",
        "Transgender",
        "Genderfluid",
        "Genderqueer",
        "Agender",
        "Intersex",
        "Third gender",
    ],
)
def test_all_eight_gender_presets_validate_and_pass_form_validation(preset):
    from app.services.chatbot_validation import validate_application_form, validate_field

    res = validate_field("gender", preset, raw_input=preset)
    assert res.valid, (preset, res.reason)
    assert res.value == preset

    normalized, errors = validate_application_form({**_COMPLETE_FIELDS, "gender": preset}, require_required=True)
    assert errors == {}
    assert normalized["gender"] == preset


def test_gender_prefer_not_to_say_e2e_and_model_decline_guard(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    base_data = {
        "student_full_name": "Aarav Verma",
        "date_of_birth": "2016-04-12",
        "_awaiting_field": "gender",
    }

    # Direct propose_fields("Prefer not to say")
    s_direct = _Session(
        topic="student_details",
        data=dict(base_data),
        history=[{"role": "assistant", "content": "What is your child's gender?"}],
    )
    fake_direct = _FakeModel(
        script=[
            _call("propose_fields", {"fields": {"gender": "Prefer not to say"}, "evidence": "Prefer not to say"}),
            _say("Thanks, noted Prefer not to say. What is your child's nationality?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake_direct)
    r_direct = _respond(s_direct, "Prefer not to say")
    sys_direct = next(str(m.content) for m in fake_direct.seen[0] if isinstance(m, SystemMessage))
    assert "This turn the backend found: gender accepted [value=Prefer not to say]." in sys_direct
    assert "Prefer not to say" not in SYSTEM_PROMPT
    assert r_direct["application_data"]["gender"] == "Prefer not to say"
    assert r_direct["awaiting_field"] == "nationality"

    # Model erroneously proposes "skip" or "None" when parent explicitly sent "Prefer not to say"
    for bad_marker in ("skip", "None"):
        memory.reset_checkpointer()
        s_bad_map = _Session(
            topic="student_details",
            data=dict(base_data),
            history=[{"role": "assistant", "content": "What is your child's gender?"}],
        )
        _use_fake_agent(
            monkeypatch,
            _FakeModel(
                script=[
                    _call("propose_fields", {"fields": {"gender": bad_marker}, "evidence": "Prefer not to say"}),
                    _say("Got it! What is your child's nationality?"),
                ]
            ),
        )
        r_bad_map = _respond(s_bad_map, "Prefer not to say")
        assert r_bad_map["application_data"]["gender"] == "Prefer not to say"
        assert r_bad_map["awaiting_field"] == "nationality"

    # Genuine "skip" / "none" must STILL reject with required_field_cannot_be_declined
    for genuine_skip in ("skip", "none"):
        memory.reset_checkpointer()
        seen_rej: dict[str, str] = {}
        orig_run = agent_mod.run_agent_turn

        async def capture_run(ctx, sid, hist, **kw):
            res = await orig_run(ctx, sid, hist, **kw)
            seen_rej.update(ctx.rejections)
            return res

        monkeypatch.setattr(agent_mod, "run_agent_turn", capture_run)
        s_skip = _Session(
            topic="student_details",
            data=dict(base_data),
            history=[{"role": "assistant", "content": "What is your child's gender?"}],
        )
        _use_fake_agent(
            monkeypatch,
            _FakeModel(
                script=[
                    _call("propose_fields", {"fields": {"gender": genuine_skip}, "evidence": genuine_skip}),
                    _say("Gender is required and cannot be skipped."),
                ]
            ),
        )
        r_skip = _respond(s_skip, genuine_skip)
        assert seen_rej.get("gender") == "required_field_cannot_be_declined"
        assert "gender" not in r_skip["application_data"]
        assert r_skip["awaiting_field"] == "gender"
        monkeypatch.setattr(agent_mod, "run_agent_turn", orig_run)


def test_gender_custom_other_label_and_updates_e2e(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    base_data = {
        "student_full_name": "Aarav Verma",
        "date_of_birth": "2016-04-12",
        "_awaiting_field": "gender",
    }

    # A: propose_fields with full "Other: Two-Spirit"
    s1 = _Session(topic="student_details", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"gender": "Other: Two-Spirit"}, "evidence": "Other: Two-Spirit"}),
                _say("Noted Other: Two-Spirit. What is the nationality?"),
            ]
        ),
    )
    r1 = _respond(s1, "Other: Two-Spirit")
    assert r1["application_data"]["gender"] == "Other: Two-Spirit"
    assert r1["awaiting_field"] == "nationality"

    # B: LLM strips "Other: " prefix and proposes "Two-Spirit"
    memory.reset_checkpointer()
    s2 = _Session(topic="student_details", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call("propose_fields", {"fields": {"gender": "Two-Spirit"}, "evidence": "Two-Spirit"}),
                _say("Noted Other: Two-Spirit. What is the nationality?"),
            ]
        ),
    )
    r2 = _respond(s2, "Other: Two-Spirit")
    assert r2["application_data"]["gender"] == "Other: Two-Spirit"
    assert r2["awaiting_field"] == "nationality"

    # C: zero-tool-call safety net for "Other: Two-Spirit"
    memory.reset_checkpointer()
    s3 = _Session(topic="student_details", data=dict(base_data))
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say("Saved! What is the nationality?")]))
    r3 = _respond(s3, "Other: Two-Spirit")
    assert r3["application_data"]["gender"] == "Other: Two-Spirit"
    assert r3["awaiting_field"] == "nationality"

    # D: zero-tool-call update commands
    for update_msg, expected_gender in (
        ("Update gender to Other: Two-Spirit", "Other: Two-Spirit"),
        ("Update gender to Prefer not to say", "Prefer not to say"),
    ):
        memory.reset_checkpointer()
        s_upd = _Session(
            topic="review",
            data={**_COMPLETE_FIELDS, "gender": "Male", "_awaiting_field": None},
        )
        _use_fake_agent(monkeypatch, _FakeModel(script=[_say(f"Updated gender to {expected_gender}.")]))
        r_upd = _respond(s_upd, update_msg)
        assert r_upd["application_data"]["gender"] == expected_gender


def test_emergency_phone_edit_field_update_and_confirm_no_loop(monkeypatch):
    """Explicit phone updates under edit_field='emergency_contact_phone' validate, stage/confirm, and clear flags cleanly."""
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    base_data = {
        **_COMPLETE_FIELDS,
        "nationality": "Indian",
        "emergency_contact_phone": "+353894507487",
        "_awaiting_field": "emergency_contact_phone",
        "_edit_field": "emergency_contact_phone",
    }

    # Path A: Region mismatch staged even when LLM calls propose_fields(fields={}, edit_field="emergency_contact_phone")
    # then confirmed via tool call -> saves +353894507486 and clears _pending_confirmation and _edit_field.
    s_a = _Session(topic="review", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "Update emergency phone to +353894507486",
                    },
                ),
                _say("That is an Irish (+353) number while nationality is Indian. Please confirm +353894507486."),
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "Yes, keep +353894507486",
                    },
                ),
                _say("Updated emergency phone to +353894507486."),
            ]
        ),
    )
    r1 = _respond(s_a, "Update emergency phone to +353894507486")
    assert r1["application_data"]["emergency_contact_phone"] == "+353894507487"
    assert r1["pending_confirmation"]["field"] == "emergency_contact_phone"
    assert r1["pending_confirmation"]["value"] == "+353894507486"
    assert r1["pending_confirmation"]["reason"] == "phone_region_mismatch"
    assert "edit_field" not in r1
    assert "_edit_field" not in s_a.application_data

    r2 = _respond(s_a, "Yes, keep +353894507486")
    assert r2["application_data"]["emergency_contact_phone"] == "+353894507486"
    assert "pending_confirmation" not in r2
    assert "_pending_confirmation" not in s_a.application_data
    assert "edit_field" not in r2
    assert "_edit_field" not in s_a.application_data
    assert r2["awaiting_field"] is None

    # Path B: Confirmation turn with zero tool calls also commits and clears all pending/edit flags.
    memory.reset_checkpointer()
    s_b = _Session(topic="review", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "Update emergency phone to +353894507486",
                    },
                ),
                _say("Please confirm +353894507486."),
                _say("Confirmed and saved +353894507486!"),
            ]
        ),
    )
    rb1 = _respond(s_b, "Update emergency phone to +353894507486")
    assert rb1["pending_confirmation"]["value"] == "+353894507486"
    assert "edit_field" not in rb1
    rb2 = _respond(s_b, "Yes, keep +353894507486")
    assert rb2["application_data"]["emergency_contact_phone"] == "+353894507486"
    assert "pending_confirmation" not in rb2
    assert "_pending_confirmation" not in s_b.application_data
    assert "edit_field" not in rb2
    assert "_edit_field" not in s_b.application_data
    assert rb2["awaiting_field"] is None

    # Path C: Subsequent update while +353894507486 is pending cleanly replaces pending with +353894507485.
    memory.reset_checkpointer()
    s_c = _Session(topic="review", data=dict(base_data))
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "Update emergency phone to +353894507486",
                    },
                ),
                _say("Please confirm +353894507486."),
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "Update emergency phone to +353894507485",
                    },
                ),
                _say("Please confirm +353894507485."),
                _call(
                    "propose_fields",
                    {
                        "fields": {"emergency_contact_phone": "+353894507485"},
                        "evidence": "Yes, keep +353894507485",
                    },
                ),
                _say("Updated emergency phone to +353894507485."),
            ]
        ),
    )
    rc1 = _respond(s_c, "Update emergency phone to +353894507486")
    assert rc1["pending_confirmation"]["value"] == "+353894507486"
    rc2 = _respond(s_c, "Update emergency phone to +353894507485")
    assert rc2["pending_confirmation"]["value"] == "+353894507485"
    assert "edit_field" not in rc2
    rc3 = _respond(s_c, "Yes, keep +353894507485")
    assert rc3["application_data"]["emergency_contact_phone"] == "+353894507485"
    assert "pending_confirmation" not in rc3
    assert "edit_field" not in rc3
    assert "_pending_confirmation" not in s_c.application_data
    assert "_edit_field" not in s_c.application_data

    # Path D: Matching-region update applies immediately without confirmation loop and clears flags.
    memory.reset_checkpointer()
    s_d = _Session(
        topic="review",
        data={
            **base_data,
            "nationality": "Irish",
        },
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "Update emergency phone to +353894507486",
                    },
                ),
                _say("Updated emergency phone to +353894507486."),
            ]
        ),
    )
    rd = _respond(s_d, "Update emergency phone to +353894507486")
    assert rd["application_data"]["emergency_contact_phone"] == "+353894507486"
    assert "pending_confirmation" not in rd
    assert "_pending_confirmation" not in s_d.application_data
    assert "edit_field" not in rd
    assert "_edit_field" not in s_d.application_data
    assert rd["awaiting_field"] is None

    # Path E: Pure edit request without a number still re-opens edit_field with no errors.
    memory.reset_checkpointer()
    s_e = _Session(topic="review", data={**_COMPLETE_FIELDS, "emergency_contact_phone": "+353894507487", "_awaiting_field": None})
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _call(
                    "propose_fields",
                    {
                        "fields": {},
                        "edit_field": "emergency_contact_phone",
                        "evidence": "change emergency phone",
                    },
                ),
                _say("Sure, what is the new emergency contact phone number?"),
            ]
        ),
    )
    re_resp = _respond(s_e, "change emergency phone")
    assert re_resp["edit_field"] == "emergency_contact_phone"
    assert re_resp["awaiting_field"] == "emergency_contact_phone"
    assert "pending_confirmation" not in re_resp
    assert re_resp["application_data"]["emergency_contact_phone"] == "+353894507487"
    assert not re_resp.get("rejected_corrections")


@pytest.mark.parametrize("with_field_value", [False, True])
def test_cross_topic_marks_correction_keeps_focus_on_previous_marks(monkeypatch, with_field_value):
    """Cross-topic invalid marks correction ('no lts -90') keeps snapshot/prompt focus on previous_marks."""
    import json
    from langchain_core.messages import ToolMessage

    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    data = {
        "student_full_name": "Aarav Verma",
        "date_of_birth": "2015-04-12",
        "gender": "Male",
        "nationality": "Indian",
        "grade_applying_for": "Grade 5",
        "previous_school_name": "Lotus Public School",
        "previous_board": "CBSE",
        "previous_marks": "90%",
        "_awaiting_field": "emergency_contact_name",
    }
    s = _Session(
        topic="additional_info",
        data=data,
        history=[{"role": "assistant", "content": "Who should we list as the emergency contact name?"}],
    )
    tool_args: dict[str, Any] = {
        "fields": {"previous_marks": "-90"} if with_field_value else {},
        "edit_field": "previous_marks",
        "evidence": "no lts -90",
    }
    fake = _FakeModel(
        script=[
            _call("propose_fields", tool_args),
            _say("Previous marks cannot be negative, so I kept 90%. What should the previous marks be?"),
            _call("propose_fields", {"fields": {"previous_marks": "85%"}, "evidence": "85%"}),
            _say("Updated previous marks to 85%. Who should we list as the emergency contact name?"),
        ]
    )
    _use_fake_agent(monkeypatch, fake)

    r1 = _respond(s, "no lts -90")

    # Inspect ToolMessage output from propose_fields
    post_tool_msgs = fake.seen[1]
    tool_msg = next(m for m in post_tool_msgs if isinstance(m, ToolMessage) and m.name == "propose_fields")
    payload = json.loads(tool_msg.content) if isinstance(tool_msg.content, str) else tool_msg.content
    assert payload["rejected"] == {"previous_marks": "negative_marks"}
    assert payload["edit_field"] == "previous_marks"
    assert payload["next_field"] == "previous_marks"
    assert payload["awaiting_field"] == "previous_marks"
    assert "previous_marks" in payload["ask_next_instruction"]
    assert "emergency_contact_name" not in payload["ask_next_instruction"]
    assert payload.get("next_field_required_before_advancing") != "emergency_contact_name"

    # Inspect post-tool SystemMessage sent to the model
    sys_post = next(str(m.content) for m in post_tool_msgs if isinstance(m, SystemMessage))
    assert "NEXT FIELD BEING ASKED: previous_marks" in sys_post
    assert "AWAITING FIELD: previous_marks" in sys_post
    assert "ACTIVE EDIT (previous_marks" in sys_post
    assert "NEXT FIELD BEING ASKED: emergency_contact_name" not in sys_post

    # Inspect committed response state
    assert r1["application_data"]["previous_marks"] == "90%"
    assert r1["rejected_corrections"]["previous_marks"]["reason"] == "negative_marks"
    assert r1["edit_field"] == "previous_marks"
    assert r1["awaiting_field"] == "previous_marks"
    assert r1["current_topic"] == "additional_info"

    # Follow-up turn "85%" updates previous_marks, clears _edit_field & rejection, restores awaiting_field
    r2 = _respond(s, "85%")
    assert r2["application_data"]["previous_marks"] == "85%"
    assert "edit_field" not in r2
    assert "_edit_field" not in s.application_data
    assert "previous_marks" not in (r2.get("rejected_corrections") or {})
    assert r2["awaiting_field"] == "emergency_contact_name"
    assert r2["current_topic"] == "additional_info"


def test_edit_field_active_template_budget_and_not_in_system_prompt():
    tpl = STATE_PROMPT_TEMPLATES["edit_field_active"]
    assert len(tpl.split()) < 40
    assert tpl not in SYSTEM_PROMPT
    assert "ACTIVE EDIT" not in SYSTEM_PROMPT

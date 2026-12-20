"""Mocked unit tests for ChatbotResponse.awaiting_field consistency with inline pickers.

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
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import memory  # noqa: E402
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
    # Legacy session without _awaiting_field key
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

    # Submitted session always returns None
    s_submitted = _Session(
        topic="documents",
        status="submitted",
        data={**_COMPLETE_FIELDS, "_awaiting_field": "date_of_birth"},
    )
    assert svc_dob._session_to_response(s_submitted)["awaiting_field"] is None


def test_select_child_exposes_awaiting_field_for_dob_and_gender():
    child_no_dob_id = str(uuid4())
    s1 = _Session(
        topic="welcome",
        data={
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
        ("academic_history", "Can I change the DOB?", "date_of_birth", "Sure! What should the date of birth be?"),
        ("review", "I need to correct the date of birth", "date_of_birth", "Of course—please share the updated birth date."),
        ("academic_history", "Actually fix gender", "gender", "Sure, would you like Male, Female, or Other?"),
        ("review", "edit gender please", "gender", "No problem—what should gender be?"),
        ("review", "change phone number", "emergency_contact_phone", "Sure, what is the new emergency phone number?"),
    ],
)
def test_explicit_edit_request_without_value_sets_awaiting_field_and_preserves_reply(
    monkeypatch, topic, user_msg, expected_field, agent_reply
):
    data = dict(_COMPLETE_FIELDS)
    if topic == "academic_history":
        data.pop("previous_marks", None)
        data["_awaiting_field"] = "previous_marks"
    else:
        data["_awaiting_field"] = None

    s = _Session(topic=topic, data=data)
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say(agent_reply)]))

    resp = _respond(s, user_msg)
    assert resp["awaiting_field"] == expected_field
    assert resp["message"] == agent_reply


def test_update_dob_and_gender_with_values_clear_awaiting_field(monkeypatch):
    # Changing DOB in review
    s_change = _Session(
        topic="review",
        data={**_COMPLETE_FIELDS, "_awaiting_field": "date_of_birth"},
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

    # Re-submitting the SAME DOB in review clears awaiting_field back to None
    memory.reset_checkpointer()
    s_same = _Session(
        topic="review",
        data={**_COMPLETE_FIELDS, "date_of_birth": "2015-03-10", "_awaiting_field": "date_of_birth"},
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel(
            script=[
                _say("Got it, keeping 10 March 2015."),
            ]
        ),
    )
    r_same = _respond(s_same, "Update date of birth to 2015-03-10")
    assert r_same["application_data"]["date_of_birth"] == "2015-03-10"
    assert r_same["awaiting_field"] is None

    # Updating gender in academic_history returns awaiting_field to next missing field in topic
    memory.reset_checkpointer()
    acad_data = dict(_COMPLETE_FIELDS)
    acad_data.pop("previous_marks", None)
    acad_data["_awaiting_field"] = "gender"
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


def test_policy_question_about_changing_dob_does_not_hijack_awaiting_field(monkeypatch):
    data = dict(_COMPLETE_FIELDS)
    data.pop("previous_marks", None)
    data["_awaiting_field"] = "previous_marks"

    s = _Session(topic="academic_history", data=data)
    policy_reply = "I don't have information on changing DOB after submission in the policy documents."
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say(policy_reply)]))

    resp = _respond(s, "What is the policy for changing date of birth after submitting?")
    assert resp["awaiting_field"] == "previous_marks"
    assert resp["message"] == policy_reply

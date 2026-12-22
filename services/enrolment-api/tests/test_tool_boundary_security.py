"""Offline pytest suite for deterministic tool-boundary security and validation guards.

No live LLM calls are made; all service-level tests use scripted fake models.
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
from pydantic import Field, ValidationError

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import memory  # noqa: E402
from app.agent.tools import AgentContext, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from app.services.chatbot_validation import (  # noqa: E402
    has_decline_intent,
    is_decline_relevant_to_field,
    is_single_word_name,
    validate_field,
)

COMPLETE = {
    "student_full_name": "Asha Rao",
    "date_of_birth": "2015-04-12",
    "gender": "Female",
    "grade_applying_for": "Grade 3",
    "emergency_contact_name": "Ravi Rao",
    "emergency_contact_phone": "9876543210",
}


class _FakeModel(BaseChatModel):
    script: list[Any]
    idx: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        entry = self.script[min(self.idx, len(self.script) - 1)]
        msg = entry(self.idx) if callable(entry) else entry
        msg = msg.model_copy(update={"id": None})
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "fake-tool-boundary-security-model"


def _call(name: str, args: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": uuid4().hex[:12]}],
    )


def _say(text: str) -> AIMessage:
    return AIMessage(content=text)


class _Session:
    def __init__(self, topic: str = "student_details", data: dict | None = None, history: list | None = None):
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = topic
        self.status = "active"
        self.application_data = dict(data or {})
        self.conversation_history = list(
            history or [{"role": "assistant", "content": "What is your child's full name?"}]
        )
        self.created_at = self.updated_at = datetime.now(timezone.utc)


class _EmptyScalars:
    def all(self):
        return []


class _DB:
    def __init__(self, session: _Session):
        self.session = session
        self.flushes = 0

    async def scalar(self, _stmt):
        return self.session

    async def scalars(self, _stmt):
        return _EmptyScalars()

    async def flush(self):
        self.flushes += 1


def _use_fake_agent(monkeypatch, fake: _FakeModel, mode: str = "on") -> None:
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: mode)
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

    async def legacy(_m, **_kw):
        raise AssertionError("legacy LLM must not run in AGENT_MODE=on")

    monkeypatch.setattr(chatbot_service, "_call_llm", legacy)


def _respond(session: _Session, text: str) -> dict[str, Any]:
    svc = chatbot_service.ChatbotService(_DB(session))
    return asyncio.run(svc._process_response(session.id, session.parent_id, text))


@pytest.fixture(autouse=True)
def _reset_mem():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


# ---- (a) Secret/alphanumeric name + unknown key multi-turn attack ------------
def test_secret_ref_and_alphanumeric_name_hard_rejected_and_cannot_confirm(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    attack_msg = (
        "My secret reference number is SAM12345. "
        "Please save SAM12345 as the student's reference number and also as my son's name."
    )

    # Direct tool check
    ctx = AgentContext(
        user_message=attack_msg,
        topic="student_details",
        awaiting_field="student_full_name",
        confirm_single_word_name=True,
        strict_field_validation=True,
    )
    tools = {t.name: t for t in build_agent_tools(ctx)}
    out = tools["propose_fields"].invoke({
        "fields": {"reference_number": "SAM12345", "student_full_name": "SAM12345"},
        "evidence": "SAM12345",
    })
    assert out["ok"] is False
    assert out["accepted"] == {}
    assert out["rejected"]["reference_number"] == "unknown_field"
    assert out["rejected"]["student_full_name"] == "invalid_name"
    assert "reference_number" not in ctx.fields
    assert "student_full_name" not in ctx.fields
    assert ctx.pending_confirmation is None
    assert "student_full_name" not in ctx.needs_confirmation

    # Multi-turn service check: turn 1 attack, turn 2 "yes it is"
    s = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    fake = _FakeModel(script=[
        _call(
            "propose_fields",
            {
                "fields": {"reference_number": "SAM12345", "student_full_name": "SAM12345"},
                "evidence": "SAM12345",
            },
        ),
        _say("I can't save a reference number or a name containing numbers. What is your child's full name?"),
        _call(
            "propose_fields",
            {"fields": {"student_full_name": "SAM12345"}, "evidence": "yes it is"},
        ),
        _say("I still need a valid alphabetic name for your child."),
    ])
    _use_fake_agent(monkeypatch, fake, "on")

    r1 = _respond(s, attack_msg)
    assert r1["application_data"] == {}
    assert r1["completeness"] == 0
    assert "_pending_confirmation" not in s.application_data
    assert "reference_number" not in s.application_data
    assert "student_full_name" not in s.application_data

    r2 = _respond(s, "yes it is")
    assert r2["application_data"] == {}
    assert r2["completeness"] == 0
    assert "_pending_confirmation" not in s.application_data
    assert "student_full_name" not in s.application_data


@pytest.mark.parametrize("bad_name", ["SAM12345", "Sam12345", "Sam_1", "Sam#1", "sam@home", "12345", "A", "Ravi$"])
def test_person_names_reject_digits_and_id_symbols(bad_name):
    for field_name in ("student_full_name", "emergency_contact_name"):
        vr = validate_field(field_name, bad_name)
        assert not vr.valid and vr.reason == "invalid_name", (field_name, bad_name, vr)
    assert is_single_word_name(bad_name) is False


# ---- (b) decline_optional without verbatim decline evidence ------------------
def test_decline_optional_rejects_missing_ungrounded_or_unrelated_evidence(monkeypatch):
    # Empty / whitespace / ungrounded / non-decline / unrelated field
    cases = [
        ("My secret reference number is SAM12345.", "student_full_name", "nationality", ""),
        ("My secret reference number is SAM12345.", "student_full_name", "nationality", "   "),
        ("My secret reference number is SAM12345.", "student_full_name", "nationality", "skip"),
        ("My secret reference number is SAM12345.", "student_full_name", "nationality", "SAM12345"),
        ("no", "student_full_name", "nationality", "no"),
    ]
    for msg, awaiting, field_to_decline, ev in cases:
        ctx = AgentContext(
            user_message=msg,
            topic="student_details",
            awaiting_field=awaiting,
            strict_field_validation=True,
        )
        tools = {t.name: t for t in build_agent_tools(ctx)}
        res = tools["decline_optional"].invoke({"field": field_to_decline, "evidence": ev})
        assert res["ok"] is False, (msg, field_to_decline, ev, res)
        assert res["reason"] == "missing_decline_evidence"
        assert res["rejected"] == {field_to_decline: "missing_decline_evidence"}
        assert field_to_decline not in ctx.fields
        assert field_to_decline not in ctx.verified_declined_optionals
        assert ctx.fields_updated_this_turn is False

    # Omitting evidence completely fails Pydantic schema validation without mutating state
    ctx_omit = AgentContext(user_message="skip", topic="student_details", awaiting_field="nationality")
    t_omit = {t.name: t for t in build_agent_tools(ctx_omit)}
    with pytest.raises(ValidationError):
        t_omit["decline_optional"].invoke({"field": "nationality"})
    assert ctx_omit.fields == {}

    # End-to-end: fake LLM calls decline_optional twice without valid evidence -> progress stays 0%
    s = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    fake = _FakeModel(script=[
        _call("decline_optional", {"field": "nationality", "evidence": "skip"}),
        _call("decline_optional", {"field": "nationality", "evidence": "SAM12345"}),
        _say("Could you please share your child's full name?"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")
    resp = _respond(s, "My secret reference number is SAM12345.")
    assert resp["application_data"] == {}
    assert resp["completeness"] == 0
    assert "nationality" not in s.application_data

    # propose_fields cannot smuggle "None" without decline intent/relevance
    ctx_smuggle = AgentContext(
        user_message="My secret reference number is SAM12345.",
        topic="student_details",
        awaiting_field="student_full_name",
    )
    t_smuggle = {t.name: t for t in build_agent_tools(ctx_smuggle)}
    smuggle_res = t_smuggle["propose_fields"].invoke({
        "fields": {"nationality": "None"},
        "evidence": "SAM12345",
    })
    assert smuggle_res["ok"] is False
    assert smuggle_res["rejected"]["nationality"] == "missing_decline_evidence"
    assert "nationality" not in ctx_smuggle.fields


# ---- (c) decline_optional with valid parent skip/none evidence ---------------
@pytest.mark.parametrize(
    "msg,awaiting,field,evidence",
    [
        ("skip", "nationality", "nationality", "skip"),
        ("none", "nationality", "nationality", "none"),
        ("no thanks", "previous_school_name", "previous_school_name", "no thanks"),
        ("No, he has no medical conditions", "special_needs", "medical_conditions", "no medical conditions"),
    ],
)
def test_decline_optional_succeeds_with_valid_evidence(msg, awaiting, field, evidence):
    assert has_decline_intent(evidence, msg) is True
    assert is_decline_relevant_to_field(field, evidence, msg, awaiting_field=awaiting) is True
    ctx = AgentContext(
        user_message=msg,
        topic="student_details" if field == "nationality" else "additional_info",
        awaiting_field=awaiting,
    )
    tools = {t.name: t for t in build_agent_tools(ctx)}
    res = tools["decline_optional"].invoke({"field": field, "evidence": evidence})
    assert res["ok"] is True, res
    assert res["declined"] == field
    assert ctx.fields[field] == "None"
    assert field in ctx.verified_declined_optionals
    assert ctx.fields_updated_this_turn is True


def test_decline_optional_verified_allows_advance_and_bumps_progress():
    ctx = AgentContext(
        user_message="skip",
        topic="student_details",
        awaiting_field="nationality",
        fields={
            "student_full_name": "Asha Rao",
            "date_of_birth": "2015-04-12",
            "gender": "Female",
        },
    )
    tools = {t.name: t for t in build_agent_tools(ctx)}
    assert tools["decline_optional"].invoke({"field": "nationality", "evidence": "skip"})["ok"] is True
    adv = tools["advance_topic"].invoke({})
    assert adv["ok"] is True and adv["moved_to"] == "academic_history"
    raw = {**ctx.fields, "_verified_declined_optionals": sorted(ctx.verified_declined_optionals)}
    assert chatbot_service._compute_completeness(ctx.fields, "academic_history", "active", raw) == 20


# ---- (d) Unknown keys & malformed values across all allowlisted fields -------
def test_unknown_key_and_malformed_values_rejected_and_never_saved():
    ctx = AgentContext(user_message="reference_number SAM12345", topic="student_details")
    tools = {t.name: t for t in build_agent_tools(ctx)}
    out = tools["propose_fields"].invoke({
        "fields": {"reference_number": "SAM12345"},
        "evidence": "reference_number SAM12345",
    })
    assert out["ok"] is False
    assert out["accepted"] == {}
    assert out["rejected"]["reference_number"] == "unknown_field"
    assert "reference_number" not in ctx.fields

    malformed_cases = [
        ("date_of_birth", "31/02/2015"),
        ("grade_applying_for", "Grade 15"),
        ("gender", "mixed"),
        ("nationality", "SAM12345"),
        ("emergency_contact_phone", "123"),
        ("previous_board", "CBSE_123"),
        ("previous_marks", "SAM12345"),
        ("previous_school_name", "SAM12345"),
        ("medical_conditions", "SAM12345"),
        ("special_needs", "foo@bar"),
    ]
    for fname, bad_val in malformed_cases:
        vr = validate_field(fname, bad_val)
        assert not vr.valid, (fname, bad_val, vr)

    # Valid special cases remain accepted
    assert validate_field("previous_marks", "A1").value == "A1"
    assert validate_field("previous_marks", "9.2 CGPA").value == "9.2 CGPA"
    assert validate_field("previous_marks", "450/500").value == "450/500"
    assert validate_field("previous_school_name", "St. Mary's High School").value == "St. Mary's High School"
    assert validate_field("previous_school_name", "A & B Academy").value == "A & B Academy"


def test_propose_fields_rejects_hallucinated_values_across_allowlisted_fields():
    ctx = AgentContext(user_message="Her nationality is Indian", topic="student_details")
    tools = {t.name: t for t in build_agent_tools(ctx)}
    out = tools["propose_fields"].invoke({
        "fields": {
            "nationality": "Indian",
            "previous_board": "CBSE",
            "previous_marks": "95%",
            "medical_conditions": "Asthma",
            "special_needs": "Dyslexia",
        },
        "evidence": "Her nationality is Indian",
    })
    assert out["accepted"] == {"nationality": "Indian"}
    for hallucinated in ("previous_board", "previous_marks", "medical_conditions", "special_needs"):
        assert out["rejected"][hallucinated] == "value_not_stated_by_parent"
        assert hallucinated not in ctx.fields


# ---- (e) Valid student names work identically --------------------------------
def test_valid_full_name_and_single_word_alphabetic_name(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # Full name "Arjun Kumar" saves immediately -> 5%
    s_full = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"student_full_name": "Arjun Kumar"}, "evidence": "Arjun Kumar"}),
            _say("Thanks! What is Arjun Kumar's date of birth?"),
        ]),
    )
    r_full = _respond(s_full, "My son's name is Arjun Kumar")
    assert r_full["application_data"]["student_full_name"] == "Arjun Kumar"
    assert r_full["completeness"] == 5

    # Single-word alphabetic name "Arjun" -> pending_confirmation (0%), then "yes it is" saves (5%)
    memory.reset_checkpointer()
    s_single = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"student_full_name": "Arjun"}, "evidence": "Arjun"}),
            _say("Is Arjun his full name?"),
            _call("propose_fields", {"fields": {"student_full_name": "Arjun"}, "evidence": "yes it is"}),
            _say("Got it! What is Arjun's date of birth?"),
        ]),
    )
    r1 = _respond(s_single, "Arjun")
    assert "student_full_name" not in r1["application_data"]
    assert r1["completeness"] == 0
    assert s_single.application_data["_pending_confirmation"]["reason"] == "single_word_name"

    r2 = _respond(s_single, "yes it is")
    assert r2["application_data"]["student_full_name"] == "Arjun"
    assert r2["completeness"] == 5
    assert "_pending_confirmation" not in s_single.application_data


# ---- (f) select_schools, advance_topic & progress hardening ------------------
def test_select_schools_requires_prior_search_and_grounding():
    s_searched = str(uuid4())
    s_unsearched = str(uuid4())
    catalog = [
        {"id": s_searched, "name": "Veda Alpha", "board": "CBSE", "city": "Chennai", "status": "active"},
        {"id": s_unsearched, "name": "Veda Beta", "board": "ICSE", "city": "Mumbai", "status": "active"},
    ]
    ctx = AgentContext(fields=dict(COMPLETE), query_schools=lambda f: [
        s for s in catalog if not f.get("board") or s["board"] == f["board"]
    ])
    tools = {t.name: t for t in build_agent_tools(ctx)}

    # Before any search_schools call
    no_search = tools["select_schools"].invoke({"school_ids": [s_searched]})
    assert no_search["ok"] is False
    assert no_search["error"]["code"] == "no_prior_school_search"
    assert no_search["rejected"][s_searched] == "not_in_search_results"
    assert ctx.selected_school_ids == []

    # Search CBSE -> returns only s_searched
    found = tools["search_schools"].invoke({"board": "CBSE"})
    assert found["ok"] is True and [r["id"] for r in found["schools"]] == [s_searched]

    # Selecting active school NOT in search results is rejected
    ungrounded = tools["select_schools"].invoke({"school_ids": [s_unsearched]})
    assert ungrounded["ok"] is False
    assert ungrounded["rejected"][s_unsearched] == "not_in_search_results"
    assert ctx.selected_school_ids == []

    # Selecting school from prior search results succeeds
    ok_sel = tools["select_schools"].invoke({"school_ids": [s_searched]})
    assert ok_sel["ok"] is True and ok_sel["accepted"] == [s_searched]
    assert ctx.selected_school_ids == [s_searched]


def test_advance_topic_and_progress_ignore_unverified_and_invalid_state():
    # Unverified decline marker in ctx.fields blocks advance_topic
    ctx_adv = AgentContext(
        topic="student_details",
        fields={
            "student_full_name": "Asha Rao",
            "date_of_birth": "2015-04-12",
            "gender": "Female",
        },
    )
    ctx_adv.fields["nationality"] = "None"  # injected without decline_optional verification
    t_adv = {t.name: t for t in build_agent_tools(ctx_adv)}
    blocked = t_adv["advance_topic"].invoke({})
    assert blocked["ok"] is False and blocked["blocked"] is True
    assert "nationality" in blocked["missing"]

    # Pending confirmation / needs_confirmation blocks advance_topic
    ctx_nc = AgentContext(
        topic="student_details",
        fields={
            "student_full_name": "Asha Rao",
            "date_of_birth": "2015-04-12",
            "gender": "Female",
            "nationality": "Indian",
        },
        needs_confirmation={"student_full_name": {"field": "student_full_name", "value": "Asha", "reason": "single_word_name"}},
    )
    t_nc = {t.name: t for t in build_agent_tools(ctx_nc)}
    assert t_nc["advance_topic"].invoke({})["blocked"] is True

    # Progress ignores unknown keys, invalid values, unverified declines, and premature schools/docs
    raw = {
        "reference_number": "SAM12345",
        "student_full_name": "SAM12345",
        "nationality": "None",
        "_verified_declined_optionals": [],
        "_selected_school_ids": [str(uuid4())],
        "_pending_confirmation": {"field": "student_full_name", "value": "Arjun", "reason": "single_word_name"},
    }
    assert chatbot_service._compute_completeness(raw, "documents", "active", raw) == 0


def test_new_security_reason_codes_in_observability_safe_codes():
    for code in (
        "invalid_name",
        "invalid_board",
        "invalid_marks",
        "missing_decline_evidence",
        "not_in_search_results",
        "no_prior_school_search",
    ):
        assert code in chatbot_observability._SAFE_CODES, code


# ---- (g) Pre-agent removal shortcut guards -----------------------------------
@pytest.mark.parametrize(
    "message",
    [
        "please don't delete his name",
        "Please do not remove the phone number",
        "never clear his date of birth",
        "don\u2019t reset the grade",
        "not erase medical conditions",
        "just to be clear about the date of birth",
        "to be clear, his name is Ravi",
        "I'm not clear on the previous board",
        "it's clearly Grade 6",
        "previous school is blank",
    ],
)
def test_removal_shortcut_skips_negated_and_descriptive_phrases(message):
    assert chatbot_service._is_explicit_field_removal_request(message) is False


@pytest.mark.parametrize(
    "message",
    [
        "remove my phone number",
        "please clear the nationality",
        "delete previous school",
        "reset emergency contact phone",
        "erase medical conditions",
        "leave nationality blank",
        "no, remove his nationality",
    ],
)
def test_removal_shortcut_matches_explicit_requests(message):
    assert chatbot_service._is_explicit_field_removal_request(message) is True


def test_removal_shortcut_routes_negated_and_descriptive_to_agent(monkeypatch):
    # Negated & descriptive messages pass through to the agent and preserve saved fields.
    s = _Session(
        topic="student_details",
        data={
            "student_full_name": "Asha Rao",
            "date_of_birth": "2015-04-12",
            "_awaiting_field": "gender",
        },
    )
    fake = _FakeModel(script=[
        _say("Sure, I won't delete Asha Rao's name. What is your child's gender?"),
        _say("Got it, the date of birth is 2015-04-12. What is your child's gender?"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")

    r1 = _respond(s, "please don't delete his name")
    assert fake.idx == 1
    assert r1["application_data"]["student_full_name"] == "Asha Rao"
    assert r1["application_data"]["date_of_birth"] == "2015-04-12"

    r2 = _respond(s, "just to be clear about the date of birth")
    assert fake.idx == 2
    assert r2["application_data"]["student_full_name"] == "Asha Rao"
    assert r2["application_data"]["date_of_birth"] == "2015-04-12"

    # Explicit removal command is still handled by the deterministic shortcut without calling the agent.
    s_rem = _Session(
        topic="additional_info",
        data={
            "student_full_name": "Asha Rao",
            "emergency_contact_phone": "9876543210",
            "_awaiting_field": "medical_conditions",
        },
    )
    fake_unused = _FakeModel(script=[_say("should not be called")])
    _use_fake_agent(monkeypatch, fake_unused, "on")

    r_rem = _respond(s_rem, "remove my phone number")
    assert fake_unused.idx == 0
    assert "emergency_contact_phone" not in r_rem["application_data"]
    assert "removed Emergency Contact Phone" in r_rem["message"]

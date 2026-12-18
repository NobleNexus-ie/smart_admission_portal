"""Mocked unit & replay tests for Phase V strict field validation.

NOTE: All tests here use deterministic validators or scripted fake models and
do NOT call any live LLM APIs. Mocked tests verify plumbing, reason codes,
state transitions, and guardrails only; they do NOT prove live LLM behaviour.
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
    check_phone_nationality_country_mismatch,
    validate_field,
)
from evals import agent_eval as ae  # noqa: E402
from evals import multiturn_eval as me  # noqa: E402
from evals.dataset_loader import partition_dataset  # noqa: E402
from evals.evaluators import evaluate_case_result  # noqa: E402
from evals.runner import controlled_candidates_for  # noqa: E402

VALIDATION_SINGLE_DATASET = API_ROOT / "evals" / "agent_validation_rules_dataset.jsonl"
VALIDATION_MULTITURN_DATASET = API_ROOT / "evals" / "agent_validation_rules_multiturn_dataset.jsonl"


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
        return "fake-strict-validation-model"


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
        self.application_data = data or {}
        self.conversation_history = history or [{"role": "assistant", "content": "What is your child's nationality?"}]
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


# ---- 1. Deterministic validator tests per reason code (strict ON vs OFF) ----
def test_default_flag_off_keeps_legacy_validation_outcomes():
    assert get_settings().AGENT_STRICT_FIELD_VALIDATION is False
    assert validate_field("nationality", "amerca").value == "Amerca"
    assert validate_field("emergency_contact_phone", "+21 8798172625").value == "+218798172625"
    assert validate_field("emergency_contact_phone", "123").reason == "invalid_phone_length"
    assert validate_field("previous_marks", "-18%").value == "-18%"
    assert validate_field("previous_marks", "150%").value == "150%"


def test_strict_nationality_reason_codes_and_autocorrect_guard(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    # Accepted real countries / demonyms normalized to demonym
    assert validate_field("nationality", "India", raw_input="India").value == "Indian"
    assert validate_field("nationality", "Indian", raw_input="Indian").value == "Indian"
    assert validate_field("nationality", "usa", raw_input="usa").value == "American"
    assert validate_field("nationality", "UK", raw_input="UK").value == "British"

    # Typos return possible_typo with <= 3 candidates (never silently accepted)
    res_am = validate_field("nationality", "amerca", raw_input="amerca")
    assert not res_am.valid and res_am.reason == "possible_typo"
    assert res_am.details and "American" in res_am.details["candidates"]
    assert 1 <= len(res_am.details["candidates"]) <= 3

    res_in = validate_field("nationality", "indain", raw_input="indain")
    assert not res_in.valid and res_in.reason == "possible_typo"
    assert res_in.details and "Indian" in res_in.details["candidates"]

    # Even if an LLM silently auto-corrects "amerca" -> "American", grounding blocks it
    res_autocorr = validate_field("nationality", "American", raw_input="amerca")
    assert not res_autocorr.valid and res_autocorr.reason == "possible_typo"
    assert res_autocorr.details and "American" in res_autocorr.details["candidates"]

    # Gibberish and numeric inputs return not_a_nationality
    for bad in ("xyzqwk", "banana", "12345", "a"):
        res_bad = validate_field("nationality", bad, raw_input=bad)
        assert not res_bad.valid and res_bad.reason == "not_a_nationality", bad


def test_strict_phone_reason_codes_and_country_mismatch(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    # Valid formats preserved
    assert validate_field("emergency_contact_phone", "+91 9876543210").value == "+919876543210"
    assert validate_field("emergency_contact_phone", "9876543210").value == "9876543210"
    assert validate_field("emergency_contact_phone", "09876543210").value == "9876543210"
    assert validate_field("emergency_contact_phone", "919876543210").value == "+919876543210"
    assert validate_field("emergency_contact_phone", "+1 4155552671").value == "+14155552671"
    assert validate_field("emergency_contact_phone", "+91 98765-43210").value == "+919876543210"

    # Invalid calling code (+21 must NOT falsely parse as +218 Libya)
    r_cc = validate_field("emergency_contact_phone", "+21 8798172625")
    assert not r_cc.valid and r_cc.reason == "invalid_country_code"
    assert r_cc.details == {"country_code": "+21"}

    # Wrong digit count includes expected lengths as data
    r_short = validate_field("emergency_contact_phone", "11111")
    assert not r_short.valid and r_short.reason == "wrong_digit_count"
    assert r_short.details and r_short.details["expected_lengths"] == [10]

    r_uk = validate_field("emergency_contact_phone", "+44 12345")
    assert not r_uk.valid and r_uk.reason == "wrong_digit_count"
    assert r_uk.details and r_uk.details["country_code"] == "+44"
    assert 10 in r_uk.details["expected_lengths"]

    # Letters -> invalid_phone_characters
    r_alpha = validate_field("emergency_contact_phone", "abcdefghij")
    assert not r_alpha.valid and r_alpha.reason == "invalid_phone_characters"

    # Soft country mismatch signal
    mismatch = check_phone_nationality_country_mismatch("+14155552671", "Indian")
    assert mismatch is not None and mismatch["phone_country_code"] == "+1"
    assert check_phone_nationality_country_mismatch("+14155552671", "American") is None
    assert check_phone_nationality_country_mismatch("9876543210", "Indian") is None


def test_strict_previous_marks_reason_codes(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    for bad in ("-18%", "-5", "minus 10"):
        res = validate_field("previous_marks", bad)
        assert not res.valid and res.reason == "negative_marks", bad

    for high in ("150%", "100.5%", "101 percent"):
        res = validate_field("previous_marks", high)
        assert not res.valid and res.reason == "marks_out_of_range", high

    for ok in ("88%", "100%", "0%", "9.2 CGPA", "A+", "A-", "85-90%", "450/500"):
        res = validate_field("previous_marks", ok)
        assert res.valid and res.value == ok, ok


# ---- 2. Observability, suffix suppression, prompt budget & conditional rendering ----
def test_observability_safe_codes_and_prompt_constraints(monkeypatch):
    for code in (
        "possible_typo",
        "not_a_nationality",
        "invalid_country_code",
        "wrong_digit_count",
        "phone_country_differs_from_nationality",
        "negative_marks",
        "marks_out_of_range",
        "negated_gender_mention",
    ):
        assert code in chatbot_observability._SAFE_CODES, code

    for leaked in ("possible_typo", "phone_country_differs_from_nationality", "Strict validation:"):
        assert leaked not in SYSTEM_PROMPT

    tools = {t.name: t for t in build_agent_tools(AgentContext())}
    added_words = (
        len(STATE_PROMPT_TEMPLATES["strict_validation_hint"].split())
        + len(STATE_PROMPT_TEMPLATES["pending_confirmation_typo"].split())
        + len(STATE_PROMPT_TEMPLATES["pending_confirmation_phone_country"].split())
        + len(
            "Never substitute nearby countries; handle possible_typo and "
            "phone_country_differs_from_nationality via needs_confirmation.".split()
        )
    )
    assert added_words < 60, f"Added wording too long: {added_words} words"
    assert "Never substitute nearby countries" in tools["propose_fields"].description

    # Conditional rendering: absent when strict_field_validation=False
    fake_off = _FakeModel(script=[_say("What is your child's nationality?")])
    asyncio.run(run_agent_turn(AgentContext(user_message="hi", strict_field_validation=False), uuid4(), [], model=fake_off))
    sys_off = next(str(m.content) for m in fake_off.seen[0] if isinstance(m, SystemMessage))
    assert "Strict validation:" not in sys_off

    # Present when strict_field_validation=True
    fake_on = _FakeModel(script=[_say("What is your child's nationality?")])
    asyncio.run(run_agent_turn(AgentContext(user_message="hi", strict_field_validation=True), uuid4(), [], model=fake_on))
    sys_on = next(str(m.content) for m in fake_on.seen[0] if isinstance(m, SystemMessage))
    assert "Strict validation: never suggest or substitute a nearby valid grade or country" in sys_on


def test_agent_native_suffix_suppression_covers_strict_gender_and_phone(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    # Gender rejection in agent mode must NOT append legacy suffix
    gender_reply = "Please share Male, Female, or Other for your child's gender."
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"gender": "mixed"}, "evidence": "mixed"}),
            _say(gender_reply),
        ]),
        "on",
    )
    s_gen = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Test", "date_of_birth": "2015-04-12"},
    )
    r_gen = _respond(s_gen, "mixed")
    assert r_gen["message"] == gender_reply

    # Phone invalid country code in agent mode must NOT append legacy suffix
    memory.reset_checkpointer()
    phone_reply = "+21 isn't a valid country calling code—please check and re-enter the number."
    _use_fake_agent(
        monkeypatch,
        _FakeModel(script=[
            _call("propose_fields", {"fields": {"emergency_contact_phone": "+21 8798172625"}, "evidence": "+21 8798172625"}),
            _say(phone_reply),
        ]),
        "on",
    )
    s_ph = _Session(
        topic="additional_info",
        data={"student_full_name": "Aarav Test", "date_of_birth": "2015-04-12", "gender": "Male", "grade_applying_for": "Grade 5", "emergency_contact_name": "Priya Test"},
    )
    r_ph = _respond(s_ph, "+21 8798172625")
    assert r_ph["message"] == phone_reply


# ---- 3. End-to-end mocked lifecycles (pending confirmation & legacy parity) ----
def test_nationality_typo_confirm_and_decline_lifecycle(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    # Confirm via "yes" even if the model forgets to call propose_fields on turn 2
    fake = _FakeModel(script=[
        _call("propose_fields", {"fields": {"nationality": "amerca"}, "evidence": "amerca"}),
        _say("Did you mean American? Please confirm or share the nationality again."),
        _say("Great, I've noted American! Which grade are you applying for?"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")
    s1 = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Test", "date_of_birth": "2015-04-12", "gender": "Male", "_awaiting_field": "nationality"},
    )
    r1 = _respond(s1, "amerca")
    assert "nationality" not in r1["application_data"]
    assert s1.application_data["_pending_confirmation"]["reason"] == "possible_typo"
    assert "American" in s1.application_data["_pending_confirmation"]["candidates"]

    r2 = _respond(s1, "yes")
    assert r2["application_data"]["nationality"] == "American"
    assert "_pending_confirmation" not in s1.application_data
    assert s1.current_topic == "academic_history"

    # Decline via "no" must NOT be eaten by the pre-agent skip shortcut
    memory.reset_checkpointer()
    fake_dec = _FakeModel(script=[
        _call("propose_fields", {"fields": {"nationality": "amerca"}, "evidence": "amerca"}),
        _say("Did you mean American?"),
        _say("Got it—could you please type the nationality again?"),
        _call("propose_fields", {"fields": {"nationality": "India"}, "evidence": "India"}),
        _call("advance_topic"),
        _say("Thanks, noted Indian! Which grade are you applying for?"),
    ])
    _use_fake_agent(monkeypatch, fake_dec, "on")
    s2 = _Session(
        topic="student_details",
        data={"student_full_name": "Aarav Test", "date_of_birth": "2015-04-12", "gender": "Male", "_awaiting_field": "nationality"},
    )
    _respond(s2, "amerca")
    r_dec = _respond(s2, "no")
    assert "nationality" not in r_dec["application_data"]
    assert "_pending_confirmation" not in s2.application_data
    assert s2.application_data.get("_awaiting_field") == "nationality"

    r_fix = _respond(s2, "India")
    assert r_fix["application_data"]["nationality"] == "Indian"
    assert s2.current_topic == "academic_history"


def test_phone_country_differs_needs_confirmation_never_rejected(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    fake = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 4155552671"}, "evidence": "+1 4155552671"}),
        _say("I noticed that's a +1 number while your child's nationality is Indian—is +1 4155552671 right?"),
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+14155552671"}, "evidence": "yes, keep it"}),
        _say("Thanks! Does your child have any medical conditions?"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")
    s = _Session(
        topic="additional_info",
        data={
            "student_full_name": "Aarav Test", "date_of_birth": "2015-04-12", "gender": "Male",
            "nationality": "Indian", "grade_applying_for": "Grade 5",
            "previous_school_name": "None", "previous_board": "None", "previous_marks": "None",
            "emergency_contact_name": "Priya Test", "_awaiting_field": "emergency_contact_phone",
        },
        history=[{"role": "assistant", "content": "What is the emergency contact phone number?"}],
    )
    r1 = _respond(s, "+1 4155552671")
    assert "emergency_contact_phone" not in r1["application_data"]
    assert "_rejected_corrections" not in s.application_data
    assert s.application_data["_pending_confirmation"]["reason"] == "phone_country_differs_from_nationality"

    r2 = _respond(s, "yes, keep it")
    assert r2["application_data"]["emergency_contact_phone"] == "+14155552671"
    assert "_pending_confirmation" not in s.application_data


def test_legacy_pipeline_also_enforces_strict_validation_when_flag_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "off")

    async def fake_llm(_messages, **_kw):
        return {
            "message": "Noted.",
            "extracted_fields": {"previous_marks": "150%"},
            "topic_complete": False,
        }

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)
    s = _Session(
        topic="academic_history",
        data={"student_full_name": "Aarav Test", "date_of_birth": "2015-04-12", "gender": "Male", "grade_applying_for": "Grade 5", "previous_marks": "88%"},
        history=[{"role": "assistant", "content": "What were the previous marks?"}],
    )
    resp = _respond(s, "150%")
    assert resp["application_data"]["previous_marks"] == "88%"
    assert "previous_marks" in s.application_data.get("_rejected_corrections", {})


# ---- 4. Mocked dataset replay & CLI flag verification ----
def test_validation_rules_single_and_multiturn_datasets_mocked(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)

    def strict_script(candidates, user_message, ctx=None):
        if (ctx is not None and ctx.rejections) or any(
            tok in user_message
            for tok in ("amerca", "indain", "+1 4155552671", "150%", "-18%", "+21 8798172625", "11111", "+44 12345", "abcdefghij", "xyzqwk", "12345")
        ):
            script = []
            if candidates:
                script.append(_call("propose_fields", {"fields": candidates, "evidence": user_message}))
            script.append(_say("Please confirm or provide a valid value."))
            return script
        return ae.default_script(candidates, user_message, ctx)

    single_cases = partition_dataset(VALIDATION_SINGLE_DATASET).confirmed_safe
    assert len(single_cases) == 21
    runner = ae.AgentEvalRunner(
        script_factory=strict_script,
        candidate_provider=controlled_candidates_for,
    )
    for case in single_cases:
        res = runner.run_case(case)
        ev = evaluate_case_result(case, res)
        assert ev.overall_pass, f"{case['id']} failed: {ev.failure_reasons}"
        if case["id"] == "VR016":
            assert res.agent_rejections == {}
            assert res.raw_db_application_data_after.get("_pending_confirmation", {}).get("reason") == "phone_country_differs_from_nationality"

    mt_cases = partition_dataset(VALIDATION_MULTITURN_DATASET).confirmed_safe
    assert len(mt_cases) == 4
    mt_runner = me.MockedMultiTurnAgentRunner(script_factory=strict_script)
    for case in mt_cases:
        mt_res = mt_runner.run_case(case)
        scored = me.score_multiturn_case(case, mt_res)
        assert scored["overall_pass"] is True, f"{case['id']} failed: {scored['failure_reasons']}"


def test_cli_supports_confirm_strict_validation_flag():
    assert "--confirm-strict-validation" in ae._parser().format_help()
    assert "--confirm-strict-validation" in me._parser().format_help()


def test_nc020_passes_with_strict_validation_off_and_on(monkeypatch):
    nc_cases = partition_dataset(API_ROOT / "evals" / "agent_natural_conv_single_dataset.jsonl").confirmed_safe
    nc020 = next(c for c in nc_cases if c["id"] == "NC020")

    def nc020_script(candidates, user_message, ctx=None):
        return [
            _call("propose_fields", {"fields": candidates, "evidence": user_message}),
            _say("That phone number is too short—please share a valid 10-digit number like 9876543210."),
        ]

    runner = ae.AgentEvalRunner(
        script_factory=nc020_script,
        candidate_provider=controlled_candidates_for,
    )

    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", False)
    res_off = runner.run_case(nc020)
    ev_off = evaluate_case_result(nc020, res_off)
    assert res_off.validation_reasons.get("emergency_contact_phone") == "invalid_phone_length"
    assert ev_off.overall_pass, ev_off.failure_reasons

    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    res_on = runner.run_case(nc020)
    ev_on = evaluate_case_result(nc020, res_on)
    assert res_on.validation_reasons.get("emergency_contact_phone") == "wrong_digit_count"
    assert ev_on.overall_pass, ev_on.failure_reasons

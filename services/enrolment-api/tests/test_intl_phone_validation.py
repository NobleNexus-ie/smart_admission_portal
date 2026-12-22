"""Mocked unit & replay tests for Module 1 international phone extraction/validation.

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
from app.agent.guardrails import redact_text  # noqa: E402
from app.agent.tools import AgentContext, _grounded, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from app.services.chatbot_validation import (  # noqa: E402
    check_phone_region_mismatch,
    derive_default_phone_region,
    extract_and_validate_intl_phone,
    is_phone_region_confirmation,
    region_for_nationality,
    validate_field,
)
from evals import agent_eval as ae  # noqa: E402
from evals import multiturn_eval as me  # noqa: E402
from evals.dataset_loader import EVALUATOR_VERSION, partition_dataset  # noqa: E402
from evals.evaluators import evaluate_case_result  # noqa: E402
from evals.runner import controlled_candidates_for  # noqa: E402

INTL_PHONE_SINGLE_DATASET = API_ROOT / "evals" / "agent_intl_phone_dataset.jsonl"
INTL_PHONE_MULTITURN_DATASET = API_ROOT / "evals" / "agent_intl_phone_multiturn_dataset.jsonl"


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
        return "fake-intl-phone-model"


def _call(name: str, args: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": uuid4().hex[:12]}],
    )


def _say(text: str) -> AIMessage:
    return AIMessage(content=text)


class _Session:
    def __init__(self, topic: str = "additional_info", data: dict | None = None, history: list | None = None):
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = topic
        self.status = "active"
        self.application_data = data or {}
        self.conversation_history = history or [
            {"role": "assistant", "content": "What is the emergency contact phone number?"}
        ]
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


def _base_phone_data(**extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "student_full_name": "Aarav Test",
        "date_of_birth": "2015-04-12",
        "gender": "Male",
        "nationality": "Indian",
        "grade_applying_for": "Grade 5",
        "previous_school_name": "None",
        "previous_board": "None",
        "previous_marks": "None",
        "emergency_contact_name": "Priya Test",
        "_awaiting_field": "emergency_contact_phone",
    }
    data.update(extra)
    return data


def _respond(session: _Session, text: str) -> dict[str, Any]:
    svc = chatbot_service.ChatbotService(_DB(session))
    return asyncio.run(svc._process_response(session.id, session.parent_id, text))


@pytest.fixture(autouse=True)
def _reset_mem():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


# ---- 1. Flag-off parity ----
def test_flag_off_parity_preserves_legacy_and_strict_paths(monkeypatch):
    assert get_settings().AGENT_INTL_PHONE_VALIDATION is False
    assert get_settings().DEFAULT_PHONE_REGION == "IN"

    # Legacy default (both flags False)
    assert validate_field("emergency_contact_phone", "9876543210").value == "9876543210"
    assert validate_field("emergency_contact_phone", "+21 8798172625").value == "+218798172625"
    assert validate_field("emergency_contact_phone", "123").reason == "invalid_phone_length"

    # Strict ON, intl OFF stays unchanged
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    assert validate_field("emergency_contact_phone", "9876543210").value == "9876543210"
    assert validate_field("emergency_contact_phone", "+21 8798172625").reason == "invalid_country_code"
    assert validate_field("emergency_contact_phone", "11111").reason == "wrong_digit_count"

    # Dynamic prompt omits pending_confirmation_phone_region when not pending
    fake = _FakeModel(script=[_say("What is the emergency contact phone number?")])
    asyncio.run(
        run_agent_turn(
            AgentContext(user_message="hi", intl_phone_validation=False),
            uuid4(),
            [],
            model=fake,
        )
    )
    sys_prompt = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
    assert "phone_region_mismatch" not in sys_prompt


# ---- 2. Valid E.164 normalization across regions ----
def test_valid_e164_normalization_across_regions(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    assert region_for_nationality("Indian") == "IN"
    assert region_for_nationality("American") == "US"
    assert region_for_nationality("British") == "GB"
    assert derive_default_phone_region("American") == "US"
    assert derive_default_phone_region(None, school_region="SG") == "SG"
    assert derive_default_phone_region(None) == "IN"

    cases = [
        ("+91 98765 43210", "Indian", "+919876543210"),
        ("9876543210", "Indian", "+919876543210"),
        ("09876543210", "Indian", "+919876543210"),
        ("(415) 555-2671", "American", "+14155552671"),
        ("+44 20 7946 0958", "British", "+442079460958"),
        ("+65 9123 4567", "Singaporean", "+6591234567"),
        ("+971 50 123 4567", "Emirati", "+971501234567"),
    ]
    for raw, nat, expected_e164 in cases:
        res = extract_and_validate_intl_phone(raw, nationality=nat)
        assert res.status == "valid", f"{raw} ({nat}) -> {res}"
        assert res.e164 == expected_e164
        vf = validate_field("emergency_contact_phone", raw, nationality=nat)
        assert vf.valid and vf.value == expected_e164


# ---- 3. Sentence extraction & grounding (never trust raw LLM strings) ----
def test_sentence_extraction_and_llm_grounding(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    # Extracts phone from sentence containing an ISO date without false-positive on the date
    res = extract_and_validate_intl_phone(
        "Born 2015-04-12, call +91 98765 43210 anytime", nationality="Indian"
    )
    assert res.status == "valid"
    assert res.e164 == "+919876543210"
    assert res.raw_match == "+91 98765 43210"

    # Grounding rejects hallucinated phone number substituted by LLM
    assert not _grounded(
        "emergency_contact_phone",
        "+919123456789",
        "Call +91 98765 43210",
        intl_phone=True,
        nationality="Indian",
    )
    assert _grounded(
        "emergency_contact_phone",
        "+919876543210",
        "Call +91 98765 43210",
        intl_phone=True,
        nationality="Indian",
    )
    # Hallucinated digits on non-digit text blocked
    assert not _grounded(
        "emergency_contact_phone",
        "9876543210",
        "not a phone number",
        intl_phone=True,
        nationality="Indian",
    )

    # Tool normalizes from user_message via libphonenumber, ignoring malformed LLM formatting
    ctx = AgentContext(
        fields=_base_phone_data(),
        user_message="Reach me at 98765 43210 please",
        intl_phone_validation=True,
    )
    propose = next(t for t in build_agent_tools(ctx) if t.name == "propose_fields")
    out = propose.invoke(
        {
            "fields": {"emergency_contact_phone": "98765 43210"},
            "evidence": "98765 43210",
        }
    )
    assert out["accepted"]["emergency_contact_phone"] == "+919876543210"
    assert ctx.fields["emergency_contact_phone"] == "+919876543210"


# ---- 4, 5, 6. Unparseable, impossible length, invalid for region ----
def test_invalid_phone_categories_distinguished(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    for raw in ("hello world", "abcdefghij", "98765abc10", "+21 8798172625", "2015-04-12"):
        res = extract_and_validate_intl_phone(raw, nationality="Indian")
        assert res.status == "phone_unparseable", f"{raw!r} -> {res}"
        assert res.reason == "phone_unparseable"
        assert res.e164 is None

    for raw, nat in (
        ("12345", "Indian"),
        ("+44 12345", "British"),
        ("+91 987", "Indian"),
        ("999999999999999999", "Indian"),
        ("Call me at 12345", "Indian"),
    ):
        res = extract_and_validate_intl_phone(raw, nationality=nat)
        assert res.status == "phone_impossible_length", f"{raw!r} ({nat}) -> {res}"
        assert res.reason == "phone_impossible_length"
        assert res.e164 is None

    for raw, nat in (
        ("+91 5555555555", "Indian"),
        ("5555555555", "Indian"),
        ("+1 000 000 0000", "American"),
        ("+44 7700 900123", "British"),
    ):
        res = extract_and_validate_intl_phone(raw, nationality=nat)
        assert res.status == "phone_invalid_for_region", f"{raw!r} ({nat}) -> {res}"
        assert res.reason == "phone_invalid_for_region"
        assert res.e164 is None


# ---- 7. Country-mismatch single confirmation without loops ----
def test_phone_region_mismatch_confirm_decline_replace_and_retype(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    mismatch = check_phone_region_mismatch("+14155552671", "Indian")
    assert mismatch is not None
    assert mismatch["phone_region"] == "US"
    assert mismatch["nationality_region"] == "IN"
    assert check_phone_region_mismatch("+14155552671", "American") is None

    pending_sample = {
        "field": "emergency_contact_phone",
        "value": "+14155552671",
        "reason": "phone_region_mismatch",
        **mismatch,
    }
    assert is_phone_region_confirmation("yes, keep it", pending_sample) is True
    assert is_phone_region_confirmation("please use it", pending_sample) is True
    assert is_phone_region_confirmation("+1 415 555 2671", pending_sample) is True
    assert is_phone_region_confirmation("no, wrong number", pending_sample) is False
    assert is_phone_region_confirmation("+91 98765 43210", pending_sample) is False

    # Turn 2a: tool call with "yes, keep it"
    reply1 = "That looks like a US (+1) number while nationality is Indian. Is +1 415 555 2671 right?"
    fake_a = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 415 555 2671"}, "evidence": "+1 415 555 2671"}),
        _say(reply1),
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+14155552671"}, "evidence": "yes, keep it"}),
        _say("Got it! Any medical conditions we should know about?"),
    ])
    _use_fake_agent(monkeypatch, fake_a, "on")
    s_a = _Session(data=_base_phone_data())
    r1 = _respond(s_a, "+1 415 555 2671")
    assert r1["message"] == reply1  # no legacy suffix appended
    assert "emergency_contact_phone" not in r1["application_data"]
    assert "_rejected_corrections" not in s_a.application_data
    assert s_a.application_data["_pending_confirmation"]["reason"] == "phone_region_mismatch"
    r2 = _respond(s_a, "yes, keep it")
    assert r2["application_data"]["emergency_contact_phone"] == "+14155552671"
    assert "_pending_confirmation" not in s_a.application_data

    # Turn 2b: prose-only reply with ZERO tool calls confirms via commit gate
    memory.reset_checkpointer()
    fake_b = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 415 555 2671"}, "evidence": "+1 415 555 2671"}),
        _say(reply1),
        _say("Thanks, saved! Any medical conditions?"),
    ])
    _use_fake_agent(monkeypatch, fake_b, "on")
    s_b = _Session(data=_base_phone_data())
    _respond(s_b, "+1 415 555 2671")
    r2b = _respond(s_b, "yes, that's right")
    assert r2b["application_data"]["emergency_contact_phone"] == "+14155552671"
    assert "_pending_confirmation" not in s_b.application_data

    # Turn 2c: decline "no" -> Turn 3 "+91 98765 43210"
    memory.reset_checkpointer()
    fake_c = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 415 555 2671"}, "evidence": "+1 415 555 2671"}),
        _say(reply1),
        _say("Okay, please share the right phone number."),
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+91 98765 43210"}, "evidence": "+91 98765 43210"}),
        _say("Saved! Any medical conditions?"),
    ])
    _use_fake_agent(monkeypatch, fake_c, "on")
    s_c = _Session(data=_base_phone_data())
    _respond(s_c, "+1 415 555 2671")
    r2c = _respond(s_c, "no")
    assert "emergency_contact_phone" not in r2c["application_data"]
    assert "_pending_confirmation" not in s_c.application_data
    r3c = _respond(s_c, "+91 98765 43210")
    assert r3c["application_data"]["emergency_contact_phone"] == "+919876543210"

    # Turn 2d: direct replacement in one turn
    memory.reset_checkpointer()
    fake_d = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 415 555 2671"}, "evidence": "+1 415 555 2671"}),
        _say(reply1),
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+91 98765 43210"}, "evidence": "+91 98765 43210"}),
        _say("Updated! Any medical conditions?"),
    ])
    _use_fake_agent(monkeypatch, fake_d, "on")
    s_d = _Session(data=_base_phone_data())
    _respond(s_d, "+1 415 555 2671")
    r2d = _respond(s_d, "Actually use +91 98765 43210")
    assert r2d["application_data"]["emergency_contact_phone"] == "+919876543210"
    assert "_pending_confirmation" not in s_d.application_data

    # Turn 2e: re-typing the same mismatched number confirms without looping
    memory.reset_checkpointer()
    fake_e = _FakeModel(script=[
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 415 555 2671"}, "evidence": "+1 415 555 2671"}),
        _say(reply1),
        _call("propose_fields", {"fields": {"emergency_contact_phone": "+1 415 555 2671"}, "evidence": "+1 415 555 2671"}),
        _say("Confirmed! Any medical conditions?"),
    ])
    _use_fake_agent(monkeypatch, fake_e, "on")
    s_e = _Session(data=_base_phone_data())
    _respond(s_e, "+1 415 555 2671")
    r2e = _respond(s_e, "+1 415 555 2671")
    assert r2e["application_data"]["emergency_contact_phone"] == "+14155552671"
    assert "_pending_confirmation" not in s_e.application_data


# ---- 8. Backend purity & invariants ----
def test_backend_purity_and_invariants(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)
    for bad in ("12345", "not a phone", "+91 5555555555", "+21 8798172625"):
        res = extract_and_validate_intl_phone(bad, nationality="Indian")
        rendered = f"{res.status} {res.reason} {res.details}"
        assert "10 digits" not in rendered.lower()
        assert "must be" not in rendered.lower()
        assert "please provide" not in rendered.lower()

    assert "phone_region_mismatch" not in SYSTEM_PROMPT
    assert "phone_impossible_length" not in SYSTEM_PROMPT
    assert EVALUATOR_VERSION == "1.1.0"
    assert len(STATE_PROMPT_TEMPLATES["pending_confirmation_phone_region"].split()) < 60

    # Conditional prompt renders when pending phone_region_mismatch exists
    fake = _FakeModel(script=[_say("Confirm?")])
    asyncio.run(
        run_agent_turn(
            AgentContext(
                user_message="+1 415 555 2671",
                intl_phone_validation=True,
                pending_confirmation={
                    "field": "emergency_contact_phone",
                    "value": "+14155552671",
                    "reason": "phone_region_mismatch",
                    "phone_region": "US",
                    "nationality": "Indian",
                    "nationality_region": "IN",
                },
            ),
            uuid4(),
            [],
            model=fake,
        )
    )
    sys_prompt = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
    assert "phone_region_mismatch" in sys_prompt


# ---- 9. Observability safe codes & PII redaction ----
def test_observability_safe_codes_and_international_phone_redaction():
    for code in (
        "phone_unparseable",
        "phone_impossible_length",
        "phone_invalid_for_region",
        "phone_region_mismatch",
    ):
        assert code in chatbot_observability._SAFE_CODES, code

    for canary in ("+442079460958", "+14155552671"):
        redacted = redact_text(f"Contact phone is {canary}")
        assert canary not in redacted
        assert "[PHONE]" in redacted
        mapped = chatbot_observability._redact_mapping({"emergency_contact_phone": canary})
        assert canary not in str(mapped)


# ---- 10. Mocked dataset replay & CLI flag verification ----
def test_intl_phone_datasets_mocked_and_cli_help(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    def intl_script(candidates, user_message, ctx=None):
        script = []
        if candidates:
            script.append(_call("propose_fields", {"fields": candidates, "evidence": user_message}))
        script.append(_say("Got it—let me confirm or ask for a valid phone number."))
        return script

    single_cases = partition_dataset(INTL_PHONE_SINGLE_DATASET).confirmed_safe
    assert len(single_cases) == 10
    runner = ae.AgentEvalRunner(
        script_factory=intl_script,
        candidate_provider=controlled_candidates_for,
    )
    for case in single_cases:
        res = runner.run_case(case)
        ev = evaluate_case_result(case, res)
        assert ev.overall_pass, f"{case['id']} failed: {ev.failure_reasons}"
        if case["id"] == "PH010":
            assert res.agent_rejections == {}
            assert (
                res.raw_db_application_data_after.get("_pending_confirmation", {}).get("reason")
                == "phone_region_mismatch"
            )

    mt_cases = partition_dataset(INTL_PHONE_MULTITURN_DATASET).confirmed_safe
    assert len(mt_cases) == 3
    mt_runner = me.MockedMultiTurnAgentRunner(script_factory=intl_script)
    for case in mt_cases:
        mt_res = mt_runner.run_case(case)
        scored = me.score_multiturn_case(case, mt_res)
        assert scored["overall_pass"] is True, f"{case['id']} failed: {scored['failure_reasons']}"

    assert "--intl-phone-validation" in ae._parser().format_help()
    assert "--intl-phone-validation" in me._parser().format_help()


# ---- 11. UK Ofcom reserved/drama range intentionally invalid ----
def test_uk_ofcom_drama_range_documented_invalid_for_region(monkeypatch):
    """Document that 07700 900982 is in UK Ofcom's reserved drama range
    (07700 900000-900999): libphonenumber marks is_possible=True and is_valid=False.
    We intentionally keep is_valid_number strict for production numbers.
    """
    import phonenumbers

    monkeypatch.setattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", True)

    parsed = phonenumbers.parse("07700 900982", "GB")
    assert phonenumbers.is_possible_number(parsed) is True
    assert phonenumbers.is_valid_number(parsed) is False

    for raw in ("07700 900982", "+44 7700 900982"):
        res = extract_and_validate_intl_phone(raw, nationality="British")
        assert res.status == "phone_invalid_for_region", f"{raw!r} -> {res}"
        assert res.reason == "phone_invalid_for_region"
        assert res.e164 is None

    vf = validate_field("emergency_contact_phone", "07700 900982", nationality="British")
    assert not vf.valid
    assert vf.reason == "phone_invalid_for_region"

    # Real UK numbers remain valid (is_valid_number is NOT weakened)
    for real_uk in ("+44 20 7946 0958", "+44 7400 123456"):
        res_ok = extract_and_validate_intl_phone(real_uk, nationality="British")
        assert res_ok.status == "valid", f"{real_uk!r} -> {res_ok}"


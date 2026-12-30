"""Mocked unit tests for the natural-conversation round.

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
from app.agent.agent import SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from app.services.chatbot_validation import (  # noqa: E402
    date_of_birth_issue_from_message,
    is_greeting_or_chitchat_only,
    is_single_word_name,
    is_single_word_name_confirmation,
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
        return "fake-natural-conv-model"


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
        self.conversation_history = history or [{"role": "assistant", "content": "What is your child's full name?"}]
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


# ---- 1. Dedicated tests for each new reason code (existing outcomes intact) ----
def test_reason_code_incomplete_year_and_existing_dates_unchanged():
    for raw in ("5/6/2", "5/6/201", "5/6", "5 June", "June 5", "15th March"):
        res = validate_field("date_of_birth", raw)
        assert not res.valid and res.reason == "incomplete_year", raw

    # Existing outcomes must stay identical: May 2015 (PC013) & bare 4-digit year remain incomplete_or_unrecognized_date
    res_may = validate_field("date_of_birth", "May 2015")
    assert not res_may.valid and res_may.reason == "incomplete_or_unrecognized_date"
    res_yr = validate_field("date_of_birth", "2015")
    assert not res_yr.valid and res_yr.reason == "incomplete_or_unrecognized_date"
    assert validate_field("date_of_birth", "15 March 2015").value == "2015-03-15"
    assert validate_field("date_of_birth", "5/6/2006").reason == "ambiguous_day_month_order"


def test_reason_code_not_a_date():
    for raw in ("562", "12", "99999", "banana", "idk"):
        res = validate_field("date_of_birth", raw)
        assert not res.valid and res.reason == "not_a_date", raw


def test_reason_code_relative_date():
    for raw in ("yesterday", "last year", "2 days ago", "last monday"):
        res = validate_field("date_of_birth", raw)
        assert not res.valid and res.reason == "relative_date", raw
        assert date_of_birth_issue_from_message(raw) == "relative_date", raw


def test_reason_code_greeting_only():
    for msg in ("hi", "Hi!", "thanks", "Thank you!", "vanakkam", "namaste", "shukriya", "nandri"):
        assert is_greeting_or_chitchat_only(msg) is True, msg

    assert is_greeting_or_chitchat_only("hi my son is Aarav Kumar") is False

    ctx = AgentContext(user_message="hi", topic="student_details")
    tools = {t.name: t for t in build_agent_tools(ctx)}
    out = tools["propose_fields"].invoke({"fields": {"student_full_name": "hi"}, "evidence": "hi"})
    assert out["ok"] is False
    assert out["rejected"]["student_full_name"] == "greeting_only"
    assert "student_full_name" not in ctx.fields


def test_reason_code_single_word_name():
    assert is_single_word_name("sam") is True
    assert is_single_word_name("Sam.") is True
    assert is_single_word_name("Sam Kumar") is False
    assert is_single_word_name("12345") is False

    for topic in ("welcome", "student_details"):
        ctx = AgentContext(
            user_message="sam",
            topic=topic,
            allow_bare_name=True,
            confirm_single_word_name=True,
        )
        tools = {t.name: t for t in build_agent_tools(ctx)}
        out = tools["propose_fields"].invoke({
            "fields": {"student_full_name": "Sam"},
            "evidence": "sam",
        })
        assert out["ok"] is True
        assert out["accepted"] == {}
        assert out["rejected"] == {}
        assert out["needs_confirmation"]["student_full_name"] == {
            "field": "student_full_name",
            "value": "Sam",
            "reason": "single_word_name",
        }
        assert "student_full_name" not in ctx.fields
        assert ctx.pending_confirmation["reason"] == "single_word_name"


def test_new_reason_codes_in_observability_safe_codes():
    for code in ("single_word_name", "incomplete_year", "not_a_date", "relative_date", "greeting_only"):
        assert code in chatbot_observability._SAFE_CODES


# ---- 2. Pending confirmation lifecycle & flag-off / AGENT_MODE=off parity ----
def test_single_word_name_confirmation_lifecycle_in_welcome_and_student_details(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # A) Welcome topic: "apply for sam" holds pending_confirmation and blocks advance_topic until confirmed
    fake_welcome = _FakeModel(script=[
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "apply for sam"}),
        _call("advance_topic"),
        _say("Is Sam your child's full name, or is there a surname or middle name?"),
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "yes, that's his full name"}),
        _call("advance_topic"),
        _say("Thanks! What is Sam's date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake_welcome, "on")
    s_welcome = _Session(topic="welcome", history=[{"role": "assistant", "content": "Welcome! Who are we applying for?"}])
    r1 = _respond(s_welcome, "apply for sam")
    assert s_welcome.current_topic == "welcome"
    assert "student_full_name" not in r1["application_data"]
    assert s_welcome.application_data["_pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Sam",
        "reason": "single_word_name",
    }

    r2 = _respond(s_welcome, "yes, that's his full name")
    assert s_welcome.current_topic == "student_details"
    assert r2["application_data"]["student_full_name"] == "Sam"
    assert "_pending_confirmation" not in s_welcome.application_data

    # B) student_details topic: pre-agent "yes" is NOT hijacked while pending; multi-word override clears pending
    memory.reset_checkpointer()
    fake_sd = _FakeModel(script=[
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "sam"}),
        _say("Could you confirm if Sam is the full name or if there is a surname?"),
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "yes"}),
        _say("Got it! When was Sam born?"),
    ])
    _use_fake_agent(monkeypatch, fake_sd, "on")
    s_sd = _Session(topic="student_details")
    _respond(s_sd, "sam")
    assert s_sd.application_data.get("_pending_confirmation", {}).get("value") == "Sam"
    r_yes = _respond(s_sd, "yes")
    assert r_yes["application_data"]["student_full_name"] == "Sam"
    assert "_pending_confirmation" not in s_sd.application_data


def test_pending_confirmation_cleared_on_expand_new_child_remove_and_limit_hit(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    assert is_single_word_name_confirmation("no, his surname is Kumar", "Sam") is False
    assert is_single_word_name_confirmation("ama", "Sam") is True

    # 1) Expanding to Sam Kumar clears pending
    fake_expand = _FakeModel(script=[
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "sam"}),
        _say("Is Sam the full name?"),
        _call("propose_fields", {"fields": {"student_full_name": "Sam Kumar"}, "evidence": "Sam Kumar"}),
        _say("Thanks! What is Sam Kumar's date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake_expand, "on")
    s = _Session(topic="student_details")
    _respond(s, "sam")
    assert "_pending_confirmation" in s.application_data
    r_exp = _respond(s, "Sam Kumar")
    assert r_exp["application_data"]["student_full_name"] == "Sam Kumar"
    assert "_pending_confirmation" not in s.application_data

    # 2) __new_child__ clears pending
    s2 = _Session(topic="student_details", data={"_pending_confirmation": {"field": "student_full_name", "value": "Sam", "reason": "single_word_name"}})
    _respond(s2, "__new_child__")
    assert "_pending_confirmation" not in s2.application_data

    # 3) limit_hit rollback restores pending_confirmation and clears needs_confirmation
    ctx = AgentContext(user_message="sam", topic="student_details", confirm_single_word_name=True)
    runaway = _FakeModel(script=[lambda _i: _call("get_application_state")])
    res = asyncio.run(run_agent_turn(ctx, uuid4(), [], model=runaway))
    assert res.limit_hit is True
    assert ctx.pending_confirmation is None
    assert ctx.needs_confirmation == {}


def test_flag_default_false_and_agent_mode_off_unchanged(monkeypatch):
    assert get_settings().AGENT_CONFIRM_SINGLE_WORD_NAME is False

    # With flag False, single-word name saves immediately as before
    fake = _FakeModel(script=[
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "sam"}),
        _say("Thanks! What is Sam's date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")
    s = _Session(topic="student_details")
    resp = _respond(s, "sam")
    assert resp["application_data"]["student_full_name"] == "Sam"
    assert "_pending_confirmation" not in s.application_data

    # With AGENT_MODE=off, legacy path runs untouched
    legacy_calls = []

    async def legacy(_m, **_kw):
        legacy_calls.append(1)
        return {"message": "Legacy ask", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "off")
    monkeypatch.setattr(chatbot_service, "_call_llm", legacy)
    monkeypatch.setattr(agent_mod, "run_agent_turn", lambda *a, **k: (_ for _ in ()).throw(AssertionError("agent must not run")))
    s_off = _Session(topic="student_details")
    r_off = _respond(s_off, "hi")
    assert legacy_calls == [1] and r_off["message"]
    assert "_pending_confirmation" not in s_off.application_data


# ---- 3. Legacy _rejection_message suffix suppression & SYSTEM_PROMPT invariance ----
def test_commit_suppresses_legacy_suffix_only_for_new_codes_and_pending(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # New code (incomplete_year) -> agent wording only, no legacy suffix
    agent_reply = "That looks like an incomplete year—could you share a 4-digit year like 15/03/2016?"
    fake_new = _FakeModel(script=[
        _call("propose_fields", {"fields": {"date_of_birth": "5/6/2"}, "evidence": "5/6/2"}),
        _say(agent_reply),
    ])
    _use_fake_agent(monkeypatch, fake_new, "on")
    s_new = _Session(topic="student_details", data={"student_full_name": "Aarav Test"})
    r_new = _respond(s_new, "5/6/2")
    assert r_new["message"] == agent_reply
    assert "4-digit year for the date of birth" not in r_new["message"]

    # Existing code (invalid_calendar_date) -> keeps legacy suffix
    memory.reset_checkpointer()
    fake_old = _FakeModel(script=[
        _call("propose_fields", {"fields": {"date_of_birth": "31 Feb 2015"}, "evidence": "31 Feb 2015"}),
        _say("That date isn't valid."),
    ])
    _use_fake_agent(monkeypatch, fake_old, "on")
    s_old = _Session(topic="student_details", data={"student_full_name": "Aarav Test"})
    r_old = _respond(s_old, "31 Feb 2015")
    assert "does not exist on the calendar" in r_old["message"]


def test_system_prompt_untouched_and_dynamic_prompts_rendered():
    for leaked in ("single_word_name", "incomplete_year", "not_a_date", "PREVIOUS BOT MESSAGE", "greeting_only"):
        assert leaked not in SYSTEM_PROMPT

    ctx = AgentContext(
        user_message="hi",
        topic="student_details",
        last_assistant_message="What is your child's full name?",
        turn_signal="greeting_only",
        pending_confirmation={"field": "student_full_name", "value": "Sam", "reason": "single_word_name"},
    )
    fake = _FakeModel(script=[_say("Hello! Could you share your child's full name?")])
    asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))
    sys_msg = next(str(m.content) for m in fake.seen[0] if isinstance(m, SystemMessage))
    assert "Natural conversation:" in sys_msg
    assert "PREVIOUS BOT MESSAGE (do not repeat verbatim; rephrase if re-asking): What is your child's full name?" in sys_msg
    assert "TURN SIGNAL: greeting_only" in sys_msg
    assert "PENDING CONFIRMATION (single_word_name): student_full_name='Sam'" in sys_msg


# ---- 4. Phase N1 validator tests ----
def test_misspelled_month_date_reason():
    for raw in ("15 Mrahc 2015", "Mrahc 15, 2015", "15th Mrahc 15", "15 Mrahc 201"):
        res = validate_field("date_of_birth", raw)
        assert not res.valid and res.reason == "incomplete_or_unrecognized_date", raw
    for raw in ("562", "12", "banana"):
        res = validate_field("date_of_birth", raw)
        assert not res.valid and res.reason == "not_a_date", raw
    assert validate_field("date_of_birth", "31 Feb 2015").reason == "invalid_calendar_date"
    assert validate_field("date_of_birth", "15 March 15").reason == "two_digit_year"
    assert validate_field("date_of_birth", "5 June").reason == "incomplete_year"


def test_single_word_name_safety_net_zero_tool_calls_and_propose_without_quote(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # A) Two-turn prose-only (zero tool calls) flow: "sam" -> "yes, that's his full name"
    fake_prose = _FakeModel(script=[
        _say("Is Sam your child's full name, or is there a surname or middle name?"),
        _say("Thank you! What is Sam's date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake_prose, "on")
    s = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})

    r1 = _respond(s, "sam")
    assert "student_full_name" not in r1["application_data"]
    assert s.application_data.get("_pending_confirmation") == {
        "field": "student_full_name",
        "value": "Sam",
        "reason": "single_word_name",
    }
    assert s.application_data.get("_awaiting_field") == "student_full_name"

    r2 = _respond(s, "yes, that's his full name")
    assert r2["application_data"]["student_full_name"] == "Sam"
    assert "_pending_confirmation" not in s.application_data
    assert s.application_data.get("_awaiting_field") == "date_of_birth"

    # B) Model calls propose_fields with pending name & evidence="Sam" (not in "yes, that's his full name")
    memory.reset_checkpointer()
    fake_unquoted = _FakeModel(script=[
        _say("Is Sam the full name?"),
        _call("propose_fields", {"fields": {"student_full_name": "Sam"}, "evidence": "Sam"}),
        _say("Got it! When was Sam born?"),
    ])
    _use_fake_agent(monkeypatch, fake_unquoted, "on")
    s2 = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    _respond(s2, "sam")
    r2_b = _respond(s2, "yes, that's his full name")
    assert r2_b["application_data"]["student_full_name"] == "Sam"
    assert "_pending_confirmation" not in s2.application_data

    # C) Guards: greetings, decline markers, and flag=False do NOT stage pending_confirmation
    for non_name in ("hi", "vanakkam", "skip", "none", "yes"):
        memory.reset_checkpointer()
        _use_fake_agent(monkeypatch, _FakeModel(script=[_say("What is your child's full name?")]), "on")
        s_guard = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
        _respond(s_guard, non_name)
        assert "_pending_confirmation" not in s_guard.application_data, non_name

    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", False)
    memory.reset_checkpointer()
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say("What is your child's full name?")]), "on")
    s_off = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    _respond(s_off, "sam")
    assert "_pending_confirmation" not in s_off.application_data


def test_deterministic_topic_advance_welcome_and_correction_completion(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # 1) Welcome topic accepted without advance_topic advances to student_details, awaiting date_of_birth
    fake_welcome = _FakeModel(script=[
        _call("propose_fields", {"fields": {"student_full_name": "Sam Kumar"}, "evidence": "Sam Kumar"}),
        _say("Nice to meet Sam Kumar! What is his date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake_welcome, "on")
    s_welcome = _Session(
        topic="welcome",
        history=[{"role": "assistant", "content": "Welcome! What is your child's name?"}],
    )
    r_w = _respond(s_welcome, "Sam Kumar")
    assert r_w["application_data"]["student_full_name"] == "Sam Kumar"
    assert r_w["current_topic"] == "student_details"
    assert s_welcome.application_data.get("_awaiting_field") == "date_of_birth"

    # 1b) Welcome single-word name two-turn zero-tool confirmation advances to student_details
    memory.reset_checkpointer()
    fake_w_single = _FakeModel(script=[
        _say("Is Sam your child's full name, or is there a surname?"),
        _say("Thanks! What is Sam's date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake_w_single, "on")
    s_ws = _Session(
        topic="welcome",
        history=[{"role": "assistant", "content": "Welcome! What is your child's name?"}],
    )
    _respond(s_ws, "sam")
    assert s_ws.current_topic == "welcome"
    r_ws2 = _respond(s_ws, "yes, that's his full name")
    assert r_ws2["application_data"]["student_full_name"] == "Sam"
    assert r_ws2["current_topic"] == "student_details"
    assert s_ws.application_data.get("_awaiting_field") == "date_of_birth"

    # 2) student_details correction + completion without advance_topic advances to academic_history
    memory.reset_checkpointer()
    fake_corr = _FakeModel(script=[
        _call(
            "propose_fields",
            {
                "fields": {"date_of_birth": "12 April 2016", "nationality": "Indian"},
                "evidence": "date of birth is 12 April 2016, and nationality is Indian",
            },
        ),
        _say("Updated DOB and noted Indian! Which grade are you applying for?"),
    ])
    _use_fake_agent(monkeypatch, fake_corr, "on")
    s_sd = _Session(
        topic="student_details",
        data={
            "student_full_name": "Ananya Iyer",
            "date_of_birth": "2016-04-10",
            "gender": "Female",
            "_awaiting_field": "nationality",
        },
        history=[{"role": "assistant", "content": "What is your child's nationality?"}],
    )
    r_corr = _respond(s_sd, "sorry, date of birth is 12 April 2016, and nationality is Indian")
    assert r_corr["application_data"] == {
        "student_full_name": "Ananya Iyer",
        "date_of_birth": "2016-04-12",
        "gender": "Female",
        "nationality": "Indian",
    }
    assert r_corr["current_topic"] == "academic_history"
    assert s_sd.application_data.get("_awaiting_field") == "grade_applying_for"

    # 3) Negative guard: when a turn has a rejection alongside a valid field, do NOT advance
    memory.reset_checkpointer()
    fake_rej = _FakeModel(script=[
        _call(
            "propose_fields",
            {
                "fields": {"nationality": "Indian", "date_of_birth": "31 Feb 2016"},
                "evidence": "nationality is Indian and DOB 31 Feb 2016",
            },
        ),
        _say("Noted Indian, but 31 Feb 2016 is invalid."),
    ])
    _use_fake_agent(monkeypatch, fake_rej, "on")
    s_rej = _Session(
        topic="student_details",
        data={
            "student_full_name": "Ananya Iyer",
            "date_of_birth": "2016-04-10",
            "gender": "Female",
        },
    )
    r_rej = _respond(s_rej, "nationality is Indian and DOB 31 Feb 2016")
    assert r_rej["current_topic"] == "student_details"


def test_conditional_prompt_hints_and_system_prompt_invariance():
    assert "single-word child name" not in SYSTEM_PROMPT.lower()
    assert "correction+completion" not in SYSTEM_PROMPT.lower()

    # Single-word-name hint appears only when confirm_single_word_name=True & name missing & not pending
    ctx_on = AgentContext(user_message="sam", topic="student_details", confirm_single_word_name=True)
    fake_on = _FakeModel(script=[_say("Is Sam the full name?")])
    asyncio.run(run_agent_turn(ctx_on, uuid4(), [], model=fake_on))
    sys_on = next(str(m.content) for m in fake_on.seen[0] if isinstance(m, SystemMessage))
    assert "Single-word name: Always call propose_fields" in sys_on

    ctx_off = AgentContext(user_message="sam", topic="student_details", confirm_single_word_name=False)
    fake_off = _FakeModel(script=[_say("What is the full name?")])
    asyncio.run(run_agent_turn(ctx_off, uuid4(), [], model=fake_off))
    sys_off = next(str(m.content) for m in fake_off.seen[0] if isinstance(m, SystemMessage))
    assert "Single-word name:" not in sys_off

    # advance_after_update_hint appears after propose_fields completes student_details, not before
    ctx_adv = AgentContext(
        user_message="sorry, date of birth is 12 April 2016, and nationality is Indian",
        topic="student_details",
        fields={"student_full_name": "Ananya Iyer", "date_of_birth": "2016-04-10", "gender": "Female"},
    )
    fake_adv = _FakeModel(script=[
        _call(
            "propose_fields",
            {
                "fields": {"date_of_birth": "12 April 2016", "nationality": "Indian"},
                "evidence": "date of birth is 12 April 2016, and nationality is Indian",
            },
        ),
        _say("Which grade are you applying for?"),
    ])
    asyncio.run(run_agent_turn(ctx_adv, uuid4(), [], model=fake_adv))
    before_sys = next(str(m.content) for m in fake_adv.seen[0] if isinstance(m, SystemMessage))
    after_sys = next(str(m.content) for m in fake_adv.seen[1] if isinstance(m, SystemMessage))
    assert "correction+completion" not in before_sys
    assert "correction+completion" in after_sys


# ---- 5. Phase N2-fix regression tests: unproposed invalid date safety net ----
def test_unproposed_invalid_date_awaiting_field_and_negative_guards(monkeypatch):
    # 1) Awaiting date_of_birth + bare invalid date with zero tool calls
    for msg, expected_reason in (
        ("31 Feb 2015", "invalid_calendar_date"),
        ("5/6/2", "incomplete_year"),
    ):
        memory.reset_checkpointer()
        agent_reply = f"Please share a valid date like 15/03/2016 instead of {msg}."
        _use_fake_agent(monkeypatch, _FakeModel(script=[_say(agent_reply)]), "on")
        s = _Session(
            topic="student_details",
            data={"student_full_name": "Aarav Test", "_awaiting_field": "date_of_birth"},
            history=[{"role": "assistant", "content": "What is your child's date of birth?"}],
        )
        resp = _respond(s, msg)
        assert "date_of_birth" not in resp["application_data"]
        assert s.application_data.get("_awaiting_field") == "date_of_birth"
        assert resp["message"] == agent_reply

    # 2) Correction mentioning old valid date first, then invalid date
    memory.reset_checkpointer()
    corr_reply = "31 February 2015 is not a valid date; keeping 2015-03-15."
    _use_fake_agent(monkeypatch, _FakeModel(script=[_say(corr_reply)]), "on")
    s_corr = _Session(
        topic="student_details",
        data={"student_full_name": "Arjun", "date_of_birth": "2015-03-15"},
    )
    resp_corr = _respond(s_corr, "Change date of birth from 15 March 2015 to 31 February 2015")
    assert resp_corr["application_data"]["date_of_birth"] == "2015-03-15"
    assert s_corr.application_data["_rejected_corrections"]["date_of_birth"]["reason"] == "invalid_calendar_date"
    assert resp_corr["message"] == corr_reply

    # 3) Negative guards: valid date, vague age, incomplete month-only, and non-DOB name must NOT record rejections
    for guard_msg, guard_data in (
        ("Change DOB to 15 March 2015", {"student_full_name": "Arjun", "date_of_birth": "2015-03-10"}),
        ("He is about five years old.", {"student_full_name": "Arjun", "_awaiting_field": "date_of_birth"}),
        ("DOB is sometime in March 2015.", {"student_full_name": "Arjun", "_awaiting_field": "date_of_birth"}),
        ("My child's name is May 12", {"_awaiting_field": "student_full_name"}),
    ):
        memory.reset_checkpointer()
        _use_fake_agent(monkeypatch, _FakeModel(script=[_say("Please share a bit more detail.")]), "on")
        s_guard = _Session(topic="student_details", data=dict(guard_data))
        resp_guard = _respond(s_guard, guard_msg)
        assert "_rejected_corrections" not in s_guard.application_data, guard_msg
        assert resp_guard["message"] == "Please share a bit more detail."



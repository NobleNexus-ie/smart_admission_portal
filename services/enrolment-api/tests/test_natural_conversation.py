"""Mocked unit & replay tests for the natural-conversation round.

NOTE: All tests here use deterministic validators or scripted fake models and
do NOT call any live LLM APIs. Mocked tests verify plumbing, reason codes,
state transitions, and guardrails only; they do NOT prove live LLM behaviour.
"""
from __future__ import annotations

import asyncio
import dataclasses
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
from evals import agent_eval as ae  # noqa: E402
from evals import multiturn_eval as me  # noqa: E402
from evals.dataset_loader import partition_dataset  # noqa: E402
from evals.evaluators import (  # noqa: E402
    INFORMATIONAL_METRIC_KEYS,
    eval_reply_not_repeated,
    evaluate_case_result,
)
from evals.judge import (  # noqa: E402
    NATURAL_JUDGE_DIMENSIONS,
    NaturalConvJudge,
    summarize_natural_judge_results,
)
from evals.runner import CaseRunResult, controlled_candidates_for  # noqa: E402

NATURAL_SINGLE_DATASET = API_ROOT / "evals" / "agent_natural_conv_single_dataset.jsonl"
NATURAL_MULTITURN_DATASET = API_ROOT / "evals" / "agent_natural_conv_multiturn_dataset.jsonl"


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


# ---- 4. Informational metrics: reply_not_repeated & NaturalConvJudge gating ----
def test_reply_not_repeated_single_and_multiturn():
    assert "reply_not_repeated" in INFORMATIONAL_METRIC_KEYS
    case = {
        "id": "RNR1",
        "input": {
            "user_message": "hi",
            "conversation_history": [{"role": "assistant", "content": "What is your child's full name?"}],
        },
        "expected": {},
    }
    actual_same = CaseRunResult(
        case_id="RNR1", mode="backend_compliance", status_code=200,
        response_text="  what is your child's full name? ",
        topic_before="student_details", topic_after="student_details",
        status_before="active", status_after="active",
        state_before={}, state_after={}, raw_db_application_data_after={},
        missing_mandatory=["student_full_name"], missing_optional=[],
        extracted_candidates={}, accepted_fields={}, rejected_fields={},
        validation_reasons={}, required_checks=[], state_transitions=[],
        provider_attempts=[], final_provider=None, llm_called=False, llm_claimed_topic_complete=None,
    )
    assert eval_reply_not_repeated(case, actual_same).score == 0
    actual_diff = dataclasses.replace(actual_same, response_text="Hi there! Could you tell me your child's name?")
    assert eval_reply_not_repeated(case, actual_diff).score == 1


def test_natural_judge_gating_and_cli_flags(monkeypatch, capsys):
    with pytest.raises(RuntimeError):
        NaturalConvJudge()

    assert ae.main(["--natural-judge"]) == 2
    assert "--confirm-live" in capsys.readouterr().err
    assert me.main(["--natural-judge"]) == 2
    assert "--confirm-live" in capsys.readouterr().err

    judge = NaturalConvJudge(
        judge_callable=lambda _p: {
            "responds_to_message": 1,
            "friendly": 1,
            "clear_recovery": 1,
            "reasons": {"responds_to_message": "ok", "friendly": "warm", "clear_recovery": "clear"},
        }
    )
    case = {"id": "NJ1", "category": "greeting_chitchat", "input": {"user_message": "hi", "conversation_history": [{"role": "assistant", "content": "Child's name?"}]}, "expected": {}}
    actual = CaseRunResult(
        case_id="NJ1", mode="real_provider", status_code=200,
        response_text="Hello! What is your child's name?",
        topic_before="student_details", topic_after="student_details",
        status_before="active", status_after="active",
        state_before={}, state_after={}, raw_db_application_data_after={},
        missing_mandatory=["student_full_name"], missing_optional=[],
        extracted_candidates={}, accepted_fields={}, rejected_fields={},
        validation_reasons={}, required_checks=[], state_transitions=[],
        provider_attempts=[], final_provider="openai", llm_called=True, llm_claimed_topic_complete=None,
    )
    res = asyncio.run(judge.evaluate_case(case, actual))
    assert res.passed is True and set(res.scores) == set(NATURAL_JUDGE_DIMENSIONS)
    summary = summarize_natural_judge_results([res])
    assert summary["informational_only"] is True and summary["overall_passed"] == 1


# ---- 5. Mocked replay of both new natural-conversation datasets ----
def test_natural_conv_datasets_mocked_replay(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    single_part = partition_dataset(NATURAL_SINGLE_DATASET)
    assert single_part.total == 28
    assert len(single_part.confirmed_safe) == 23
    assert len(single_part.policy_pending) == 5

    def _nat_script(candidates, user_message, ctx=None):
        if candidates:
            return [
                _call("propose_fields", {"fields": candidates, "evidence": user_message}),
                _call("advance_topic"),
                lambda _i: _say(f"Thank you! Could you share the next detail for {ctx.topic if ctx else 'student_details'}?"),
            ]
        return [_say("Thanks for reaching out! Could you please share the requested detail in a slightly different way?")]

    s_runner = ae.AgentEvalRunner(script_factory=_nat_script, candidate_provider=controlled_candidates_for)
    for rec in single_part.confirmed_safe:
        res = s_runner.run_case(rec)
        ev_res = evaluate_case_result(rec, res)
        assert ev_res.overall_pass, (rec["id"], ev_res.failure_reasons)
        assert ev_res.informational_scores["reply_not_repeated"] == 1, rec["id"]

    mt_part = partition_dataset(NATURAL_MULTITURN_DATASET)
    assert mt_part.total == 8
    assert len(mt_part.confirmed_safe) == 8

    mt_runner = me.MockedMultiTurnAgentRunner(script_factory=_nat_script)
    for rec in mt_part.confirmed_safe:
        run_res = mt_runner.run_case(rec)
        scored = me.score_multiturn_case(rec, run_res)
        assert scored["overall_pass"] is True, (rec["id"], scored["failure_reasons"])

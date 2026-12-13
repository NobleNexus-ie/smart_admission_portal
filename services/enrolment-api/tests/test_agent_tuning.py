"""Mocked tests for agent tuning: dynamic next_field prompt, propose_fields snapshot,
declined-optional skipping, trace redaction canary, and synthetic tuning dataset replay.

No live LLM calls and no LangSmith uploads.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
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
from app.agent import guardrails, memory  # noqa: E402
from app.agent.agent import SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext, _state_snapshot, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from evals import agent_eval as ae  # noqa: E402
from evals.dataset_loader import partition_dataset  # noqa: E402
from evals.evaluators import evaluate_case_result  # noqa: E402
from evals.runner import controlled_candidates_for  # noqa: E402
from tests.test_chatbot_observability import _install_offline_langsmith_client  # noqa: E402

TUNING_DATASET = API_ROOT / "evals" / "agent_tuning_dataset.jsonl"


class _FakeToolModel(BaseChatModel):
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
        return "fake-tuning-model"


def _call(name: str, args: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": uuid4().hex[:12]}],
    )


def _say(text: str) -> AIMessage:
    return AIMessage(content=text)


def _system_text(messages: list[Any]) -> str:
    sys_msg = next(m for m in messages if isinstance(m, SystemMessage))
    return str(sys_msg.content)


@pytest.fixture(autouse=True)
def _clean_memory():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


# ---- 1. _state_prompt dynamic NEXT FIELD BEING ASKED + bare-reply rule --------
def test_state_prompt_includes_next_field_and_bare_reply_rule_dynamically():
    assert "NEXT FIELD BEING ASKED" not in SYSTEM_PROMPT
    assert "get_application_state before asking" not in SYSTEM_PROMPT.lower()

    # student_details with name/dob/gender filled -> next_field is nationality
    ctx = AgentContext(
        user_message="indian",
        topic="student_details",
        fields={
            "student_full_name": "Aarav Test",
            "date_of_birth": "2015-04-12",
            "gender": "Male",
        },
    )
    fake = _FakeToolModel(
        script=[
            _call("propose_fields", {"fields": {"nationality": "Indian"}, "evidence": "indian"}),
            _call("advance_topic"),
            _say("Which grade would you like to apply for?"),
        ]
    )
    res = asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))

    first_prompt = _system_text(fake.seen[0])
    assert "NEXT FIELD BEING ASKED: nationality" in first_prompt
    assert (
        "Rule: A short or bare reply answers nationality; never assign it to a different field."
        in first_prompt
    )

    # Mid-turn after propose_fields (before advance_topic), nationality is filled so no next_field in student_details
    second_prompt = _system_text(fake.seen[1])
    assert "NEXT FIELD BEING ASKED:" not in second_prompt

    # After advance_topic moved to academic_history, next_field becomes grade_applying_for
    third_prompt = _system_text(fake.seen[2])
    assert "NEXT FIELD BEING ASKED: grade_applying_for" in third_prompt
    assert res.topic == "academic_history"
    assert res.fields["nationality"] == "Indian"


@pytest.mark.parametrize("topic", ["welcome", "review"])
def test_state_prompt_omits_next_field_on_non_field_topics(topic):
    ctx = AgentContext(user_message="hello", topic=topic)
    fake = _FakeToolModel(script=[_say("Hello!")])
    asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))
    rendered = _system_text(fake.seen[0])
    assert "NEXT FIELD BEING ASKED" not in rendered


# ---- 2. next_field skips optional fields declined via decline_optional -------
def test_next_field_skips_declined_optional_fields():
    ctx = AgentContext(
        user_message="no",
        topic="academic_history",
        fields={"grade_applying_for": "Grade 6"},
    )
    tools = {t.name: t for t in build_agent_tools(ctx)}
    assert _state_snapshot(ctx)["next_field"] == "previous_school_name"

    declined = tools["decline_optional"].invoke({"field": "previous_school_name"})
    assert declined["ok"] is True
    assert ctx.fields["previous_school_name"] == "None"
    assert _state_snapshot(ctx)["next_field"] == "previous_board"

    fake = _FakeToolModel(script=[_say("Which board was the previous school?")])
    asyncio.run(run_agent_turn(ctx, uuid4(), [], model=fake))
    prompt = _system_text(fake.seen[0])
    assert "NEXT FIELD BEING ASKED: previous_board" in prompt

    # In student_details with required fields filled, declining nationality leaves next_field=None
    ctx_nat = AgentContext(
        user_message="skip",
        topic="student_details",
        fields={
            "student_full_name": "Aarav Test",
            "date_of_birth": "2015-04-12",
            "gender": "Male",
        },
    )
    tools_nat = {t.name: t for t in build_agent_tools(ctx_nat)}
    assert _state_snapshot(ctx_nat)["next_field"] == "nationality"
    tools_nat["decline_optional"].invoke({"field": "nationality"})
    assert _state_snapshot(ctx_nat)["next_field"] is None

    fake_nat = _FakeToolModel(script=[_say("Moving on.")])
    asyncio.run(run_agent_turn(ctx_nat, uuid4(), [], model=fake_nat))
    assert "NEXT FIELD BEING ASKED" not in _system_text(fake_nat.seen[0])


# ---- 3. propose_fields returns updated snapshot; one fewer model call --------
def test_propose_fields_returns_full_updated_snapshot_and_reduces_model_calls(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGE_GRADE_MODE", "warn")
    ctx = AgentContext(
        user_message="DOB 2023-06-01 applying for Grade 8",
        topic="academic_history",
        fields={"student_full_name": "Aarav Test"},
        pending_rejections={
            "gender": {"kept_value": "", "attempted_value": "unknown", "reason": "unsupported_gender"}
        },
    )
    tools = {t.name: t for t in build_agent_tools(ctx)}
    assert "get_application_state" in tools

    out = tools["propose_fields"].invoke({
        "fields": {"date_of_birth": "2023-06-01", "grade_applying_for": "Grade 8"},
        "evidence": "DOB 2023-06-01 applying for Grade 8",
    })
    assert out["ok"] is True
    assert out["accepted"] == {"date_of_birth": "2023-06-01", "grade_applying_for": "Grade 8"}
    assert out["rejected"] == {}
    assert out["topic"] == "academic_history"
    assert out["fields"] == {
        "student_full_name": "Aarav Test",
        "date_of_birth": "2023-06-01",
        "grade_applying_for": "Grade 8",
    }
    assert out["missing"] == out["missing_required"]
    assert "gender" in out["missing_required"]
    assert "nationality" in out["missing_optional"]
    assert out["missing_in_topic"] == ["previous_school_name", "previous_board", "previous_marks"]
    assert out["next_field"] == "previous_school_name"
    assert out["rejected_this_turn"] == {}
    assert out["pending_rejections"]["gender"]["reason"] == "unsupported_gender"
    assert out["age_grade_warning"]["grade"] == "Grade 8"

    # Normal turn completes without calling get_application_state (3 model calls instead of 4)
    ctx_turn = AgentContext(
        user_message="indian",
        topic="student_details",
        fields={
            "student_full_name": "Aarav Test",
            "date_of_birth": "2015-04-12",
            "gender": "Male",
        },
    )
    fake = _FakeToolModel(
        script=[
            _call("propose_fields", {"fields": {"nationality": "Indian"}, "evidence": "indian"}),
            _call("advance_topic"),
            _say("Great! What grade would you like to apply for?"),
        ]
    )
    res = asyncio.run(run_agent_turn(ctx_turn, uuid4(), [], model=fake))
    assert res.tool_names == ["propose_fields", "advance_topic"]
    assert "get_application_state" not in res.tool_names
    assert len(fake.seen) == 3

    # get_application_state remains callable when needed
    state_out = tools["get_application_state"].invoke({})
    assert state_out["ok"] is True and state_out["next_field"] == "previous_school_name"


# ---- 4. Trace redaction synthetic-canary test for propose_fields snapshot ----
def test_propose_fields_snapshot_redacted_in_trace_outputs_and_metadata(monkeypatch):
    canary_name = "Zoya Canary"
    canary_dob = "2015-04-12"
    canary_phone = "9876501234"
    canary_nat = "Canaryland"

    ctx = AgentContext(
        user_message=f"Name {canary_name}, DOB {canary_dob}, phone {canary_phone}, nationality {canary_nat}",
        topic="student_details",
    )
    tools = {t.name: t for t in build_agent_tools(ctx)}
    tool_output = tools["propose_fields"].invoke({
        "fields": {
            "student_full_name": canary_name,
            "date_of_birth": canary_dob,
            "emergency_contact_phone": canary_phone,
            "nationality": canary_nat,
        },
        "evidence": f"Name {canary_name}, DOB {canary_dob}",
    })
    assert tool_output["fields"]["student_full_name"] == canary_name

    # Direct policy & run-filter redaction checks
    redacted_direct = guardrails.redact_trace_payload(tool_output)
    filtered_runs = chatbot_observability._privacy_filter_run_operations([
        {
            "id": str(uuid4()),
            "name": "propose_fields",
            "run_type": "tool",
            "inputs": {"fields": {"student_full_name": canary_name}, "evidence": canary_name},
            "outputs": tool_output,
            "extra": {"metadata": {"canary": canary_nat}},
        }
    ])
    for leak in (canary_name, canary_dob, canary_phone, canary_nat):
        assert leak not in json.dumps(redacted_direct)
        assert leak not in repr(filtered_runs)

    # Full service turn with offline LangSmith transport capture
    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AGENT_MODE", "on")
    monkeypatch.setattr(get_settings(), "AGENT_MODE", "on")
    monkeypatch.setattr(
        chatbot_service,
        "settings",
        SimpleNamespace(
            OPENAI_API_KEY="synthetic-openai-key",
            GOOGLE_API_KEY="synthetic-google-key",
            LLM_MODEL="gpt-4o-mini",
            LLM_FALLBACK_MODEL="gemini-2.5-flash",
            LLM_TIMEOUT=5,
            LLM_MAX_RETRIES=0,
            AGENT_MODE="on",
            AGENT_MAX_TOOL_CALLS=8,
            AGENT_MAX_MODEL_CALLS=10,
            AGENT_MAX_TOKENS=256,
            CHATBOT_MAX_MESSAGES_PER_SESSION=100,
        ),
    )

    fake = _FakeToolModel(
        script=[
            _call(
                "propose_fields",
                {
                    "fields": {
                        "student_full_name": canary_name,
                        "date_of_birth": canary_dob,
                        "nationality": canary_nat,
                    },
                    "evidence": f"Name {canary_name}, DOB {canary_dob}",
                },
            ),
            _say("Thanks! What is your child's gender?"),
        ]
    )
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    session = SimpleNamespace(
        id=uuid4(),
        parent_id=uuid4(),
        child_id=None,
        status="active",
        current_topic="student_details",
        application_data={},
        conversation_history=[],
        updated_at=None,
    )

    class _DB:
        async def scalar(self, _stmt):
            return session

        async def flush(self):
            return None

    svc = chatbot_service.ChatbotService(_DB())
    resp = asyncio.run(svc.process_response(session.id, session.parent_id, ctx.user_message))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    assert resp["application_data"]["nationality"] == canary_nat
    captured_repr = repr(captured_runs)
    for leak in (canary_name, canary_dob, canary_phone, canary_nat, str(session.id)):
        assert leak not in captured_repr


# ---- 5. Synthetic tuning dataset partition & mocked replay -------------------
def test_agent_tuning_dataset_partition_and_mocked_replay():
    part = partition_dataset(TUNING_DATASET)
    assert part.total == 4
    assert [r["id"] for r in part.confirmed_safe] == ["AT001", "AT002", "AT004"]
    assert [r["id"] for r in part.policy_pending] == ["AT003"]

    runner = ae.AgentEvalRunner(candidate_provider=controlled_candidates_for)
    by_id = {}
    for rec in part.confirmed_safe:
        res = runner.run_case(rec)
        ev_res = evaluate_case_result(rec, res)
        assert ev_res.overall_pass, (rec["id"], ev_res.failure_reasons)
        for key, fn in ae.TRAJECTORY_FUNCS.items():
            assert fn(rec, res).score == 1, (rec["id"], key)
        by_id[rec["id"]] = res

    # AT001: bare "indian" -> nationality=Indian, no other field changed, advances to academic_history
    at001 = by_id["AT001"]
    assert at001.state_after["nationality"] == "Indian"
    assert set(at001.state_after) - set(at001.state_before) == {"nationality"}
    assert at001.topic_after == "academic_history"

    # AT002: "6th" -> Grade 6
    at002 = by_id["AT002"]
    assert at002.state_after["grade_applying_for"] == "Grade 6"
    assert at002.topic_after == "academic_history"

    # AT004: "i want to apply for krish" -> student_full_name=Krish, moves to student_details, asks DOB
    at004 = by_id["AT004"]
    assert at004.state_after["student_full_name"] == "Krish"
    assert at004.topic_after == "student_details"
    assert "date of birth" in at004.response_text.lower()

    # AT003 (policy-pending): "amerca" must not be silently saved
    at003_rec = part.policy_pending[0]
    clarify_runner = ae.AgentEvalRunner(
        script_factory=lambda _c, _m, _ctx=None: [
            _say("I didn't recognize 'amerca' as a nationality. Could you confirm your child's nationality?")
        ],
        candidate_provider=lambda _r: {},
    )
    at003 = clarify_runner.run_case(at003_rec)
    assert "nationality" not in at003.state_after
    assert at003.topic_after == "student_details"

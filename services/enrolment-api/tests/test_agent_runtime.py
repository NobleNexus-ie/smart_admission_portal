"""Agent runtime tests: model, memory, guardrails, agent loop, service wiring.

No live LLM calls: the chat model is a scripted fake. Provider objects are only
constructed (never invoked) with dummy keys.
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import guardrails, memory, model as model_mod  # noqa: E402
from app.agent.agent import SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_service  # noqa: E402


class FakeToolModel(BaseChatModel):
    """Scripted chat model. Entries are AIMessage or callable(idx) -> AIMessage."""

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
        return "fake-tool-model"


def call(name: str, args: dict | None = None, cid: str | None = None) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args or {}, "id": cid or uuid4().hex[:12]}])


def say(text: str) -> AIMessage:
    return AIMessage(content=text)


@pytest.fixture(autouse=True)
def fresh_memory():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


COMPLETE = {
    "student_full_name": "Asha Rao", "date_of_birth": "2015-04-12", "gender": "Female",
    "grade_applying_for": "Grade 3", "emergency_contact_name": "Ravi Rao",
    "emergency_contact_phone": "9876543210",
}


def run(coro):
    return asyncio.run(coro)


# ---- prompt -----------------------------------------------------------------
def test_system_prompt_under_250_tokens_and_has_required_rules():
    import tiktoken
    from app.agent.tools import _state_snapshot

    enc = tiktoken.get_encoding("cl100k_base")
    assert len(enc.encode(SYSTEM_PROMPT)) < 250
    snap = _state_snapshot(AgentContext())
    rendered = (
        f"{SYSTEM_PROMPT}\n\nCURRENT TOPIC: {snap['topic']}\n"
        f"Missing in this topic: {snap['missing_in_topic']}\n"
        f"Missing required overall: {snap['missing_required']}"
    )
    assert len(enc.encode(rendered)) < 250
    low = SYSTEM_PROMPT.lower()
    for phrase in ("never invent field values", "only record what the parent said",
                   "ask only for missing fields", "never save.",
                   "the system saves on confirmation", "only from search_policy"):
        assert phrase in low


# ---- model ------------------------------------------------------------------
def _settings(**kw):
    base = dict(OPENAI_API_KEY="", GOOGLE_API_KEY="", LLM_MODEL="gpt-4o-mini",
                LLM_FALLBACK_MODEL="gemini-2.5-flash", LLM_TIMEOUT=5, LLM_MAX_RETRIES=0,
                AGENT_MAX_TOKENS=300)
    base.update(kw)
    return SimpleNamespace(**base)


def test_model_openai_primary_gemini_fallback_temp_zero():
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_openai import ChatOpenAI

    models = model_mod.build_models(_settings(OPENAI_API_KEY="sk-test", GOOGLE_API_KEY="g-test"))
    assert isinstance(models[0], ChatOpenAI) and isinstance(models[1], ChatGoogleGenerativeAI)
    assert models[0].temperature == 0 and models[1].temperature == 0
    mw = model_mod.fallback_middleware(_settings(OPENAI_API_KEY="sk-test", GOOGLE_API_KEY="g-test"))
    assert len(mw) == 1
    assert model_mod.build_model_with_fallbacks(
        _settings(OPENAI_API_KEY="sk-test", GOOGLE_API_KEY="g-test")
    ).fallbacks


def test_model_without_keys_is_unavailable_and_gemini_only_has_no_fallback():
    with pytest.raises(model_mod.AgentUnavailable):
        model_mod.build_models(_settings())
    assert model_mod.fallback_middleware(_settings(GOOGLE_API_KEY="g-test")) == []


# ---- memory -----------------------------------------------------------------
def test_thread_config_keyed_by_session_id_and_history_seed():
    sid = uuid4()
    assert memory.thread_config(sid)["configurable"]["thread_id"] == str(sid)
    msgs = memory.history_to_messages([
        {"role": "assistant", "content": "Hi"}, {"role": "user", "content": "Asha"},
        {"role": "assistant", "content": ""}, {"role": "system", "content": "x"},
    ])
    assert [type(m).__name__ for m in msgs] == ["AIMessage", "HumanMessage"]


def test_checkpointer_carries_messages_across_turns_and_isolates_sessions():
    sid, other = uuid4(), uuid4()
    fake = FakeToolModel(script=[say("Hello!")])
    run(run_agent_turn(AgentContext(user_message="hi"), sid, [], model=fake))
    run(run_agent_turn(AgentContext(user_message="again"), sid, [], model=fake))
    second_turn_msgs = fake.seen[-1]
    assert [m.content for m in second_turn_msgs if isinstance(m, HumanMessage)] == ["hi", "again"]
    run(run_agent_turn(AgentContext(user_message="solo"), other, [], model=fake))
    assert [m.content for m in fake.seen[-1] if isinstance(m, HumanMessage)] == ["solo"]


def test_empty_thread_seeded_from_history_once():
    fake = FakeToolModel(script=[say("ok")])
    hist = [{"role": "assistant", "content": "What is the child's name?"}]
    run(run_agent_turn(AgentContext(user_message="Asha Rao"), uuid4(), hist, model=fake))
    assert any(isinstance(m, AIMessage) and "child's name" in m.content for m in fake.seen[0])


# ---- tools via the agent loop -------------------------------------------------
def test_agent_records_validated_field_with_evidence_and_replies():
    ctx = AgentContext(user_message="Her name is Asha Rao", topic="student_details")
    fake = FakeToolModel(script=[
        call("get_application_state"),
        call("propose_fields", {"fields": {"student_full_name": "Asha Rao"}, "evidence": "name is Asha Rao"}),
        say("Thanks! What is her date of birth?"),
    ])
    res = run(run_agent_turn(ctx, uuid4(), [], model=fake))
    assert res.fields["student_full_name"] == "Asha Rao"
    assert res.reply.startswith("Thanks") and res.tool_calls == 2 and not res.limit_hit


def test_propose_fields_rejects_bad_evidence_ungrounded_and_invalid_values():
    ctx = AgentContext(user_message="My son is Rohan, born 31/02/2015", fields={"date_of_birth": "2014-01-01"})
    t = {x.name: x for x in build_agent_tools(ctx)}
    bad_ev = t["propose_fields"].invoke({"fields": {"student_full_name": "Rohan"}, "evidence": "quote I made up"})
    assert bad_ev["ok"] is False and "student_full_name" not in ctx.fields
    invented = t["propose_fields"].invoke({"fields": {"student_full_name": "Vikram Sen"}, "evidence": "My son is Rohan"})
    assert invented["rejected"]["student_full_name"] == "value_not_stated_by_parent"
    invalid = t["propose_fields"].invoke({"fields": {"date_of_birth": "31/02/2015"}, "evidence": "born 31/02/2015"})
    assert "date_of_birth" in invalid["rejected"] and ctx.fields["date_of_birth"] == "2014-01-01"


def test_decline_optional_is_single_field_and_advance_topic_is_code_gated():
    ctx = AgentContext(user_message="no", topic="student_details",
                       fields={"student_full_name": "Asha Rao", "date_of_birth": "2015-04-12", "gender": "Female"})
    t = {x.name: x for x in build_agent_tools(ctx)}
    assert t["decline_optional"].invoke({"field": "nationality", "evidence": "no"})["ok"]
    assert ctx.fields["nationality"] == "None"
    assert "previous_school_name" not in ctx.fields  # no topic-wide skip
    ctx2 = AgentContext(topic="student_details", fields={"student_full_name": "Asha Rao"})
    t2 = {x.name: x for x in build_agent_tools(ctx2)}
    blocked = t2["advance_topic"].invoke({})
    assert blocked["blocked"] and "date_of_birth" in blocked["missing"] and ctx2.topic == "student_details"
    assert t["advance_topic"].invoke({})["moved_to"] == "academic_history"


def test_required_field_cannot_be_declined():
    ctx = AgentContext()
    t = {x.name: x for x in build_agent_tools(ctx)}
    with pytest.raises(Exception):  # Literal enum excludes required fields
        t["decline_optional"].invoke({"field": "gender"})


# ---- guardrails ---------------------------------------------------------------
def test_save_application_not_in_agent_tools():
    names = [t.name for t in build_agent_tools(AgentContext())]
    assert "save_application" not in names
    assert "record_field" not in names
    assert set(names) == {
        "get_application_state",
        "propose_fields",
        "decline_optional",
        "advance_topic",
        "search_schools",
        "select_schools",
        "search_policy",
    }
    assert not hasattr(guardrails, "CONFIRM_REQUIRED_TOOLS")
    assert not hasattr(guardrails, "_ConfirmGateMiddleware")


def test_tool_call_cap_is_8_and_discards_staged_changes():
    def loop(i):
        return call("decline_optional", {"field": "nationality", "evidence": "x"})

    ctx = AgentContext(user_message="x", topic="student_details")
    res = run(run_agent_turn(ctx, uuid4(), [], model=FakeToolModel(script=[loop])))
    assert res.limit_hit and res.reply == guardrails.LIMIT_REPLY
    assert res.fields == {} and ctx.fields == {} and res.tool_calls <= 8


def test_exactly_8_tool_calls_allowed():
    script = [call("get_application_state") for _ in range(8)] + [say("done")]
    res = run(run_agent_turn(AgentContext(user_message="x"), uuid4(), [], model=FakeToolModel(script=script)))
    assert not res.limit_hit and res.reply == "done" and res.tool_calls == 8


def test_pii_redaction():
    text = "Call 98765 43210 or a@b.com, DOB 2015-04-12 / 12/04/2015 / 12 April 2015"
    out = guardrails.redact_text(text)
    for leak in ("98765", "a@b.com", "2015"):
        assert leak not in out
    payload = guardrails.redact_trace_payload({"inputs": {"phone": "9876543210"}, "name": "Asha"})
    assert "9876543210" not in json.dumps(payload) and "Asha" not in json.dumps(payload)
    assert "9876543210" not in json.dumps(guardrails.redact_metadata({"k": "9876543210", "o": {"a": 1}}))


# ---- service wiring -------------------------------------------------------------
class _Session:
    def __init__(self, topic="student_details", data=None, history=None):
        from datetime import datetime, timezone

        self.id, self.parent_id = uuid4(), uuid4()
        self.current_topic, self.status = topic, "active"
        self.application_data = data or {}
        self.conversation_history = history or [{"role": "assistant", "content": "Child's name?"}]
        self.created_at = self.updated_at = datetime.now(timezone.utc)


class _DB:
    def __init__(self, session):
        self.session, self.flushes = session, 0

    async def scalar(self, _stmt):
        return self.session

    async def flush(self):
        self.flushes += 1


def _use_fake_agent(monkeypatch, fake, mode):
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: mode)
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

    async def legacy(_m):
        raise AssertionError("legacy LLM must not run")

    monkeypatch.setattr(chatbot_service, "_call_llm", legacy)


def _respond(session, text):
    svc = chatbot_service.ChatbotService(_DB(session))
    return asyncio.run(svc._process_response(session.id, session.parent_id, text))


def test_default_mode_is_off_and_legacy_path_untouched(monkeypatch):
    assert get_settings().AGENT_MODE == "off" and chatbot_service._agent_mode() == "off"
    called = []

    async def legacy(_m):
        called.append(1)
        return {"message": "legacy reply", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", legacy)
    monkeypatch.setattr(agent_mod, "run_agent_turn", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    s = _Session()
    resp = _respond(s, "Her name is Asha Rao")
    assert called == [1] and resp["message"]


@pytest.mark.parametrize("raw,expected", [("true", "on"), ("TRUE", "on"), ("1", "on"), ("on", "on"),
                                          ("shadow", "shadow"), ("false", "off"), ("", "off"), ("junk", "off")])
def test_agent_mode_parsing(monkeypatch, raw, expected):
    monkeypatch.setattr(get_settings(), "AGENT_MODE", raw)
    assert chatbot_service._agent_mode() == expected


def test_agent_on_commits_validated_fields_through_gate(monkeypatch):
    fake = FakeToolModel(script=[
        call("propose_fields", {"fields": {"student_full_name": "Asha Rao", "date_of_birth": "31/02/2015"},
                                "evidence": "Asha Rao"}),
        say("Thanks Asha's parent! That date isn't valid; what is her date of birth?"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")
    s = _Session()
    resp = _respond(s, "Her name is Asha Rao")
    assert resp["application_data"] == {"student_full_name": "Asha Rao"}
    assert "date of birth" in resp["message"] and s.conversation_history[-1]["role"] == "assistant"
    assert "date_of_birth" not in s.application_data


def test_agent_rejected_propose_fields_appends_deterministic_rejection_and_retains_old_value(monkeypatch):
    fake = FakeToolModel(script=[
        call(
            "propose_fields",
            {"fields": {"date_of_birth": "2015-02-31"}, "evidence": "31 February 2015"},
        ),
        say("Thanks!"),
    ])
    _use_fake_agent(monkeypatch, fake, "on")
    s = _Session(
        topic="student_details",
        data={"student_full_name": "Arjun", "date_of_birth": "2015-03-15"},
    )
    resp = _respond(s, "Actually, change the date of birth to 31 February 2015.")
    expected_rejection = chatbot_service._format_rejected_correction_message(
        "date_of_birth", "2015-02-31", "2015-03-15", "invalid_calendar_date"
    )
    assert expected_rejection in resp["message"]
    assert resp["application_data"]["date_of_birth"] == "2015-03-15"
    assert s.application_data["date_of_birth"] == "2015-03-15"


def test_agent_failure_falls_back_to_legacy_with_nothing_written(monkeypatch):
    class Boom(FakeToolModel):
        def _generate(self, *a, **k):
            raise RuntimeError("provider down")

    _use_fake_agent(monkeypatch, Boom(script=[say("x")]), "on")
    called = []

    async def legacy(_m):
        called.append(1)
        return {"message": "legacy took over", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", legacy)
    s = _Session()
    resp = _respond(s, "Her name is Asha Rao")
    assert called == [1] and chatbot_service._app_fields(s.application_data) == {} and resp["application_data"] == {}


def test_shadow_mode_never_writes_and_uses_legacy(monkeypatch):
    fake = FakeToolModel(script=[
        call("propose_fields", {"fields": {"student_full_name": "Asha Rao"}, "evidence": "Asha Rao"}),
        say("agent reply"),
    ])
    _use_fake_agent(monkeypatch, fake, "shadow")
    called = []

    async def legacy(_m):
        called.append(1)
        return {"message": "legacy reply", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", legacy)
    s = _Session()
    resp = _respond(s, "Her name is Asha Rao")
    assert called == [1] and fake.idx == 2
    assert "agent reply" not in json.dumps(s.conversation_history) and "agent reply" not in resp["message"]
    assert chatbot_service._app_fields(s.application_data) == {} and "student_full_name" not in s.application_data


def test_review_save_requires_parent_confirmation_message(monkeypatch):
    data = dict(COMPLETE)
    fake = FakeToolModel(script=[call("get_application_state"), say("Please confirm these details.")])
    _use_fake_agent(monkeypatch, fake, "on")
    s = _Session(topic="review", data=dict(data))
    db_unconfirmed = _DB(s)
    asyncio.run(chatbot_service.ChatbotService(db_unconfirmed)._process_response(s.id, s.parent_id, "what next?"))
    assert "_draft_confirmed" not in s.application_data

    # Non-review topic with "yes" does not confirm draft
    memory.reset_checkpointer()
    fake_non_review = FakeToolModel(script=[say("Any special needs?")])
    _use_fake_agent(monkeypatch, fake_non_review, "on")
    s_non_review = _Session(topic="additional_info", data=dict(data))
    _respond(s_non_review, "yes")
    assert "_draft_confirmed" not in s_non_review.application_data

    # Incomplete required fields on review with "yes" does not confirm draft
    memory.reset_checkpointer()
    fake_inc = FakeToolModel(script=[say("Still missing gender.")])
    _use_fake_agent(monkeypatch, fake_inc, "on")
    incomplete = {k: v for k, v in data.items() if k != "gender"}
    s_inc = _Session(topic="review", data=incomplete)
    _respond(s_inc, "yes")
    assert "_draft_confirmed" not in s_inc.application_data

    # Confirmed review turn persists through the commit gate without any save tool
    memory.reset_checkpointer()
    fake2 = FakeToolModel(script=[call("get_application_state"), say("Confirmed!")])
    _use_fake_agent(monkeypatch, fake2, "on")
    s2 = _Session(topic="review", data=dict(data))
    db_confirmed = _DB(s2)
    resp2 = asyncio.run(chatbot_service.ChatbotService(db_confirmed)._process_response(s2.id, s2.parent_id, "yes"))
    assert db_confirmed.flushes == 1
    assert s2.application_data.get("_draft_confirmed") is True
    assert resp2["application_data"]["student_full_name"] == "Asha Rao"


def test_model_fallback_middleware_recovers_on_primary_error():
    from langchain.agents.middleware import ModelFallbackMiddleware

    class PrimaryDown(FakeToolModel):
        def _generate(self, *a, **k):
            raise RuntimeError("openai 503")

    fallback = FakeToolModel(script=[
        call("propose_fields", {"fields": {"student_full_name": "Asha Rao"}, "evidence": "Asha Rao"}),
        say("Recorded via fallback model!"),
    ])
    ctx = AgentContext(user_message="Her name is Asha Rao", topic="student_details")
    res = run(
        run_agent_turn(
            ctx,
            uuid4(),
            [],
            model=PrimaryDown(script=[say("unused")]),
            extra_middleware=[ModelFallbackMiddleware(fallback)],
        )
    )
    assert res.fields["student_full_name"] == "Asha Rao"
    assert res.reply == "Recorded via fallback model!"


def test_propose_fields_rejects_parent_name_and_blocks_age_mismatch(monkeypatch):
    ctx = AgentContext(user_message="My name is Ravi Rao and I need admission", allow_bare_name=False)
    t = {x.name: x for x in build_agent_tools(ctx)}
    out = t["propose_fields"].invoke(
        {"fields": {"student_full_name": "Ravi Rao"}, "evidence": "My name is Ravi Rao"}
    )
    assert out["rejected"]["student_full_name"] == "parent_name_not_student_name"
    assert "student_full_name" not in ctx.fields

    monkeypatch.setattr(get_settings(), "AGE_GRADE_MODE", "block")
    ctx_age = AgentContext(
        fields={"date_of_birth": "2023-06-01"},
        user_message="Applying for Grade 8",
    )
    t_age = {x.name: x for x in build_agent_tools(ctx_age)}
    blocked = t_age["propose_fields"].invoke(
        {"fields": {"grade_applying_for": "Grade 8"}, "evidence": "Grade 8"}
    )
    assert blocked["rejected"]["grade_applying_for"] == "age_grade_mismatch"
    assert "grade_applying_for" not in ctx_age.fields


def test_search_and_select_schools_tools():
    s_active = str(uuid4())
    s_submitted = str(uuid4())
    s_inactive = str(uuid4())
    catalog = [
        {"id": s_active, "name": "Veda Central", "board": "CBSE", "city": "Chennai", "status": "active"},
        {"id": s_submitted, "name": "Veda North", "board": "CBSE", "city": "Chennai", "status": "active"},
        {"id": s_inactive, "name": "Veda Closed", "board": "ICSE", "city": "Chennai", "status": "inactive"},
    ]

    # Missing required fields blocks select_schools
    ctx_incomplete = AgentContext(
        fields={"student_full_name": "Asha Rao"},
        query_schools=lambda _f: catalog,
    )
    t_inc = {x.name: x for x in build_agent_tools(ctx_incomplete)}
    assert t_inc["select_schools"].invoke({"school_ids": [s_active]})["error"]["code"] == "missing_required_fields"
    assert ctx_incomplete.selected_school_ids == []

    # Complete required fields: search returns active only; select rejects inactive/submitted
    ctx = AgentContext(
        fields=dict(COMPLETE),
        query_schools=lambda _f: catalog,
        already_submitted_school_ids={s_submitted},
    )
    t = {x.name: x for x in build_agent_tools(ctx)}
    found = t["search_schools"].invoke({"board": "cbse", "city": "Chennai"})
    assert found["ok"] and {row["id"] for row in found["schools"]} == {s_active, s_submitted}

    bad_sel = t["select_schools"].invoke({"school_ids": [s_active, s_submitted, s_inactive]})
    assert not bad_sel["ok"]
    assert bad_sel["rejected"][s_submitted] == "already_submitted"
    assert bad_sel["rejected"][s_inactive] == "inactive_or_unknown"
    assert ctx.selected_school_ids == []

    good_sel = t["select_schools"].invoke({"school_ids": [s_active]})
    assert good_sel["ok"] and good_sel["accepted"] == [s_active]
    assert ctx.selected_school_ids == [s_active]


def test_after_agent_persistence_gate_skips_commit_on_limit_hit():
    commits = []

    def loop(_i):
        return call("decline_optional", {"field": "nationality", "evidence": "skip"})

    ctx_bad = AgentContext(
        user_message="skip",
        topic="student_details",
        commit_gate=lambda reply: commits.append(reply),
    )
    res_bad = run(run_agent_turn(ctx_bad, uuid4(), [], model=FakeToolModel(script=[loop])))
    assert res_bad.limit_hit and commits == [] and ctx_bad.fields == {}

    ctx_ok = AgentContext(
        user_message="Her name is Asha Rao",
        topic="student_details",
        commit_gate=lambda reply: commits.append((reply, dict(ctx_ok.fields))),
    )
    fake_ok = FakeToolModel(script=[
        call("propose_fields", {"fields": {"student_full_name": "Asha Rao"}, "evidence": "Asha Rao"}),
        say("Got it!"),
    ])
    res_ok = run(run_agent_turn(ctx_ok, uuid4(), [], model=fake_ok))
    assert not res_ok.limit_hit and commits == [("Got it!", {"student_full_name": "Asha Rao"})]


def test_router_respond_endpoint_respects_agent_mode_flag(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from app.database import get_db
    from app.deps import get_current_parent
    from app.routers import chatbot as chatbot_router

    session = _Session()
    db = _DB(session)
    app = FastAPI()
    app.include_router(chatbot_router.router, prefix="/api/v1")

    async def _override_db():
        return db

    async def _override_parent():
        return {"sub": str(session.parent_id), "role": "parent"}

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_parent] = _override_parent

    async def _post(msg: str):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/api/v1/chatbot/respond",
                json={"session_id": str(session.id), "message": msg},
            )

    # AGENT_MODE=true routes through the agent
    monkeypatch.setattr(get_settings(), "AGENT_MODE", "true")
    fake = FakeToolModel(script=[
        call("propose_fields", {"fields": {"student_full_name": "Asha Rao"}, "evidence": "Asha Rao"}),
        say("Agent handled router turn."),
    ])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])
    r = run(_post("Her name is Asha Rao"))
    assert r.status_code == 200
    body = r.json()
    assert body["message"] == "Agent handled router turn."
    assert body["application_data"]["student_full_name"] == "Asha Rao"

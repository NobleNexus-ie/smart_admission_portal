"""Phase V6 regression tests (offline, mocked LLM — proves plumbing only).

Covers:
  1) Deterministic single-word name reply classifier (affirmative/negative/other,
     typo-tolerant, closed vocabulary guard against different names).
  2) Deterministic saved-child matcher (exact vs partial vs sibling non-match)
     and child-match confirmation reply classifier.
  3) Finding A: yuga/yugashini/no/yes loop recovery, retyped identical name
     confirms, anti-loop prevents re-staging identical pending twice, 'no' sets
     needs_more_name and preserves candidate for multi-word replacement.
  4) Finding B: 'jokes' -> 'hema vathi is the full name' emits
     possible_existing_child without copying any saved data or leaking saved
     field values; 'new child' keeps typed name with empty data; 'same child'
     pre-fills after backend verification; exact match auto-selects; two-child
     prefix match targets index 1.
  5) Pending confirmation clearing on different name and select_child.
  6) Flag-off parity, prompt budget (<40 words conditional template, not in
     SYSTEM_PROMPT), safe codes, and mocked multiturn_eval on round 4 (9/9).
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

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import memory  # noqa: E402
from app.agent.agent import STATE_PROMPT_TEMPLATES, SYSTEM_PROMPT, run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services import chatbot_observability, chatbot_service  # noqa: E402
from app.services.chatbot_validation import (  # noqa: E402
    classify_child_match_reply,
    classify_single_word_name_reply,
    extract_typed_name_for_child_match,
    is_single_word_name_confirmation,
    match_saved_child,
)
from evals import multiturn_eval as mte  # noqa: E402


class _FakeModel(BaseChatModel):
    script: list[Any]
    seen: list[Any] = []
    idx: int = 0

    def __init__(self, script: list[Any]):
        super().__init__(script=script)
        object.__setattr__(self, "seen", [])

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
        return "fake-v6-model"


def _call(name: str, args: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": uuid4().hex[:12]}],
    )


def _say(text: str) -> AIMessage:
    return AIMessage(content=text)


class _Session:
    def __init__(self, topic="student_details", data=None, history=None):
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = topic
        self.status = "active"
        self.application_data = dict(data or {})
        self.conversation_history = list(
            history or [{"role": "assistant", "content": "What is your child's full name?"}]
        )
        self.created_at = self.updated_at = datetime.now(timezone.utc)


class _DB:
    def __init__(self, session):
        self.session = session
        self.flushes = 0

    async def scalar(self, _stmt):
        return self.session

    async def flush(self):
        self.flushes += 1


@pytest.fixture(autouse=True)
def _fresh_memory():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


def _use_fake_agent(monkeypatch, fake, mode="on"):
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: mode)
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])


def _respond(session, msg):
    return asyncio.run(
        chatbot_service.ChatbotService(_DB(session))._process_response(
            session.id, session.parent_id, msg
        )
    )


def _hema_child(child_id="00000000-0000-0000-0000-000000000201", name="hema"):
    return {
        "id": child_id,
        "name": name,
        "dob": "2015-03-14",
        "gender": "Female",
        "nationality": "Indian",
        "previous_school_name": "Lotus Public School",
        "previous_board": "CBSE",
        "previous_marks": "91%",
    }


# ---- 1. Classifiers & saved-child matcher ------------------------------------
@pytest.mark.parametrize(
    "reply,pending,expected",
    [
        ("yes", "Yugashini", "affirmative"),
        ("yeah", "Yugashini", "affirmative"),
        ("yep", "Yugashini", "affirmative"),
        ("correct", "Yugashini", "affirmative"),
        ("right", "Yugashini", "affirmative"),
        ("yes it is", "Yugashini", "affirmative"),
        ("yes it is the full name", "Yugashini", "affirmative"),
        ("that is the full name", "Yugashini", "affirmative"),
        ("yeah it my child's fullname", "Yugashini", "affirmative"),
        ("yeah it's my child's fulname", "Yugashini", "affirmative"),
        ("corect", "Yugashini", "affirmative"),
        ("yugashini", "Yugashini", "affirmative"),
        ("no surname", "Yugashini", "affirmative"),
        ("he doesn't have a surname", "Yugashini", "affirmative"),
        ("no", "Yugashini", "negative"),
        ("nope", "Yugashini", "negative"),
        ("there is more", "Yugashini", "negative"),
        ("he has a surname", "Yugashini", "negative"),
        ("no it is not the full name", "Yugashini", "negative"),
        ("hema vathi is the full name", "Jokes", "other"),
        ("Yugashini Devi", "Yugashini", "other"),
        ("no, his surname is Kumar", "Yugashini", "other"),
        ("what is the fee?", "Yugashini", "other"),
    ],
)
def test_classify_single_word_name_reply(reply, pending, expected):
    assert classify_single_word_name_reply(reply, pending) == expected


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("yes, same child", "same_child"),
        ("same child", "same_child"),
        ("same one", "same_child"),
        ("yes that's her", "same_child"),
        ("yes", "same_child"),
        ("no, new child", "new_child"),
        ("new child", "new_child"),
        ("no", "new_child"),
        ("not the same", "new_child"),
        ("different child", "new_child"),
        ("start fresh", "new_child"),
        ("what is the admission fee?", "other"),
    ],
)
def test_classify_child_match_reply(reply, expected):
    assert classify_child_match_reply(reply, "Hema Priya", "Hema Vathi") == expected


def test_match_saved_child_exact_partial_and_sibling_non_match():
    children = [
        {"id": "1", "name": "Aarav Test"},
        {"id": "2", "name": "Hema Priya"},
    ]
    # Exact normalized match
    m_exact = match_saved_child(children, "hema priya")
    assert m_exact is not None and m_exact["match_type"] == "exact" and m_exact["index"] == 1
    # Partial / prefix match on second child
    m_partial = match_saved_child(children, "hema vathi is the full name")
    assert m_partial is not None and m_partial["match_type"] == "partial" and m_partial["index"] == 1
    assert m_partial["typed_name"] == "Hema Vathi"
    # Sibling sharing surname only (AT008) must NOT match
    assert match_saved_child(children, "Rohan Test") is None
    assert extract_typed_name_for_child_match("yes") == ""
    assert extract_typed_name_for_child_match("no, new child") == ""


# ---- 2. Finding A: single-word name confirmation loop ------------------------
def test_finding_a_full_yugashini_sequence_and_anti_loop(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    s = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})

    # T1: yuga -> pending Yuga
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yuga"}, "evidence": "yuga"}),
            _say("Is Yuga the full name?"),
        ]),
    )
    r1 = _respond(s, "yuga")
    assert "student_full_name" not in r1["application_data"]
    assert s.application_data["_pending_confirmation"]["value"] == "Yuga"

    # T2: yugashini -> replaces pending with Yugashini
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yugashini"}, "evidence": "yugashini"}),
            _say("Is Yugashini the full name?"),
        ]),
    )
    r2 = _respond(s, "yugashini")
    assert "student_full_name" not in r2["application_data"]
    assert s.application_data["_pending_confirmation"]["value"] == "Yugashini"

    # T3: no -> clears pending, keeps candidate, sets turn_signal=needs_more_name
    seen_prompt: list[str] = []
    fake_t3 = _FakeModel([_say("Could you please share her surname or middle name?")])
    _use_fake_agent(monkeypatch, fake_t3)
    r3 = _respond(s, "no")
    seen_prompt.append(next(str(m.content) for m in fake_t3.seen[0] if isinstance(m, SystemMessage)))
    assert "TURN SIGNAL (needs_more_name): candidate='Yugashini'" in seen_prompt[0]
    assert "student_full_name" not in r3["application_data"]
    assert "_pending_confirmation" not in s.application_data
    assert s.application_data["_single_word_name_candidate"] == {"value": "Yugashini"}

    # T4: "yes it is the full name" -> accepts Yugashini and clears candidate
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yugashini"}, "evidence": "yes it is the full name"}),
            _say("Thanks! What is Yugashini's date of birth?"),
        ]),
    )
    r4 = _respond(s, "yes it is the full name")
    assert r4["application_data"]["student_full_name"] == "Yugashini"
    assert "_pending_confirmation" not in s.application_data
    assert "_single_word_name_candidate" not in s.application_data
    assert s.application_data["_awaiting_field"] == "date_of_birth"


def test_finding_a_retyped_identical_name_and_anti_loop_on_other(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    s = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yugashini"}, "evidence": "yugashini"}),
            _say("Is Yugashini the full name?"),
        ]),
    )
    _respond(s, "yugashini")
    assert s.application_data["_pending_confirmation"]["value"] == "Yugashini"

    # Unrecognized reply must NOT keep the same pending confirmation active twice in a row.
    _use_fake_agent(monkeypatch, _FakeModel([_say("Could you let me know her full name?")]))
    _respond(s, "hmm maybe")
    assert "_pending_confirmation" not in s.application_data
    assert s.application_data["_single_word_name_candidate"] == {"value": "Yugashini"}

    # Retyping identical single-word name confirms and saves immediately without re-staging.
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yugashini"}, "evidence": "yugashini"}),
            _say("Got it! What is Yugashini's date of birth?"),
        ]),
    )
    r = _respond(s, "yugashini")
    assert r["application_data"]["student_full_name"] == "Yugashini"
    assert "_pending_confirmation" not in s.application_data
    assert "_single_word_name_candidate" not in s.application_data


def test_finding_a_no_then_multiword_name_replaces_candidate(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    s = _Session(topic="student_details", data={"_awaiting_field": "student_full_name"})
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yugashini"}, "evidence": "yugashini"}),
            _say("Is Yugashini the full name?"),
        ]),
    )
    _respond(s, "yugashini")

    _use_fake_agent(monkeypatch, _FakeModel([_say("What is her surname or middle name?")]))
    _respond(s, "no")
    assert s.application_data["_single_word_name_candidate"] == {"value": "Yugashini"}

    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Yugashini Devi"}, "evidence": "Yugashini Devi"}),
            _say("Thanks! What is Yugashini Devi's date of birth?"),
        ]),
    )
    r = _respond(s, "Yugashini Devi")
    assert r["application_data"]["student_full_name"] == "Yugashini Devi"
    assert "_single_word_name_candidate" not in s.application_data
    assert "_pending_confirmation" not in s.application_data


# ---- 3. Finding B: wrong saved child never auto-loaded on partial match ------
def test_finding_b_partial_match_never_copies_or_leaks_then_new_child(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    s = _Session(
        topic="student_details",
        data={"_children": [_hema_child()], "_awaiting_field": "student_full_name"},
    )
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Jokes"}, "evidence": "jokes"}),
            _say("Is Jokes the full name?"),
        ]),
    )
    _respond(s, "jokes")
    assert s.application_data["_pending_confirmation"]["value"] == "Jokes"

    fake_t2 = _FakeModel([
        _call("propose_fields", {"fields": {"student_full_name": "Hema Vathi"}, "evidence": "hema vathi"}),
        _say("Is Hema Vathi the same child as hema on your profile, or a new child?"),
    ])
    _use_fake_agent(monkeypatch, fake_t2)
    r2 = _respond(s, "hema vathi is the full name")
    assert r2["current_topic"] == "student_details"
    assert r2["application_data"] == {}
    assert s.application_data["_pending_confirmation"] == {
        "field": "student_full_name",
        "value": "Hema Vathi",
        "reason": "possible_existing_child",
        "child_index": 0,
        "child_name": "hema",
    }
    sys_t2 = next(str(m.content) for m in fake_t2.seen[0] if isinstance(m, SystemMessage))
    assert "TURN SIGNAL (possible_existing_child): saved_child='hema' (index=0), typed_name='Hema Vathi'" in sys_t2
    # Must NOT leak any saved field values into the prompt.
    for secret_val in ("2015-03-14", "Lotus Public School", "CBSE", "91%"):
        assert secret_val not in sys_t2

    # Parent replies "no, new child" -> keeps Hema Vathi with empty saved data
    _use_fake_agent(monkeypatch, _FakeModel([_say("Got it! What is Hema Vathi's date of birth?")]))
    r3 = _respond(s, "no, new child")
    assert r3["current_topic"] == "student_details"
    assert r3["application_data"] == {"student_full_name": "Hema Vathi"}
    assert s.application_data["_skip_child_match"] is True
    assert "_pending_confirmation" not in s.application_data
    assert s.application_data["_awaiting_field"] == "date_of_birth"


def test_finding_b_partial_match_same_child_prefills_and_exact_match_auto_selects(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    # Partial match -> same child
    s1 = _Session(
        topic="student_details",
        data={"_children": [_hema_child(name="Hema Priya")], "_awaiting_field": "student_full_name"},
    )
    _use_fake_agent(monkeypatch, _FakeModel([_say("Is Hema the same child as Hema Priya or a new child?")]))
    r1 = _respond(s1, "Hema")
    assert r1["application_data"] == {}
    assert r1["current_topic"] == "student_details"

    r2 = _respond(s1, "yes, same child")
    assert r2["current_topic"] == "academic_history"
    assert r2["application_data"]["student_full_name"] == "Hema Priya"
    assert r2["application_data"]["previous_school_name"] == "Lotus Public School"
    assert "_pending_confirmation" not in s1.application_data
    assert any("Pre-filled:" in m["content"] for m in s1.conversation_history)

    # Exact match -> auto-selects without asking
    s2 = _Session(
        topic="student_details",
        data={"_children": [_hema_child(name="Hema Priya")], "_awaiting_field": "student_full_name"},
    )
    r_exact = _respond(s2, "Hema Priya")
    assert r_exact["current_topic"] == "academic_history"
    assert r_exact["application_data"]["student_full_name"] == "Hema Priya"


def test_finding_b_two_children_prefix_match_and_clear_on_different_name(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", True)
    monkeypatch.setattr(get_settings(), "AGENT_CONFIRM_SINGLE_WORD_NAME", True)

    children = [
        _hema_child("00000000-0000-0000-0000-000000000210", "Aarav Sharma"),
        _hema_child("00000000-0000-0000-0000-000000000211", "Hema Priya"),
    ]
    s = _Session(
        topic="student_details",
        data={"_children": children, "_awaiting_field": "student_full_name"},
    )
    _use_fake_agent(monkeypatch, _FakeModel([_say("Is Hema Vathi the same child as Hema Priya?")]))
    _respond(s, "Hema Vathi")
    assert s.application_data["_pending_confirmation"]["child_index"] == 1
    assert s.application_data["_pending_confirmation"]["child_name"] == "Hema Priya"

    # Stating a completely different name clears pending confirmation
    _use_fake_agent(
        monkeypatch,
        _FakeModel([
            _call("propose_fields", {"fields": {"student_full_name": "Rohan Verma"}, "evidence": "Rohan Verma"}),
            _say("Thanks! What is Rohan Verma's date of birth?"),
        ]),
    )
    r = _respond(s, "Rohan Verma")
    assert r["application_data"] == {"student_full_name": "Rohan Verma"}
    assert "_pending_confirmation" not in s.application_data


# ---- 4. Flag-off parity, prompt budget, safe codes, and round 4 mocked eval --
def test_flag_off_parity_and_prompt_budget(monkeypatch):
    assert get_settings().AGENT_STRICT_FIELD_VALIDATION is False
    # Legacy helper untouched when flag is off
    assert is_single_word_name_confirmation("that is the full name", "Yugashini") is False

    # Legacy pre-agent substring shortcut still runs when strict flag is off
    s_legacy = _Session(
        topic="student_details",
        data={"_children": [_hema_child()], "_awaiting_field": "student_full_name"},
    )
    r_legacy = _respond(s_legacy, "hema vathi is the full name")
    assert r_legacy["current_topic"] == "academic_history"
    assert r_legacy["application_data"]["student_full_name"] == "Hema"

    # Prompt budget & SYSTEM_PROMPT invariance
    tpl = STATE_PROMPT_TEMPLATES["turn_signal_clarify"]
    assert len(tpl.split()) < 40
    assert "turn_signal_clarify" not in SYSTEM_PROMPT
    assert "possible_existing_child" not in SYSTEM_PROMPT
    assert "needs_more_name" not in SYSTEM_PROMPT

    # Safe observability codes
    assert "needs_more_name" in chatbot_observability._SAFE_CODES
    assert "possible_existing_child" in chatbot_observability._SAFE_CODES

    # Flag off hides turn_signal_clarify
    fake_off = _FakeModel([_say("Ok")])
    asyncio.run(
        run_agent_turn(
            AgentContext(
                user_message="no",
                strict_field_validation=False,
                turn_signal="needs_more_name",
                turn_signal_subject="candidate='Yugashini'",
            ),
            uuid4(),
            [],
            model=fake_off,
        )
    )
    sys_off = next(str(m.content) for m in fake_off.seen[0] if isinstance(m, SystemMessage))
    assert "TURN SIGNAL (needs_more_name)" not in sys_off


def test_round4_dataset_mocked_multiturn_eval_passes():
    dataset_path = API_ROOT / "evals" / "agent_natural_conv_round4_dataset.jsonl"
    summary = mte.run_multiturn_eval(
        dataset_path=dataset_path,
        agent_model="mocked",
        confirm_single_word_name=True,
        confirm_strict_validation=True,
    )
    assert summary["cases_selected"] == 9
    assert summary["runs_passed"] == 9, summary["failures"]

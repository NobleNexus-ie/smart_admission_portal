"""Regression tests for _awaiting_field state tracking and topic-completing acknowledgements."""

from __future__ import annotations

import copy
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod, memory
from app.database import get_db
from app.deps import get_current_parent
from app.models.chatbot_session import ChatbotSession
from app.routers import chatbot as chatbot_router
from app.services import chatbot_service
from app.utils.errors import AppError, app_error_handler, validation_exception_handler
from tests.test_agent_runtime import FakeToolModel, call, say
from tests.test_parent_chatbot_dataset import APIClient, ChatDB, ChatSession, make_api


WELCOME_WORDINGS_NO_NAME = [
    "Hi Priya! Which child are we applying for today — Aarav, Hema, or Arjun?",
    "Welcome back! Who would you like to enrol today?",
    "Hello! Tell me which kid you're applying for.",
]


class _ScalarsResult:
    def __init__(self, rows: list):
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


class _LifecycleDB:
    """In-memory DB double supporting /start, /respond, /summary, and /select-child."""

    def __init__(self, parent_id):
        self.parent_id = parent_id
        self.session: ChatbotSession | None = None
        self.flush_count = 0

    def add(self, obj) -> None:
        if isinstance(obj, ChatbotSession):
            if obj.id is None:
                obj.id = uuid4()
            now = datetime.now(timezone.utc)
            if obj.created_at is None:
                obj.created_at = now
            if obj.updated_at is None:
                obj.updated_at = now
            self.session = obj

    async def scalar(self, statement):
        sql_text = str(statement)
        if "count(" in sql_text.lower():
            return 0
        return self.session

    async def scalars(self, _statement):
        return _ScalarsResult([])

    async def flush(self) -> None:
        self.flush_count += 1


def _make_at008_children():
    return [
        SimpleNamespace(
            id=uuid4(),
            full_name="Aarav Sharma",
            date_of_birth="2016-04-10",
            gender="Male",
            nationality="Indian",
            previous_school_name="Lotus Public School",
            previous_board="CBSE",
            previous_grade="Grade 3",
            previous_marks="89%",
            medical_conditions=None,
            special_needs=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            full_name="Hema Sharma",
            date_of_birth="2018-07-22",
            gender="Female",
            nationality="Indian",
            previous_school_name=None,
            previous_board=None,
            previous_grade=None,
            previous_marks=None,
            medical_conditions=None,
            special_needs=None,
        ),
        SimpleNamespace(
            id=uuid4(),
            full_name="Arjun Sharma",
            date_of_birth="2014-01-15",
            gender="Male",
            nationality="Indian",
            previous_school_name="Sunrise Academy",
            previous_board="ICSE",
            previous_grade="Grade 5",
            previous_marks="92%",
            medical_conditions="None",
            special_needs="None",
        ),
    ]


def _build_at008_api(monkeypatch, welcome_message: str, respond_results: list[dict] | None = None):
    parent_id = uuid4()
    db = _LifecycleDB(parent_id)
    profile = SimpleNamespace(
        full_name="Priya Sharma",
        phone="+919876543210",
        city="Bengaluru",
        state="Karnataka",
    )
    children = _make_at008_children()

    async def fake_load_parent_context(_self, _pid):
        return profile, children

    monkeypatch.setattr(
        chatbot_service.ChatbotService,
        "_load_parent_context",
        fake_load_parent_context,
    )

    queued = iter(respond_results or [])

    async def fake_llm(messages):
        system_msg = messages[0]["content"] if messages else ""
        if "CURRENT TOPIC: welcome" in system_msg:
            return {
                "message": welcome_message,
                "extracted_fields": {},
                "topic_complete": True,
            }
        return copy.deepcopy(next(queued))

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)

    app = FastAPI()
    app.include_router(chatbot_router.router, prefix="/api/v1")
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)

    async def provide_db():
        return db

    async def provide_parent():
        return {"sub": str(parent_id), "role": "parent"}

    app.dependency_overrides[get_db] = provide_db
    app.dependency_overrides[get_current_parent] = provide_parent
    return APIClient(app), db, children


@pytest.mark.parametrize("welcome_wording", WELCOME_WORDINGS_NO_NAME)
def test_at008_bare_new_name_ramesh_accepted_regardless_of_welcome_wording(
    monkeypatch, welcome_wording
):
    assert "name" not in welcome_wording.lower()
    client, db, _children = _build_at008_api(
        monkeypatch,
        welcome_wording,
        respond_results=[
            {
                "message": "Thanks! When was Ramesh born?",
                "extracted_fields": {"student_full_name": "Ramesh"},
                "topic_complete": False,
            }
        ],
    )

    start_resp = client.post("/api/v1/chatbot/start")
    assert start_resp.status_code == 200, start_resp.text
    start_payload = start_resp.json()
    assert start_payload["message"] == welcome_wording
    assert "_awaiting_field" not in start_payload["application_data"]
    assert db.session.application_data.get("_awaiting_field") == "student_full_name"

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": start_payload["session_id"], "message": "Ramesh"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["application_data"]["student_full_name"] == "Ramesh"
    assert "_awaiting_field" not in payload["application_data"]
    assert "not sure which child or name" not in payload["message"].lower()
    assert db.session.application_data.get("_awaiting_field") == "date_of_birth"

    summary_resp = client.get(
        "/api/v1/chatbot/summary",
        params={"session_id": start_payload["session_id"]},
    )
    assert summary_resp.status_code == 200, summary_resp.text
    assert "_awaiting_field" not in summary_resp.json()["application_data"]


def test_at008_rule_based_fallback_accepts_bare_ramesh_without_name_in_welcome(monkeypatch):
    welcome_wording = WELCOME_WORDINGS_NO_NAME[0]
    client, db, _children = _build_at008_api(monkeypatch, welcome_wording)

    start_resp = client.post("/api/v1/chatbot/start")
    assert start_resp.status_code == 200, start_resp.text
    session_id = start_resp.json()["session_id"]

    # Switch to real rule-based fallback for the user turn.
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(chatbot_service, "_call_llm", chatbot_service._call_llm)

    async def fallback_only_llm(messages, **_kwargs):
        return chatbot_service._fallback_response(messages)

    monkeypatch.setattr(chatbot_service, "_call_llm", fallback_only_llm)

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": session_id, "message": "Ramesh"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["application_data"]["student_full_name"] == "Ramesh"
    assert db.session.application_data.get("_awaiting_field") == "date_of_birth"


@pytest.mark.parametrize(
    ("welcome_wording", "saved_first_name", "expected_full_name"),
    [
        (WELCOME_WORDINGS_NO_NAME[0], "Aarav", "Aarav Sharma"),
        (WELCOME_WORDINGS_NO_NAME[1], "Hema", "Hema Sharma"),
        (WELCOME_WORDINGS_NO_NAME[2], "Arjun", "Arjun Sharma"),
    ],
)
def test_at008_saved_child_name_selects_child(
    monkeypatch, welcome_wording, saved_first_name, expected_full_name
):
    client, db, _children = _build_at008_api(monkeypatch, welcome_wording)

    start_resp = client.post("/api/v1/chatbot/start")
    assert start_resp.status_code == 200, start_resp.text
    session_id = start_resp.json()["session_id"]

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": session_id, "message": saved_first_name},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["application_data"]["student_full_name"] == expected_full_name
    assert "_awaiting_field" not in payload["application_data"]
    assert db.session.application_data.get("_awaiting_field") != "student_full_name"


def test_wording_invariance_across_welcome_and_question_wordings(monkeypatch):
    wordings = [
        *WELCOME_WORDINGS_NO_NAME,
        "Welcome to VedaAcademy! What is your child's full name?",
    ]
    outcomes = []
    for wording in wordings:
        client, db, _children = _build_at008_api(
            monkeypatch,
            wording,
            respond_results=[
                {
                    "message": "Thanks!",
                    "extracted_fields": {"student_full_name": "Ramesh"},
                    "topic_complete": False,
                }
            ],
        )
        start_payload = client.post("/api/v1/chatbot/start").json()
        respond_payload = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": start_payload["session_id"], "message": "Ramesh"},
        ).json()
        outcomes.append((
            respond_payload["application_data"],
            respond_payload["current_topic"],
            db.session.application_data.get("_awaiting_field"),
        ))

    assert all(outcome == outcomes[0] for outcome in outcomes)
    assert outcomes[0] == ({"student_full_name": "Ramesh"}, "student_details", "date_of_birth")


def test_bare_name_rejected_when_awaiting_field_not_student_name_even_if_question_mentions_name(
    monkeypatch,
):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {"_awaiting_field": "date_of_birth"},
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's full name?"}
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(db, monkeypatch, extracted_fields={"student_full_name": "Ramesh"})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Ramesh"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert "student_full_name" not in payload["application_data"]
    assert "confirm the student" in payload["message"].lower()


def test_optional_skip_uses_awaiting_field_regardless_of_question_wording(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "additional_info",
            "application_data": {
                "student_full_name": "Ramesh",
                "date_of_birth": "2016-05-10",
                "gender": "Male",
                "nationality": "Indian",
                "grade_applying_for": "Grade 5",
                "previous_school_name": "Lotus School",
                "previous_board": "CBSE",
                "previous_marks": "85%",
                "emergency_contact_name": "Priya",
                "emergency_contact_phone": "+919876543210",
                "_awaiting_field": "medical_conditions",
            },
            "conversation_history": [
                {"role": "assistant", "content": "Anything else health-related to share?"},
            ],
        }
    })
    db = ChatDB(session)
    client, llm_calls = make_api(db, monkeypatch, extracted_fields={})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "no"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert llm_calls == []
    assert payload["application_data"]["medical_conditions"] == "None"
    assert "special_needs" not in payload["application_data"]
    assert session.application_data.get("_awaiting_field") == "special_needs"


@pytest.mark.parametrize("nationality_value", ["Indian", "Nepali"])
def test_topic_completing_nationality_turn_acknowledges_before_transition(
    monkeypatch, nationality_value
):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {
                "student_full_name": "Ramesh",
                "date_of_birth": "2015-03-15",
                "gender": "Male",
                "_awaiting_field": "nationality",
            },
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS["nationality"]},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(
        db,
        monkeypatch,
        extracted_fields={"nationality": nationality_value},
        topic_complete=True,
    )

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": nationality_value},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["application_data"]["nationality"] == nationality_value
    assert payload["current_topic"] == "academic_history"
    assert session.application_data.get("_awaiting_field") == "grade_applying_for"

    reply = payload["message"]
    ack = f"Thanks, I've noted Nationality: {nationality_value}."
    transition_preface = chatbot_service._TOPIC_PREFACES["academic_history"]
    assert reply.startswith(ack)
    assert transition_preface in reply
    assert reply.index(ack) < reply.index(transition_preface)


def test_topic_completing_academic_and_additional_turns_acknowledge_before_transition(monkeypatch):
    # Academic history completion (previous_marks -> additional_info)
    academic_session = ChatSession({
        "input": {
            "current_topic": "academic_history",
            "application_data": {
                "student_full_name": "Ramesh",
                "date_of_birth": "2015-03-15",
                "gender": "Male",
                "nationality": "Indian",
                "grade_applying_for": "Grade 5",
                "previous_school_name": "Lotus School",
                "previous_board": "CBSE",
                "_awaiting_field": "previous_marks",
            },
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS["previous_marks"]},
            ],
        }
    })
    academic_client, _ = make_api(
        ChatDB(academic_session),
        monkeypatch,
        extracted_fields={"previous_marks": "88%"},
        topic_complete=True,
    )
    acad_resp = academic_client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(academic_session.id), "message": "88%"},
    )
    assert acad_resp.status_code == 200, acad_resp.text
    acad_payload = acad_resp.json()
    assert acad_payload["current_topic"] == "additional_info"
    assert academic_session.application_data.get("_awaiting_field") == "emergency_contact_name"
    acad_ack = "Thanks, I've noted Previous Marks: 88%."
    assert acad_payload["message"].startswith(acad_ack)
    assert chatbot_service._TOPIC_PREFACES["additional_info"] in acad_payload["message"]

    # Additional info completion via LLM (special_needs -> review)
    additional_session = ChatSession({
        "input": {
            "current_topic": "additional_info",
            "application_data": {
                **acad_payload["application_data"],
                "emergency_contact_name": "Priya",
                "emergency_contact_phone": "+919876543210",
                "medical_conditions": "None",
                "_awaiting_field": "special_needs",
            },
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS["special_needs"]},
            ],
        }
    })
    add_client, _ = make_api(
        ChatDB(additional_session),
        monkeypatch,
        extracted_fields={"special_needs": "Wheelchair access"},
        topic_complete=True,
    )
    add_resp = add_client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(additional_session.id), "message": "Wheelchair access"},
    )
    assert add_resp.status_code == 200, add_resp.text
    add_payload = add_resp.json()
    assert add_payload["current_topic"] == "review"
    assert "_awaiting_field" not in additional_session.application_data
    add_ack = "Thanks, I've noted Special Needs: Wheelchair access."
    assert add_payload["message"].startswith(add_ack)
    assert chatbot_service.TOPIC_TRANSITIONS["review"] in add_payload["message"]

    # Additional info completion via skip ("no" -> "None" -> review)
    skip_session = ChatSession({
        "input": {
            "current_topic": "additional_info",
            "application_data": {
                **acad_payload["application_data"],
                "emergency_contact_name": "Priya",
                "emergency_contact_phone": "+919876543210",
                "medical_conditions": "None",
                "_awaiting_field": "special_needs",
            },
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS["special_needs"]},
            ],
        }
    })
    skip_client, _ = make_api(ChatDB(skip_session), monkeypatch, extracted_fields={})
    skip_resp = skip_client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(skip_session.id), "message": "no"},
    )
    assert skip_resp.status_code == 200, skip_resp.text
    skip_payload = skip_resp.json()
    assert skip_payload["current_topic"] == "review"
    assert skip_payload["application_data"]["special_needs"] == "None"
    assert "_awaiting_field" not in skip_session.application_data
    assert skip_payload["message"].startswith("Thanks, I've noted Special Needs: None.")
    assert "All details collected!" in skip_payload["message"]


def test_legacy_session_without_awaiting_field_derives_from_state_not_question_text(monkeypatch):
    # Legacy student_details session with no _awaiting_field and no "name" in prior question text
    legacy_student = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {},
            "conversation_history": [{"role": "assistant", "content": "Who are we enrolling today?"}],
        }
    })
    db_student = ChatDB(legacy_student)
    client_student, _ = make_api(
        db_student,
        monkeypatch,
        extracted_fields={"student_full_name": "Ramesh"},
        topic_complete=False,
    )
    resp_student = client_student.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(legacy_student.id), "message": "Ramesh"},
    )
    assert resp_student.status_code == 200, resp_student.text
    assert resp_student.json()["application_data"]["student_full_name"] == "Ramesh"
    assert legacy_student.application_data.get("_awaiting_field") == "date_of_birth"

    # Legacy student_details session via rule-based fallback with no _awaiting_field
    legacy_fb = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {},
            "conversation_history": [{"role": "assistant", "content": "Tell me about your kid."}],
        }
    })
    db_fb = ChatDB(legacy_fb)
    client_fb, _ = make_api(db_fb, monkeypatch)

    async def fallback_only(messages, **_kwargs):
        return chatbot_service._fallback_response(messages)

    monkeypatch.setattr(chatbot_service, "_call_llm", fallback_only)
    resp_fb = client_fb.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(legacy_fb.id), "message": "Ramesh"},
    )
    assert resp_fb.status_code == 200, resp_fb.text
    assert resp_fb.json()["application_data"]["student_full_name"] == "Ramesh"
    assert legacy_fb.application_data.get("_awaiting_field") == "date_of_birth"

    # Legacy additional_info session with no _awaiting_field and non-matching question text
    legacy_opt = ChatSession({
        "input": {
            "current_topic": "additional_info",
            "application_data": {
                "student_full_name": "Ramesh",
                "date_of_birth": "2016-05-10",
                "gender": "Male",
                "nationality": "Indian",
                "grade_applying_for": "Grade 5",
                "previous_school_name": "Lotus School",
                "previous_board": "CBSE",
                "previous_marks": "85%",
                "emergency_contact_name": "Priya",
                "emergency_contact_phone": "+919876543210",
            },
            "conversation_history": [{"role": "assistant", "content": "Anything else to add?"}],
        }
    })
    db_opt = ChatDB(legacy_opt)
    client_opt, llm_calls = make_api(db_opt, monkeypatch, extracted_fields={})
    resp_opt = client_opt.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(legacy_opt.id), "message": "no"},
    )
    assert resp_opt.status_code == 200, resp_opt.text
    assert llm_calls == []
    assert resp_opt.json()["application_data"]["medical_conditions"] == "None"
    assert legacy_opt.application_data.get("_awaiting_field") == "special_needs"

    # Resume backfills _awaiting_field for a legacy session without the key
    resume_client, db_resume, _children = _build_at008_api(monkeypatch, WELCOME_WORDINGS_NO_NAME[0])
    legacy_resumed = ChatbotSession(
        id=uuid4(),
        parent_id=db_resume.parent_id,
        current_topic="student_details",
        status="active",
        conversation_history=[{"role": "assistant", "content": "Who is this application for?"}],
        application_data={"_parent_context": {}, "_children": []},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db_resume.session = legacy_resumed
    resumed = resume_client.get(f"/api/v1/chatbot/resume/{legacy_resumed.id}")
    assert resumed.status_code == 200, resumed.text
    assert legacy_resumed.application_data.get("_awaiting_field") == "student_full_name"


def test_agent_mode_on_at008_bare_name_and_state_gating(monkeypatch):
    memory.reset_checkpointer()
    try:
        # Positive AT008 sequence: /start (welcome without "name") -> bare "Ramesh" via propose_fields
        client, db, _children = _build_at008_api(monkeypatch, WELCOME_WORDINGS_NO_NAME[0])
        start_resp = client.post("/api/v1/chatbot/start")
        assert start_resp.status_code == 200, start_resp.text
        session_id = start_resp.json()["session_id"]

        fake_on = FakeToolModel(script=[
            call("propose_fields", {"fields": {"student_full_name": "Ramesh"}, "evidence": "Ramesh"}),
            say("Thanks! What is Ramesh's date of birth?"),
        ])
        monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
        monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake_on)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

        async def fail_legacy(_messages):
            raise AssertionError("legacy _call_llm must not run in AGENT_MODE=on")

        monkeypatch.setattr(chatbot_service, "_call_llm", fail_legacy)

        resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "Ramesh"},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["application_data"]["student_full_name"] == "Ramesh"
        assert db.session.application_data.get("_awaiting_field") == "date_of_birth"

        # Negative case: _awaiting_field is date_of_birth even when question text asks for child's name
        memory.reset_checkpointer()
        session_wrong_q = ChatSession({
            "input": {
                "current_topic": "student_details",
                "application_data": {"_awaiting_field": "date_of_birth"},
                "conversation_history": [
                    {"role": "assistant", "content": "What is your child's full name?"}
                ],
            }
        })
        db_wrong_q = ChatDB(session_wrong_q)
        client_wrong_q, _ = make_api(db_wrong_q, monkeypatch)
        fake_wrong_q = FakeToolModel(script=[
            call("propose_fields", {"fields": {"student_full_name": "Ramesh"}, "evidence": "Ramesh"}),
            say("Please confirm the student's full name."),
        ])
        monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
        monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake_wrong_q)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])
        monkeypatch.setattr(chatbot_service, "_call_llm", fail_legacy)

        resp_wrong_q = client_wrong_q.post(
            "/api/v1/chatbot/respond",
            json={"session_id": str(session_wrong_q.id), "message": "Ramesh"},
        )
        assert resp_wrong_q.status_code == 200, resp_wrong_q.text
        assert "student_full_name" not in resp_wrong_q.json()["application_data"]
        assert "confirm the student" in resp_wrong_q.json()["message"].lower()

        # Legacy session without _awaiting_field in AGENT_MODE=on derives student_full_name
        memory.reset_checkpointer()
        session_legacy = ChatSession({
            "input": {
                "current_topic": "student_details",
                "application_data": {},
                "conversation_history": [{"role": "assistant", "content": "Who is applying?"}],
            }
        })
        db_legacy = ChatDB(session_legacy)
        client_legacy, _ = make_api(db_legacy, monkeypatch)
        fake_legacy = FakeToolModel(script=[
            call("propose_fields", {"fields": {"student_full_name": "Ramesh"}, "evidence": "Ramesh"}),
            say("Thanks! When was Ramesh born?"),
        ])
        monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
        monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake_legacy)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])
        monkeypatch.setattr(chatbot_service, "_call_llm", fail_legacy)

        resp_legacy = client_legacy.post(
            "/api/v1/chatbot/respond",
            json={"session_id": str(session_legacy.id), "message": "Ramesh"},
        )
        assert resp_legacy.status_code == 200, resp_legacy.text
        assert resp_legacy.json()["application_data"]["student_full_name"] == "Ramesh"
        assert session_legacy.application_data.get("_awaiting_field") == "date_of_birth"
    finally:
        memory.reset_checkpointer()


def test_agent_mode_shadow_at008_bare_name_accepted_in_propose_fields(monkeypatch):
    memory.reset_checkpointer()
    try:
        client, db, _children = _build_at008_api(
            monkeypatch,
            WELCOME_WORDINGS_NO_NAME[0],
            respond_results=[
                {
                    "message": "Thanks! What is Ramesh's date of birth?",
                    "extracted_fields": {"student_full_name": "Ramesh"},
                    "topic_complete": False,
                }
            ],
        )
        start_resp = client.post("/api/v1/chatbot/start")
        assert start_resp.status_code == 200, start_resp.text
        session_id = start_resp.json()["session_id"]

        fake_shadow = FakeToolModel(script=[
            call("propose_fields", {"fields": {"student_full_name": "Ramesh"}, "evidence": "Ramesh"}),
            say("Agent shadow reply"),
        ])
        shadow_summaries: list[dict] = []
        orig_record_shadow = chatbot_service.record_agent_shadow_summary

        def capture_shadow(**kwargs):
            shadow_summaries.append(dict(kwargs))
            return orig_record_shadow(**kwargs)

        monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "shadow")
        monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake_shadow)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])
        monkeypatch.setattr(chatbot_service, "record_agent_shadow_summary", capture_shadow)

        resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "Ramesh"},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert "Agent shadow reply" not in payload["message"]
        assert payload["application_data"]["student_full_name"] == "Ramesh"
        assert db.session.application_data.get("_awaiting_field") == "date_of_birth"
        assert len(shadow_summaries) == 1
        assert shadow_summaries[0]["changed_fields"] == ["student_full_name"]
        assert shadow_summaries[0]["tool_names"] == ["propose_fields"]
    finally:
        memory.reset_checkpointer()


def test_every_bot_question_path_sets_or_derives_awaiting_field(monkeypatch):
    memory.reset_checkpointer()
    try:
        # 1) /start -> student_full_name
        client, db, children = _build_at008_api(monkeypatch, WELCOME_WORDINGS_NO_NAME[0])
        start_resp = client.post("/api/v1/chatbot/start")
        assert start_resp.status_code == 200
        assert db.session.application_data.get("_awaiting_field") == "student_full_name"
        session_id = start_resp.json()["session_id"]

        # 2) /select-child (Hema has dob/gender/nationality; missing grade_applying_for)
        sel_resp = client.post(
            "/api/v1/chatbot/select-child",
            json={"session_id": session_id, "child_id": str(children[1].id)},
        )
        assert sel_resp.status_code == 200
        assert db.session.application_data.get("_awaiting_field") == "grade_applying_for"

        # 3) __new_child__ -> student_full_name
        new_resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "__new_child__"},
        )
        assert new_resp.status_code == 200
        assert db.session.application_data.get("_awaiting_field") == "student_full_name"

        # 4) "same as before" -> explicit None
        same_resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "same as before"},
        )
        assert same_resp.status_code == 200
        assert "_awaiting_field" in db.session.application_data
        assert db.session.application_data["_awaiting_field"] is None

        # 5) __continue_to_schools__ when required fields missing -> first missing required (grade_applying_for)
        cont_resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "__continue_to_schools__"},
        )
        assert cont_resp.status_code == 200
        assert db.session.application_data.get("_awaiting_field") == "grade_applying_for"

        # 6) __edit_details__ -> cleared in review (resolve -> None)
        edit_resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "__edit_details__"},
        )
        assert edit_resp.status_code == 200
        assert "_awaiting_field" not in db.session.application_data
        assert chatbot_service._resolve_awaiting_field(db.session.current_topic, db.session.application_data) is None

        # 7) Optional field removal inside TOPIC_FIELDS -> next missing field in topic
        db.session.current_topic = "academic_history"
        db.session.application_data = {
            "student_full_name": "Ramesh",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
            "nationality": "Indian",
            "grade_applying_for": "Grade 5",
            "previous_school_name": "Lotus School",
            "previous_board": "CBSE",
        }
        rem_resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": session_id, "message": "remove previous board"},
        )
        assert rem_resp.status_code == 200
        assert db.session.application_data.get("_awaiting_field") == "previous_board"

        # 8) Rule-based fallback across welcome, student_details, academic_history, additional_info
        async def fallback_only(messages, **_kwargs):
            return chatbot_service._fallback_response(messages)

        monkeypatch.setattr(chatbot_service, "_call_llm", fallback_only)
        for topic, data, user_msg, expected_await in [
            ("welcome", {}, "hello", "student_full_name"),
            ("student_details", {"student_full_name": "Ramesh"}, "hello", "date_of_birth"),
            ("academic_history", {"student_full_name": "Ramesh", "date_of_birth": "2016-05-10", "gender": "Male", "nationality": "Indian"}, "Grade 5", "previous_school_name"),
            ("additional_info", {"student_full_name": "Ramesh", "date_of_birth": "2016-05-10", "gender": "Male", "nationality": "Indian", "grade_applying_for": "Grade 5", "previous_school_name": "Lotus School", "previous_board": "CBSE", "previous_marks": "85%", "emergency_contact_name": "Priya"}, "+919876543210", "medical_conditions"),
        ]:
            s_fb = ChatSession({
                "input": {
                    "current_topic": topic,
                    "application_data": dict(data),
                    "conversation_history": [{"role": "assistant", "content": "Next?"}],
                }
            })
            c_fb, _ = make_api(ChatDB(s_fb), monkeypatch)
            monkeypatch.setattr(chatbot_service, "_call_llm", fallback_only)
            r_fb = c_fb.post("/api/v1/chatbot/respond", json={"session_id": str(s_fb.id), "message": user_msg})
            assert r_fb.status_code == 200
            assert s_fb.application_data.get("_awaiting_field") == expected_await

        # 9) Agent commit & agent limit_hit
        s_agent = ChatSession({
            "input": {
                "current_topic": "student_details",
                "application_data": {},
                "conversation_history": [{"role": "assistant", "content": "Who?"}],
            }
        })
        c_agent, _ = make_api(ChatDB(s_agent), monkeypatch)
        fake_ok = FakeToolModel(script=[
            call("propose_fields", {"fields": {"student_full_name": "Ramesh"}, "evidence": "Ramesh"}),
            say("When was Ramesh born?"),
        ])
        monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
        monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake_ok)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])
        r_agent = c_agent.post("/api/v1/chatbot/respond", json={"session_id": str(s_agent.id), "message": "Ramesh"})
        assert r_agent.status_code == 200
        assert s_agent.application_data.get("_awaiting_field") == "date_of_birth"

        memory.reset_checkpointer()
        s_lim = ChatSession({
            "input": {
                "current_topic": "student_details",
                "application_data": {"student_full_name": "Ramesh"},
                "conversation_history": [{"role": "assistant", "content": "DOB?"}],
            }
        })
        c_lim, _ = make_api(ChatDB(s_lim), monkeypatch)
        fake_loop = FakeToolModel(script=[lambda _i: call("get_application_state")])
        monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
        monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake_loop)
        monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])
        r_lim = c_lim.post("/api/v1/chatbot/respond", json={"session_id": str(s_lim.id), "message": "hello"})
        assert r_lim.status_code == 200
        assert s_lim.application_data.get("_awaiting_field") == "date_of_birth"
    finally:
        memory.reset_checkpointer()


def test_review_summary_order_and_labels_with_controlled_state(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "additional_info",
            "application_data": {
                # Deliberately scrambled dict insertion order
                "previous_board": "None",
                "emergency_contact_phone": "+919876543210",
                "medical_conditions": "None",
                "gender": "Male",
                "nationality": None,
                "grade_applying_for": "Grade 4",
                "student_full_name": "Aarav Sharma",
                "previous_school_name": None,
                "emergency_contact_name": "Priya Sharma",
                "date_of_birth": "2016-05-14",
                "_awaiting_field": "special_needs",
            },
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS["special_needs"]},
            ],
        }
    })
    client, _ = make_api(ChatDB(session), monkeypatch, extracted_fields={})
    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "no"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["current_topic"] == "review"

    msg = payload["message"]
    summary_body = msg.split("All details collected! Here's a summary:\n", 1)[1].split(
        "\n\nPlease review and click 'Select Schools' to continue.", 1
    )[0]
    assert summary_body.splitlines() == [
        "  Full Name: Aarav Sharma",
        "  Date of Birth: 2016-05-14",
        "  Gender: Male",
        "  Grade Applying For: Grade 4",
        "  Emergency Contact: Priya Sharma",
        "  Emergency Phone: +919876543210",
        "  Nationality (Optional): Not provided",
        "  Previous School (Optional): Not provided",
        "  Previous Board (Optional): Not provided",
        "  Previous Marks (Optional): Not provided",
        "  Medical Conditions (Optional): None",
        "  Special Needs (Optional): None",
    ]

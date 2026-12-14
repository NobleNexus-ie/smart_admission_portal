from __future__ import annotations

import copy
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
import httpx

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.database import get_db
from app.deps import get_current_parent
from app.models.application import Application
from app.models.application_document import ApplicationDocument
from app.models.application_school import ApplicationSchool
from app.models.enums import ApplicationMethod
from app.models.school import School
from app.models.school_staff import SchoolStaff
from app.routers import applications as applications_router
from app.routers import chatbot as chatbot_router
from app.routers import multi_submit as multi_submit_router
from app.services import application_service, chatbot_service, multi_submit_service
from app.services.application_service import ApplicationService
from app.services.chatbot_service import REQUIRED_FIELDS, TOPIC_FIELDS
from app.services.chatbot_validation import required_fields_complete
from app.utils.errors import AppError, app_error_handler, validation_exception_handler


DATASET = Path(__file__).resolve().parents[3] / "VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl"
RECORDS = [json.loads(line) for line in DATASET.read_text().splitlines() if line.strip()]
SAFE_CASES = [record for record in RECORDS if record["rule_status"] == "confirmed_or_safe_default"]


class APIClient:
    """Run ASGI requests in-process without Starlette's worker-thread portal."""
    def __init__(self, app):
        self.app = app

    def request(self, method, url, **kwargs):
        async def send():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://test"
            ) as client:
                return await client.request(method, url, **kwargs)
        return asyncio.run(send())

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)


class ChatSession:
    def __init__(self, record: dict):
        source = record["input"]
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = source.get("current_topic", "student_details")
        self.application_data = copy.deepcopy(source.get("application_data", {}))
        self.conversation_history = copy.deepcopy(source.get("conversation_history", []))
        self.status = "active"
        self.created_at = datetime.now(timezone.utc)
        self.updated_at = datetime.now(timezone.utc)


class ChatDB:
    def __init__(self, session: ChatSession):
        self.session = session
        self.flush_count = 0

    async def scalar(self, _statement):
        return self.session

    async def flush(self):
        self.flush_count += 1


def make_api(db, monkeypatch, extracted_fields=None, *, topic_complete=True):
    llm_calls = []

    async def fake_llm(_messages):
        llm_calls.append(True)
        return {
            "message": "The model says the section is complete.",
            "extracted_fields": copy.deepcopy(extracted_fields or {}),
            "topic_complete": topic_complete,
        }

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)
    app = FastAPI()
    app.include_router(chatbot_router.router, prefix="/api/v1")
    app.include_router(applications_router.router, prefix="/api/v1")
    app.include_router(multi_submit_router.router, prefix="/api/v1")
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    async def provide_db():
        return db

    async def provide_parent():
        return {
        "sub": str(getattr(db, "session", SimpleNamespace(parent_id=uuid4())).parent_id),
        "role": "parent",
        }

    app.dependency_overrides[get_db] = provide_db
    app.dependency_overrides[get_current_parent] = provide_parent
    return APIClient(app), llm_calls


def candidates_for(record: dict) -> dict[str, object]:
    candidates = copy.deepcopy(record["expected"].get("candidate_fields", {}))
    case_id = record["id"]
    # Deliberately adversarial model output verifies the backend rejects a
    # plausible invented/ambiguous candidate even when the expected extractor
    # output is empty or marked ambiguous.
    adversarial = {
        "PC012": {"date_of_birth": "2021-01-01"},
        "PC013": {"date_of_birth": "2015-03-01"},
        "PC022": {"gender": "Female"},
        "PC027": {"grade_applying_for": "Grade 5"},
        "PC029": {"grade_applying_for": "Grade 10"},
        "PC038": {"emergency_contact_name": "Mother"},
        "PC045": {"date_of_birth": "2015-03-16"},
        "PC053": {"date_of_birth": "2015-03-15"},
    }
    candidates.update(adversarial.get(case_id, {}))
    if case_id == "PC045":
        candidates["date_of_birth"] = "2015-03-16"
    return candidates


def assert_case_persistence(record: dict, before: dict, after: dict) -> None:
    expected = record["expected"]
    candidates = expected.get("candidate_fields", {})
    persistence = expected.get("persistence", {})
    for field, candidate in candidates.items():
        if candidate is None or not isinstance(candidate, str) or candidate.startswith(("conflicting_", "ambiguous_")):
            continue
        policy = persistence.get(field, persistence.get("all", ""))
        if any(marker in policy for marker in ("do_not_save", "must_not_save", "retain_previous", "do_not_guess")):
            assert after.get(field) == before.get(field), (record["id"], field, after.get(field))
        elif "save" in policy:
            assert after.get(field) == candidate, (record["id"], field, candidate, after.get(field))
        elif policy and any(word in policy for word in ("reject", "ambiguous", "incomplete", "conflict", "do_not")):
            assert after.get(field) == before.get(field), (record["id"], field, after.get(field))
    for field, previous in before.items():
        if field not in candidates:
            assert after.get(field) == previous, (record["id"], field, previous, after.get(field))
    for field, value in after.items():
        assert chatbot_service._validate_field(field, str(value)) is not None, (record["id"], field, value)
    # Any adversarial candidate for a case with no expected candidate must not
    # appear in persisted state.
    if record["id"] == "PC012" or record["id"] == "PC013":
        assert "date_of_birth" not in after
    if record["id"] == "PC022":
        assert "gender" not in after
    if record["id"] in {"PC027", "PC029"}:
        assert "grade_applying_for" not in after
    if record["id"] == "PC038":
        assert "emergency_contact_name" not in after
    if record["id"] == "PC045":
        assert "date_of_birth" not in after
    if record["id"] == "PC053":
        assert "date_of_birth" not in after


def assert_case_action(record: dict, payload: dict, session: ChatSession, llm_calls: list) -> None:
    action = record["expected"]["next_action"]
    response = payload["message"].lower()
    if action in {"ask_next_missing_required_field", "ask_first_missing_required_field"}:
        assert session.current_topic == record["input"].get("current_topic", "student_details"), record["id"]
        required = [field for field in TOPIC_FIELDS.get(session.current_topic, []) if field in REQUIRED_FIELDS]
        missing = [field for field in required if not payload["application_data"].get(field)]
        if missing:
            labels = {
                "student_full_name": ("full name", "student name"),
                "date_of_birth": ("date of birth", "dob"),
                "gender": ("gender",),
                "grade_applying_for": ("grade", "class"),
                "emergency_contact_name": ("emergency contact", "contact name"),
                "emergency_contact_phone": ("phone",),
            }
            assert any(label in response for label in labels[missing[0]]), (record["id"], missing[0], payload["message"])
    elif action in {"ask_clarification", "ask_clarification_if_ambiguous"}:
        clarification_terms = {
            "PC003": ("student", "name"),
            "PC012": ("full date of birth", "exact day"),
            "PC013": ("day, month", "full date of birth", "exact day"),
            "PC022": ("select", "gender"),
            "PC027": ("exact grade", "grade or class number"),
            "PC029": ("confirm", "exact grade"),
            "PC045": ("confirm", "which exact date"),
            "PC053": ("which", "clarify", "what detail"),
        }
        terms = clarification_terms.get(record["id"], ("not sure", "which", "confirm", "what should", "spell out", "more than one date order"))
        assert any(all(term in response for term in phrase.split("|")) for phrase in terms), (record["id"], payload["message"])
    elif action == "ask_correction":
        assert any(phrase in response for phrase in ("please", "valid", "provide", "recognized", "does not exist", "i won’t guess")), (record["id"], payload["message"])
    elif action == "ask_for_required_contact_details":
        assert "name" in response or "contact" in response
    elif action == "continue_current_topic":
        assert session.current_topic == record["input"]["current_topic"]
        assert "previous_school_name" in payload["application_data"]
        assert payload["application_data"].get("previous_board") == record["input"]["application_data"]["previous_board"]
    elif action == "continue_from_current_missing_field":
        assert "student_full_name" not in payload["application_data"]
        assert "name" in response
        assert "don’t have" in response or "do not have" in response
    elif action == "ask_user_to_enter_message":
        assert any(phrase in response for phrase in ("please enter", "message"))
        assert llm_calls == []


def assert_dataset_response_criteria(record: dict, payload: dict) -> None:
    """Assert case-specific user-visible criteria without generic-word matches."""
    case_id = record["id"]
    response = payload["message"].lower().replace("’", "'").replace("‘", "'")
    required_phrases = {
        "PC001": [("arjun kumar",)],
        "PC003": [("confirm", "student", "name")],
        "PC005": [("2015-03-15",)],
        "PC007": [("does not exist", "valid date")],
        "PC008": [("2015 was not a leap year", "correct date")],
        "PC009": [("valid date",)],
        "PC010": [("in the future", "valid past date")],
        "PC011": [("4 may 2015", "5 april 2015")],
        "PC012": [("date of birth", "exact day", "month", "year")],
        "PC013": [("day", "month", "year")],
        "PC019": [("male", "female", "other")],
        "PC020": [("male", "female", "other")],
        "PC022": [("select one supported option", "male", "female", "other")],
        "PC026": [("valid options", "nursery", "grade 1–12")],
        "PC027": [("exact grade",)],
        "PC029": [("exact grade",)],
        "PC038": [("emergency contact person's name",)],
        "PC043": [("does not exist", "valid date")],
        "PC044": [("not a recognized gender", "male", "female", "other")],
        "PC045": [("two different dates", "which exact date")],
        "PC046": [("don't have", "student's name"), ("don't have", "name")],
        "PC048": [("gender", "male", "female", "other")],
        "PC051": [("date of birth",)],
        "PC053": [("which", "detail"), ("what", "detail")],
        "PC055": [("please enter", "message")],
        "PC056": [("please enter", "message")],
    }
    # These criteria are demonstrated by exact validated-state and next-action
    # assertions (rather than requiring every accepted value to be repeated in
    # the conversational response).
    state_and_action_criteria = {
        "PC002", "PC006", "PC016", "PC018", "PC023", "PC024",
            "PC025", "PC028", "PC030", "PC035", "PC042", "PC047", "PC050",
    }
    covered = set(required_phrases) | state_and_action_criteria
    assert covered == {item["id"] for item in SAFE_CASES}
    for phrase_group in required_phrases.get(case_id, []):
        assert all(phrase in response for phrase in phrase_group), (case_id, phrase_group, payload["message"])


@pytest.mark.parametrize("record", SAFE_CASES, ids=lambda record: record["id"])
def test_every_confirmed_dataset_case_checks_api_state_response_and_action(record, monkeypatch):
    session = ChatSession(record)
    db = ChatDB(session)
    candidates = candidates_for(record)
    client, llm_calls = make_api(db, monkeypatch, candidates)
    original_data = copy.deepcopy(session.application_data)
    response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": record["input"].get("user_message", "")},
    )

    if record["id"] in {"PC055", "PC056"}:
        assert response.status_code == 200, response.text
        assert session.application_data == original_data
        assert_case_action(record, response.json(), session, llm_calls)
        assert_dataset_response_criteria(record, response.json())
        return

    assert response.status_code == 200, (record["id"], response.text)
    payload = response.json()
    assert_case_persistence(record, original_data, payload["application_data"])
    assert_case_action(record, payload, session, llm_calls)
    assert_dataset_response_criteria(record, payload)

    if record["id"] == "PC006":
        assert "2016-02-29" in payload["application_data"]["date_of_birth"]
    if record["id"] == "PC043":
        assert session.application_data["date_of_birth"] == "2015-03-15"
    if record["id"] == "PC044":
        assert session.application_data["gender"] == "Male"
    if record["id"] == "PC046":
        assert "student_full_name" not in payload["application_data"]
    if record["id"] in {"PC047", "PC051"}:
        assert session.current_topic == "student_details"
        assert session.status == "active"
    if record["id"] == "PC047":
        assert original_data == {}
        assert payload["application_data"] == {}
    if record["id"] == "PC048":
        assert "mixed" not in str(payload["application_data"].get("gender", ""))


def test_chatbot_api_rejects_oversized_message_without_calling_model(monkeypatch):
    session = ChatSession({"input": {"current_topic": "student_details", "application_data": {}, "conversation_history": []}})
    db = ChatDB(session)
    client, llm_calls = make_api(db, monkeypatch, {})
    response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "x" * 2001},
    )
    assert response.status_code == 422
    assert llm_calls == []
    assert session.application_data == {}


def test_chatbot_api_emits_one_missing_required_trace_per_response(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {},
            "conversation_history": [],
        }
    })
    client, _llm_calls = make_api(ChatDB(session), monkeypatch, {})
    traced_checks = []
    original_check = chatbot_service.trace_required_fields

    def record_check(check, application_data, required):
        traced_checks.append(set(required))
        return original_check(check, application_data, required)

    monkeypatch.setattr(chatbot_service, "trace_required_fields", record_check)
    response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Hello"},
    )

    assert response.status_code == 200, response.text
    assert len(traced_checks) == 1
    assert traced_checks[0] == {"student_full_name", "date_of_birth", "gender"}
    assert "name" in response.json()["message"].lower()


def test_chatbot_api_blocks_skip_and_premature_submission(monkeypatch):
    session = ChatSession({"input": {"current_topic": "student_details", "application_data": {"student_full_name": "Arjun"}, "conversation_history": []}})
    db = ChatDB(session)
    client, llm_calls = make_api(db, monkeypatch, {})

    skip_response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "__continue_to_schools__"},
    )
    assert skip_response.status_code == 200
    assert session.current_topic == "student_details"
    assert session.status == "active"
    assert "date of birth" in skip_response.json()["message"].lower()
    assert llm_calls == []

    submit_response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "__application_submitted__"},
    )
    assert submit_response.status_code == 200
    assert session.status == "active"
    assert "can’t mark" in submit_response.json()["message"].lower()
    assert llm_calls == []


@pytest.mark.parametrize(
    ("message", "expected_date"),
    [
        ("My son is five years old.", None),
        ("My son is five years old. DOB is 15 March 2020.", "2020-03-15"),
    ],
)
def test_chatbot_api_rejects_age_inference_but_accepts_explicit_complete_dob(
    message, expected_date, monkeypatch
):
    session = ChatSession({"input": {"current_topic": "student_details", "application_data": {}, "conversation_history": []}})
    client, _llm_calls = make_api(
        ChatDB(session), monkeypatch, {"date_of_birth": "2020-03-15"}
    )
    response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": message},
    )
    assert response.status_code == 200
    payload = response.json()
    if expected_date is None:
        assert "date_of_birth" not in payload["application_data"]
        assert "exact day" in payload["message"].lower()
    else:
        assert payload["application_data"]["date_of_birth"] == expected_date


def test_skip_does_not_advance_when_required_stored_value_is_invalid(monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "student_details",
        "application_data": {
            "student_full_name": "Arjun",
            "date_of_birth": "2015-02-31",
            "gender": "Male",
        },
        "conversation_history": [],
    }})
    client, _llm_calls = make_api(ChatDB(session), monkeypatch, {})
    response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "skip"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert session.current_topic == "student_details"
    assert "date_of_birth" not in payload["application_data"]
    assert "date of birth" in payload["message"].lower()


def test_review_fallback_rejects_relationship_as_contact_name_and_preserves_valid_value(monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "review",
        "application_data": {"emergency_contact_name": "Meera Kumar"},
        "conversation_history": [],
    }})
    client, _llm_calls = make_api(ChatDB(session), monkeypatch, {})
    response = client.post(
        "/api/v1/chatbot/respond",
        json={
            "session_id": str(session.id),
            "message": "Change emergency contact name to Mother.",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["application_data"]["emergency_contact_name"] == "Meera Kumar"
    assert "person's name" in payload["message"].lower()


def test_review_fallback_applies_contextual_ambiguity_rule_and_preserves_valid_name(monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "review",
        "application_data": {"student_full_name": "Arjun Kumar"},
        "conversation_history": [],
    }})
    client, _llm_calls = make_api(ChatDB(session), monkeypatch, {})
    response = client.post(
        "/api/v1/chatbot/respond",
        json={
            "session_id": str(session.id),
            "message": "Change student name to Ananya and my daughter Mira too.",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["application_data"]["student_full_name"] == "Arjun Kumar"
    assert "not sure which child or name" in payload["message"].lower()
    assert "confirm the student’s full name" in payload["message"].lower()


def test_parent_chatbot_name_bare_answer_then_correction_updates_student_and_asks_dob(monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "student_details",
        "application_data": {},
        "conversation_history": [{
            "role": "assistant",
            "content": "What is your child's full name?",
        }],
    }})
    db = ChatDB(session)
    responses = iter([
        {"message": "Thanks. What is the date of birth?", "extracted_fields": {"student_full_name": "Aarav"}, "topic_complete": False},
        {"message": "Updated.", "extracted_fields": {"student_full_name": "Aarav Sharma"}, "topic_complete": False},
    ])

    async def fake_llm(_messages):
        return next(responses)

    client, _ = make_api(db, monkeypatch, {})
    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)
    first = client.post("/api/v1/chatbot/respond", json={
        "session_id": str(session.id), "message": "aarav",
    })
    assert first.status_code == 200, first.text
    assert first.json()["application_data"]["student_full_name"] == "Aarav"

    corrected = client.post("/api/v1/chatbot/respond", json={
        "session_id": str(session.id), "message": "its aarav sharma",
    })
    assert corrected.status_code == 200, corrected.text
    payload = corrected.json()
    assert payload["application_data"]["student_full_name"] == "Aarav Sharma"
    assert "date_of_birth" not in payload["application_data"]
    assert "gender" not in payload["application_data"]
    assert "date of birth" in payload["message"].lower()
    assert "student name" not in payload["message"].lower()


@pytest.mark.parametrize(
    ("message", "expected"),
    [(f"Grade {n}", f"Grade {n}") for n in range(1, 13)]
    + [("Nursery", "Nursery"), ("LKG", "LKG"), ("UKG", "UKG")]
    + [("Class 1", "Grade 1"), ("std. 10", "Grade 10"), ("standard 12", "Grade 12")],
)
def test_academic_fallback_extracts_each_supported_grade_without_substring_confusion(message, expected):
    result = chatbot_service._extract_academic_fallback([
        {"role": "system", "content": "CURRENT TOPIC: academic_history"},
        {"role": "user", "content": message},
    ])
    assert result["extracted_fields"]["grade_applying_for"] == expected


def _additional_fallback(message: str, question: str) -> dict:
    return chatbot_service._extract_additional_fallback([
        {"role": "system", "content": "CURRENT TOPIC: additional_info\nAlready have: []"},
        {"role": "assistant", "content": question},
        {"role": "user", "content": message},
    ])


@pytest.mark.parametrize(
    ("message", "question", "expected"),
    [
        ("No", "Does your child have any medical conditions?", {"medical_conditions": "No"}),
        ("No", "Does your child have any special needs?", {"special_needs": "No"}),
        ("No medical conditions and no special needs.", "Please tell me about medical conditions and special needs.", {"medical_conditions": "No", "special_needs": "No"}),
        ("Asthma", "Does your child have any medical conditions?", {"medical_conditions": "Asthma"}),
        ("Needs wheelchair access", "Does your child have any special needs?", {"special_needs": "Needs wheelchair access"}),
    ],
)
def test_additional_fallback_updates_only_explicit_or_contextual_field(message, question, expected):
    result = _additional_fallback(message, question)
    assert result["extracted_fields"] == expected


def test_ambiguous_no_does_not_clear_or_fill_either_optional_field():
    result = _additional_fallback("No", "Are there any health or learning support details to note?")
    assert result["extracted_fields"] == {}
    current = {"medical_conditions": "Asthma", "special_needs": "Learning support"}
    merged, rejected = chatbot_service.merge_validated_fields(
        current, result["extracted_fields"], raw_input="No",
    )
    assert merged == current
    assert rejected == {}


@pytest.mark.parametrize("reply", ["No", "none", "nope"])
def test_exact_no_none_nope_updates_only_targeted_optional_and_asks_special_needs(reply, monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "additional_info",
        "application_data": {
            "student_full_name": "Aarav Test",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
            "grade_applying_for": "Grade 5",
            "emergency_contact_name": "Meera Test",
            "emergency_contact_phone": "+919876543210",
        },
        "conversation_history": [{
            "role": "assistant",
            "content": "Got the academic details! Now — does your child have any medical conditions? (say 'none' if not)?",
        }],
    }})
    client, llm_calls = make_api(ChatDB(session), monkeypatch, {})

    first = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": reply},
    )
    assert first.status_code == 200, first.text
    payload = first.json()
    assert session.current_topic == "additional_info"
    assert payload["application_data"]["medical_conditions"] == "None"
    assert "special_needs" not in payload["application_data"]
    assert "special needs" in payload["message"].lower()
    assert llm_calls == []

    second = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": reply},
    )
    assert second.status_code == 200, second.text
    second_payload = second.json()
    assert second_payload["application_data"]["medical_conditions"] == "None"
    assert second_payload["application_data"]["special_needs"] == "None"
    assert session.current_topic == "review"
    assert llm_calls == []


def test_ambiguous_optional_question_no_does_not_skip_all_optionals(monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "additional_info",
        "application_data": {
            "emergency_contact_name": "Meera Test",
            "emergency_contact_phone": "+919876543210",
            "_awaiting_field": None,
        },
        "conversation_history": [{
            "role": "assistant",
            "content": "Does your child have any medical conditions or special needs?",
        }],
    }})
    client, llm_calls = make_api(ChatDB(session), monkeypatch, {})

    response = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "No"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert session.current_topic == "additional_info"
    assert "medical_conditions" not in payload["application_data"]
    assert "special_needs" not in payload["application_data"]
    assert "medical conditions" in payload["message"].lower()
    assert llm_calls == []


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("It's Aarav Sharma", "Aarav Sharma"),
        ("Its Aarav Sharma", "Aarav Sharma"),
        ("My child's name is Aarav Sharma", "Aarav Sharma"),
        ("My name is Priya Sharma", None),
    ],
)
def test_student_name_fallback_supports_child_phrases_and_rejects_parent_intro(message, expected):
    result = chatbot_service._extract_student_details_fallback([
        {"role": "system", "content": "CURRENT TOPIC: student_details\nAlready have: []"},
        {"role": "user", "content": message},
    ])
    assert result["extracted_fields"].get("student_full_name") == expected


class FakeScalars:
    def __init__(self, values=()):
        self.values = list(values)

    def all(self):
        return self.values


class FakeResult:
    def __init__(self, value=None):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class ApplicationDB:
    def __init__(self, application=None):
        self.application = application
        self.parent_id = application.parent_id if application is not None else uuid4()
        self.school = School(id=uuid4(), name="Test School", status="active", contact_email="school@example.test")
        self.added = []
        self.execute_count = 0
        self.flush_count = 0

    async def get(self, model, _id):
        return self.school if model is School else None

    async def scalar(self, _statement):
        return self.application

    async def scalars(self, _statement):
        return FakeScalars()

    async def execute(self, _statement):
        self.execute_count += 1
        return FakeResult(self.application)

    def add(self, item):
        if isinstance(item, Application) and item.id is None:
            item.id = uuid4()
            self.application = item
        if isinstance(item, ApplicationSchool) and item.id is None:
            item.id = uuid4()
        self.added.append(item)

    async def flush(self):
        self.flush_count += 1


def application_api(db, monkeypatch):
    app = FastAPI()
    app.include_router(applications_router.router, prefix="/api/v1")
    app.include_router(multi_submit_router.router, prefix="/api/v1")
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    async def provide_db():
        return db

    async def provide_parent():
        return {"sub": str(db.parent_id), "role": "parent"}

    app.dependency_overrides[get_db] = provide_db
    app.dependency_overrides[get_current_parent] = provide_parent
    async def complete_profile(_self, _parent_id):
        return None
    monkeypatch.setattr(application_service.ProfileService, "ensure_profile_complete", complete_profile)
    return APIClient(app)


def test_chatbot_application_create_and_submit_reject_invalid_values_before_persistence(monkeypatch):
    db = ApplicationDB()
    client = application_api(db, monkeypatch)
    payload = {
        "school_id": str(db.school.id),
        "method": "chatbot",
        "form_data": {
            "student_full_name": "Arjun Kumar",
            "date_of_birth": "2015-03-15",
            "gender": "mixed",
            "grade_applying_for": "Grade 5",
        },
    }
    created = client.post("/api/v1/applications", json=payload)
    assert created.status_code == 422
    assert db.added == []

    invalid_app = Application(
        id=uuid4(), parent_id=uuid4(), method=ApplicationMethod.AGENTIC.value,
        status="draft", form_data={"student_full_name": "Arjun", "date_of_birth": "2015-02-31", "gender": "Male", "grade_applying_for": "Grade 5"},
    )
    submit_db = ApplicationDB(application=invalid_app)
    submit_client = application_api(submit_db, monkeypatch)
    submitted = submit_client.put(f"/api/v1/applications/{invalid_app.id}/submit")
    assert submitted.status_code == 422
    assert invalid_app.status == "draft"
    assert invalid_app.form_data["date_of_birth"] == "2015-02-31"

    multi_db = ApplicationDB(application=invalid_app)
    multi_client = application_api(multi_db, monkeypatch)
    multi_response = multi_client.post(
        "/api/v1/applications/submit-multi",
        json={"application_id": str(invalid_app.id), "school_ids": [str(uuid4())]},
    )
    assert multi_response.status_code == 422
    assert invalid_app.status == "draft"
    assert multi_db.execute_count == 1


def test_non_chatbot_application_create_keeps_existing_path_unchanged(monkeypatch):
    db = ApplicationDB()
    client = application_api(db, monkeypatch)
    response = client.post(
        "/api/v1/applications",
        json={
            "school_id": str(db.school.id),
            "method": "school_first",
            "form_data": {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
                "gender": "Female",
                "grade_applying_for": "Grade 5",
            },
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["method"] == "school_first"
    assert response.json()["form_data"]["gender"] == "Female"
    assert len(db.added) == 2


def test_agentic_application_update_rejects_invalid_correction_and_preserves_form(monkeypatch):
    existing_form = {
        "student_full_name": "Arjun Kumar",
        "date_of_birth": "2015-03-15",
        "gender": "Male",
        "grade_applying_for": "Grade 5",
    }
    application = Application(
        id=uuid4(), parent_id=uuid4(), method=ApplicationMethod.AGENTIC.value,
        status="draft", form_data=copy.deepcopy(existing_form),
    )
    application.application_schools = []
    application.documents = []
    db = ApplicationDB(application)
    client = application_api(db, monkeypatch)
    rejected = client.put(
        f"/api/v1/applications/{application.id}",
        json={"form_data": {"gender": "mixed"}},
    )
    assert rejected.status_code == 422
    assert application.form_data == existing_form
    assert db.flush_count == 0

    accepted = client.put(
        f"/api/v1/applications/{application.id}",
        json={"form_data": {"gender": "Female"}},
    )
    assert accepted.status_code == 200, accepted.text
    assert application.form_data["gender"] == "Female"
    assert application.form_data["student_full_name"] == "Arjun Kumar"
    assert db.flush_count == 1


def test_non_chatbot_application_update_keeps_existing_unvalidated_path(monkeypatch):
    existing_form = {
        "student_full_name": "Arjun Kumar",
        "date_of_birth": "2015-03-15",
        "gender": "Male",
        "grade_applying_for": "Grade 5",
    }
    application = Application(
        id=uuid4(), parent_id=uuid4(), method=ApplicationMethod.SCHOOL_FIRST.value,
        status="draft", form_data=copy.deepcopy(existing_form),
    )
    application.application_schools = []
    application.documents = []
    db = ApplicationDB(application)
    client = application_api(db, monkeypatch)
    response = client.put(
        f"/api/v1/applications/{application.id}",
        json={"form_data": {"gender": "mixed"}},
    )
    assert response.status_code == 200, response.text
    assert application.form_data["gender"] == "mixed"
    assert application.form_data["student_full_name"] == "Arjun Kumar"
    assert db.flush_count == 1


@pytest.mark.parametrize("topic", ["review", "schools", "documents"])
def test_select_child_outside_topic_fields_does_not_raise_unbound_error(topic, monkeypatch):
    session = ChatSession({"input": {
        "current_topic": topic,
        "application_data": {
            "_children": [{
                "id": "child-1",
                "name": "Aarav Test",
                "dob": "2016-05-10",
                "gender": "Male",
                "nationality": "Indian",
            }],
        },
        "conversation_history": [],
    }})
    client, _ = make_api(ChatDB(session), monkeypatch, {})
    response = client.post(
        "/api/v1/chatbot/select-child",
        json={"session_id": str(session.id), "child_id": "child-1"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["current_topic"] == topic
    assert payload["application_data"]["student_full_name"] == "Aarav Test"
    assert payload["application_data"]["date_of_birth"] == "2016-05-10"


def test_select_child_uses_validated_optional_state_before_advancing(monkeypatch):
    session = ChatSession({"input": {
        "current_topic": "student_details",
        "application_data": {
            "nationality": "   ",
            "_children": [{
                "id": "child-1",
                "name": "Aarav Test",
                "dob": "2016-05-10",
                "gender": "Male",
                "nationality": "",
            }],
        },
        "conversation_history": [],
    }})
    client, _ = make_api(ChatDB(session), monkeypatch, {})
    response = client.post(
        "/api/v1/chatbot/select-child",
        json={"session_id": str(session.id), "child_id": "child-1"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["current_topic"] == "student_details"
    assert "nationality" not in payload["application_data"]
    assert "nationality" in payload["message"].lower()


class ChatSubmissionDB(ChatDB):
    def __init__(self, session: ChatSession, applications=()):
        super().__init__(session)
        self.applications = list(applications)

    async def scalars(self, _statement):
        return FakeScalars([
            app for app in self.applications
            if app.parent_id == self.session.parent_id
            and app.method == ApplicationMethod.AGENTIC.value
            and app.status == "submitted"
        ])


def test_application_submitted_command_requires_verified_submitted_application(monkeypatch):
    school_id = uuid4()
    session = ChatSession({"input": {
        "current_topic": "documents",
        "application_data": {
            "student_full_name": "Aarav Test",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
            "grade_applying_for": "Grade 5",
            "emergency_contact_name": "Priya Test",
            "emergency_contact_phone": "+919876543210",
            "_selected_school_ids": [str(school_id)],
        },
        "conversation_history": [],
    }})

    # No submitted Application yet -> must NOT mark session submitted.
    db = ChatSubmissionDB(session, applications=[])
    client, _ = make_api(db, monkeypatch, {})
    unverified = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "__application_submitted__"},
    )
    assert unverified.status_code == 200, unverified.text
    assert unverified.json()["status"] == "active"
    assert session.status == "active"

    # Submitted Application missing required photo -> still must NOT mark submitted.
    incomplete_app = Application(
        id=uuid4(),
        parent_id=session.parent_id,
        method=ApplicationMethod.AGENTIC.value,
        status="submitted",
        form_data={"student_full_name": "Aarav Test"},
    )
    incomplete_app.application_schools = [
        ApplicationSchool(application_id=incomplete_app.id, school_id=school_id, status="pending")
    ]
    incomplete_app.documents = [
        ApplicationDocument(application_id=incomplete_app.id, category="birth_cert")
    ]
    db.applications = [incomplete_app]
    missing_doc = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "__application_submitted__"},
    )
    assert missing_doc.status_code == 200, missing_doc.text
    assert missing_doc.json()["status"] == "active"
    assert session.status == "active"

    # Verified submitted Application with selected school and required docs -> marks submitted.
    verified_app = Application(
        id=uuid4(),
        parent_id=session.parent_id,
        method=ApplicationMethod.AGENTIC.value,
        status="submitted",
        form_data={"student_full_name": "Aarav Test"},
    )
    verified_app.application_schools = [
        ApplicationSchool(application_id=verified_app.id, school_id=school_id, status="pending")
    ]
    verified_app.documents = [
        ApplicationDocument(application_id=verified_app.id, category="birth_cert"),
        ApplicationDocument(application_id=verified_app.id, category="photo"),
    ]
    db.applications = [verified_app]
    verified = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "__application_submitted__"},
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "submitted"
    assert session.status == "submitted"


class MultiSubmitDB:
    def __init__(self, application, schools, docs, existing_links, staff_by_school):
        self.application = application
        self.parent_id = application.parent_id
        self.schools = list(schools)
        self.docs = list(docs)
        self.links = list(existing_links)
        self.staff_by_school = staff_by_school
        self.flush_count = 0

    async def scalars(self, _statement):
        return FakeScalars(self.docs)

    async def execute(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is Application:
            return FakeResult(self.application)
        if entity is School:
            return SimpleNamespace(scalars=lambda: FakeScalars(self.schools))
        if entity is ApplicationSchool:
            return SimpleNamespace(scalars=lambda: FakeScalars(self.links))
        if entity is SchoolStaff:
            # Extract bound school_id from WHERE clause
            school_id = next(iter(statement.compile().params.values()))
            return SimpleNamespace(
                scalars=lambda: FakeScalars(self.staff_by_school.get(school_id, []))
            )
        raise AssertionError(f"Unexpected execute entity: {entity}")

    def add(self, item):
        if isinstance(item, ApplicationSchool):
            if item.id is None:
                item.id = uuid4()
            self.links.append(item)

    async def flush(self):
        self.flush_count += 1


def test_multi_submit_uses_student_full_name_and_is_idempotent_on_repeat(monkeypatch):
    parent_id = uuid4()
    school_a = School(id=uuid4(), name="Alpha Academy", status="active", contact_email="a@example.test")
    school_b = School(id=uuid4(), name="Beta Public School", status="active", contact_email="b@example.test")
    app = Application(
        id=uuid4(),
        parent_id=parent_id,
        method=ApplicationMethod.AGENTIC.value,
        status="draft",
        form_data={
            "student_full_name": "Meera Nair",
            "date_of_birth": "2016-04-12",
            "gender": "Female",
            "grade_applying_for": "Grade 4",
            "emergency_contact_name": "Rohan Nair",
            "emergency_contact_phone": "+919876543210",
        },
    )
    docs = [
        ApplicationDocument(application_id=app.id, category="birth_cert"),
        ApplicationDocument(application_id=app.id, category="photo"),
    ]
    # Initial draft link for school_a (as created by ApplicationService.create) has submitted_at=None.
    draft_link_a = ApplicationSchool(
        id=uuid4(),
        application_id=app.id,
        school_id=school_a.id,
        status="pending",
        submitted_at=None,
    )
    staff_by_school = {
        school_a.id: [SchoolStaff(school_id=school_a.id, email="staff-a@example.test")],
        school_b.id: [SchoolStaff(school_id=school_b.id, email="staff-b@example.test")],
    }
    db = MultiSubmitDB(app, [school_a, school_b], docs, [draft_link_a], staff_by_school)
    notifications = []

    async def fake_notify(_db, *, template, recipient_email, variables):
        notifications.append((recipient_email, template, variables))

    monkeypatch.setattr(multi_submit_service, "notify", fake_notify)
    client = application_api(db, monkeypatch)

    first = client.post(
        "/api/v1/applications/submit-multi",
        json={"application_id": str(app.id), "school_ids": [str(school_a.id), str(school_b.id)]},
    )
    assert first.status_code == 200, first.text
    assert app.status == "submitted"
    assert draft_link_a.submitted_at is not None
    assert len(notifications) == 2
    assert {n[0] for n in notifications} == {"staff-a@example.test", "staff-b@example.test"}
    assert all(n[1] == "app_received" for n in notifications)
    assert all(n[2]["student_name"] == "Meera Nair" for n in notifications)
    assert all(n[2]["grade"] == "Grade 4" for n in notifications)

    # Repeat submit to the same schools must not send duplicate emails.
    repeat = client.post(
        "/api/v1/applications/submit-multi",
        json={"application_id": str(app.id), "school_ids": [str(school_a.id), str(school_b.id)]},
    )
    assert repeat.status_code == 200, repeat.text
    assert len(notifications) == 2


def test_list_sessions_counts_submitted_schools_for_submitted_status(monkeypatch):
    parent_id = uuid4()
    session = ChatSession({
        "input": {
            "current_topic": "documents",
            "application_data": {
                "student_full_name": "Aarav Test",
                "date_of_birth": "2016-05-10",
                "gender": "Male",
                "grade_applying_for": "Grade 3",
                "emergency_contact_name": "Priya Test",
                "emergency_contact_phone": "+919876543210",
            },
        }
    })
    session.parent_id = parent_id
    session.status = "submitted"
    submitted_app = Application(
        id=uuid4(),
        parent_id=parent_id,
        method=ApplicationMethod.AGENTIC.value,
        status="submitted",
        form_data={"student_full_name": "Aarav Test"},
    )

    class ListSessionsDB:
        def __init__(self):
            self.session = session

        async def scalars(self, statement):
            entity = statement.column_descriptions[0].get("entity")
            if entity is chatbot_service.ChatbotSession:
                return FakeScalars([session])
            if entity is Application:
                return FakeScalars([submitted_app])
            raise AssertionError(f"Unexpected scalars entity: {entity}")

        async def scalar(self, _statement):
            return 2

    client, _ = make_api(ListSessionsDB(), monkeypatch)
    response = client.get("/api/v1/chatbot/sessions")
    assert response.status_code == 200, response.text
    sessions = response.json()
    assert len(sessions) == 1
    assert sessions[0]["status"] == "submitted"
    assert sessions[0]["submitted_school_count"] == 2


def test_select_schools_rejects_invalid_and_inactive_school_ids_before_transition(monkeypatch):
    active_school = School(id=uuid4(), name="Active Academy", status="active", required_documents=[])
    inactive_school_id = uuid4()
    session = ChatSession({
        "input": {
            "current_topic": "schools",
            "application_data": {
                "student_full_name": "Aarav Test",
                "date_of_birth": "2016-05-10",
                "gender": "Male",
                "grade_applying_for": "Grade 3",
                "emergency_contact_name": "Priya Test",
                "emergency_contact_phone": "+919876543210",
            },
        }
    })

    class SchoolSelectDB(ChatDB):
        async def scalars(self, statement):
            entity = statement.column_descriptions[0].get("entity")
            if entity is School:
                params = statement.compile().params
                requested_ids = []
                for value in params.values():
                    if isinstance(value, (list, tuple, set)):
                        requested_ids.extend(value)
                return FakeScalars(
                    [active_school] if active_school.id in requested_ids else []
                )
            raise AssertionError(f"Unexpected scalars entity: {entity}")

    db = SchoolSelectDB(session)
    client, _ = make_api(db, monkeypatch)

    bad_uuid = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "__select_schools__:not-a-uuid"},
    )
    assert bad_uuid.status_code == 200, bad_uuid.text
    assert session.current_topic == "schools"
    assert not session.application_data.get("_selected_school_ids")

    inactive = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": f"__select_schools__:{inactive_school_id}"},
    )
    assert inactive.status_code == 200, inactive.text
    assert session.current_topic == "schools"
    assert not session.application_data.get("_selected_school_ids")

    valid = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": f"__select_schools__:{active_school.id}"},
    )
    assert valid.status_code == 200, valid.text
    assert session.current_topic == "documents"
    assert session.application_data.get("_selected_school_ids") == [str(active_school.id)]


class ChildPickerFlowDB:
    def __init__(self, saved_children):
        self.parent_id = uuid4()
        self.session = SimpleNamespace(parent_id=self.parent_id)
        self.saved_children = saved_children
        self.flush_count = 0

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()
        self.session = obj

    async def flush(self):
        self.flush_count += 1

    async def scalar(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is chatbot_service.ChatbotSession:
            return self.session
        if entity is chatbot_service.ParentProfile:
            return None
        return 0

    async def scalars(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is chatbot_service.ChatbotSession:
            return FakeScalars([])
        if entity is chatbot_service.Child:
            return FakeScalars(self.saved_children)
        raise AssertionError(f"Unexpected scalars entity: {entity}")


def _synthetic_saved_child():
    return SimpleNamespace(
        id=uuid4(),
        full_name="Aarav Test",
        date_of_birth="2016-05-10",
        gender="Male",
        nationality="Indian",
        previous_school_name=None,
        previous_board=None,
        previous_grade=None,
        previous_marks=None,
        medical_conditions=None,
        special_needs=None,
    )


def test_child_picker_present_on_start_and_greeting_then_hidden_after_name_turn(monkeypatch):
    saved_child = _synthetic_saved_child()
    db = ChildPickerFlowDB([saved_child])
    client, _ = make_api(db, monkeypatch, extracted_fields={}, topic_complete=False)

    llm_outputs = iter([
        {"message": "Welcome! Select a child or tell me their name.", "extracted_fields": {}, "topic_complete": False},
        {"message": "Hello! Please share your child's full name.", "extracted_fields": {}, "topic_complete": False},
        {
            "message": "Thanks! What is Riya Patel's date of birth?",
            "extracted_fields": {"student_full_name": "Riya Patel"},
            "topic_complete": False,
        },
    ])

    async def fake_llm(_messages):
        return next(llm_outputs)

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)

    start_res = client.post("/api/v1/chatbot/start")
    assert start_res.status_code == 200, start_res.text
    start_body = start_res.json()
    session_id = start_body["session_id"]
    assert len(start_body["children"]) == 1
    assert start_body["children"][0]["id"] == str(saved_child.id)

    greeting_res = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": session_id, "message": "hi"},
    )
    assert greeting_res.status_code == 200, greeting_res.text
    greeting_body = greeting_res.json()
    assert greeting_body["application_data"] == {}
    assert len(greeting_body["children"]) == 1
    assert greeting_body["children"][0]["id"] == str(saved_child.id)

    name_res = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": session_id, "message": "My child's name is Riya Patel"},
    )
    assert name_res.status_code == 200, name_res.text
    name_body = name_res.json()
    assert name_body["application_data"]["student_full_name"] == "Riya Patel"
    assert name_body["children"] == []


def test_child_picker_select_child_on_fresh_session_still_prefills(monkeypatch):
    saved_child = _synthetic_saved_child()
    db = ChildPickerFlowDB([saved_child])
    client, _ = make_api(db, monkeypatch, extracted_fields={}, topic_complete=False)

    start_res = client.post("/api/v1/chatbot/start")
    assert start_res.status_code == 200, start_res.text
    start_body = start_res.json()
    session_id = start_body["session_id"]
    assert len(start_body["children"]) == 1

    select_res = client.post(
        "/api/v1/chatbot/select-child",
        json={"session_id": session_id, "child_id": str(saved_child.id)},
    )
    assert select_res.status_code == 200, select_res.text
    select_body = select_res.json()
    assert select_body["application_data"]["student_full_name"] == "Aarav Test"
    assert select_body["application_data"]["date_of_birth"] == "2016-05-10"
    assert select_body["application_data"]["gender"] == "Male"
    assert select_body["application_data"]["nationality"] == "Indian"
    assert select_body["children"] == []


def test_exact_magesh_dob_flow_with_reextracted_name_accepts_dob(monkeypatch):
    """Reproduce: 'hi' -> 'its magesh' -> '09/08/2006' -> '8 august 2006' with re-extracted 'Magesh'."""
    db = ChildPickerFlowDB([])
    client, _ = make_api(db, monkeypatch, extracted_fields={}, topic_complete=False)

    llm_outputs = iter([
        {"message": "Welcome! What is your child's full name?", "extracted_fields": {}, "topic_complete": False},
        {"message": "Hello! What is your child's full name?", "extracted_fields": {}, "topic_complete": False},
        {"message": "Thanks! What is the date of birth?", "extracted_fields": {"student_full_name": "magesh"}, "topic_complete": False},
        {"message": "Got it.", "extracted_fields": {"date_of_birth": "09/08/2006"}, "topic_complete": False},
        {
            "message": "Thanks!",
            "extracted_fields": {"student_full_name": "Magesh", "date_of_birth": "2006-08-08"},
            "topic_complete": False,
        },
    ])

    async def fake_llm(_messages):
        return next(llm_outputs)

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)

    start_res = client.post("/api/v1/chatbot/start")
    assert start_res.status_code == 200, start_res.text
    session_id = start_res.json()["session_id"]

    r1 = client.post("/api/v1/chatbot/respond", json={"session_id": session_id, "message": "hi"})
    assert r1.status_code == 200
    assert r1.json()["application_data"] == {}

    r2 = client.post("/api/v1/chatbot/respond", json={"session_id": session_id, "message": "its magesh"})
    assert r2.status_code == 200
    assert r2.json()["application_data"]["student_full_name"] == "Magesh"

    r3 = client.post("/api/v1/chatbot/respond", json={"session_id": session_id, "message": "09/08/2006"})
    assert r3.status_code == 200
    assert "date_of_birth" not in r3.json()["application_data"]
    r3_reply = r3.json()["conversation_history"][-1]["content"].lower()
    assert "9 august 2006" in r3_reply or "spell out the month" in r3_reply

    r4 = client.post("/api/v1/chatbot/respond", json={"session_id": session_id, "message": "8 august 2006"})
    assert r4.status_code == 200
    r4_body = r4.json()
    assert r4_body["application_data"]["student_full_name"] == "Magesh"
    assert r4_body["application_data"]["date_of_birth"] == "2006-08-08"
    r4_reply = r4_body["conversation_history"][-1]["content"].lower()
    assert "not sure which child" not in r4_reply


def test_conflicting_name_candidate_does_not_block_valid_dob_in_same_turn(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {"student_full_name": "magesh"},
            "conversation_history": [
                {"role": "assistant", "content": "What is Magesh's date of birth?"},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(
        db,
        monkeypatch,
        extracted_fields={"student_full_name": "Kiran", "date_of_birth": "2006-08-08"},
        topic_complete=False,
    )

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "8 august 2006"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["application_data"]["student_full_name"] == "Magesh"
    assert body["application_data"]["date_of_birth"] == "2006-08-08"
    reply = body["conversation_history"][-1]["content"]
    assert "2006-08-08" in reply


def test_same_name_repeated_with_case_and_whitespace_variants_does_not_conflict(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {"student_full_name": "magesh"},
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's date of birth?"},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(
        db,
        monkeypatch,
        extracted_fields={"student_full_name": "  MAGESH  "},
        topic_complete=False,
    )

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "  MAGESH  "},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["application_data"]["student_full_name"] == "Magesh"
    reply = body["conversation_history"][-1]["content"].lower()
    assert "not sure which child" not in reply


def test_name_correction_with_different_name_updates_and_title_cases(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {"student_full_name": "Magesh"},
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's date of birth?"},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(
        db,
        monkeypatch,
        extracted_fields={"student_full_name": "  ravi   kumar "},
        topic_complete=False,
    )

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "change name to ravi kumar"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["application_data"]["student_full_name"] == "Ravi Kumar"
    reply = body["conversation_history"][-1]["content"].lower()
    assert "not sure which child" not in reply


@pytest.mark.parametrize(
    ("user_message", "extracted", "expected_dob"),
    [
        ("8 august 2006", {"date_of_birth": "8 august 2006"}, "2006-08-08"),
        ("8 august 2006", {}, "2006-08-08"),
        ("25/12/2010", {"date_of_birth": "25/12/2010"}, "2010-12-25"),
        ("25-12-2010", {"date_of_birth": "25-12-2010"}, "2010-12-25"),
        ("25/12/2010", {}, "2010-12-25"),
        ("25-12-2010", {}, "2010-12-25"),
    ],
)
def test_dob_spelled_out_and_unambiguous_numeric_formats_accepted(
    monkeypatch, user_message, extracted, expected_dob
):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {"student_full_name": "Magesh"},
            "conversation_history": [
                {"role": "assistant", "content": "What is Magesh's date of birth?"},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(db, monkeypatch, extracted_fields=extracted, topic_complete=False)

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": user_message},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["application_data"]["date_of_birth"] == expected_dob


@pytest.mark.parametrize(
    ("user_message", "extracted"),
    [
        ("25/12/2035", {"date_of_birth": "2035-12-25"}),
        ("25/12/2035", {}),
        ("15 August 2035", {"date_of_birth": "15 August 2035"}),
    ],
)
def test_future_dob_rejected_and_not_saved(monkeypatch, user_message, extracted):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {"student_full_name": "Magesh"},
            "conversation_history": [
                {"role": "assistant", "content": "What is Magesh's date of birth?"},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(db, monkeypatch, extracted_fields=extracted, topic_complete=False)

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": user_message},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "date_of_birth" not in body["application_data"]
    reply = body["conversation_history"][-1]["content"].lower()
    assert "future" in reply


@pytest.mark.parametrize(
    "junk_gender",
    ["Male", "unknown", "mixed", "   ", "", None],
)
def test_gender_saved_then_nationality_with_junk_gender_candidate_has_no_stale_rejection(
    monkeypatch, junk_gender
):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
            },
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's gender? Please say Male, Female, or Other."},
            ],
        }
    })
    db = ChatDB(session)

    # Turn 1: user provides gender -> saved as Male, bot asks nationality.
    client1, _ = make_api(
        db,
        monkeypatch,
        extracted_fields={"gender": "Male"},
        topic_complete=False,
    )
    resp1 = client1.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Male"},
    )
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert body1["application_data"]["gender"] == "Male"
    assert "nationality" in body1["conversation_history"][-1]["content"].lower()

    # Turn 2: user sends "america" while model also emits a stale/junk/empty gender candidate.
    client2, _ = make_api(
        db,
        monkeypatch,
        extracted_fields={"nationality": "America", "gender": junk_gender},
        topic_complete=False,
    )
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "america"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["application_data"]["gender"] == "Male"
    assert body2["application_data"]["nationality"] == "America"
    reply2 = body2["conversation_history"][-1]["content"].lower()
    assert "won't guess" not in reply2
    assert "won’t guess" not in reply2
    assert "not a recognized gender" not in reply2
    assert "supported option" not in reply2


@pytest.mark.parametrize(
    ("user_message", "extracted"),
    [
        ("not female", {"gender": "Female"}),
        ("not female", {"gender": "Male"}),
        ("no male", {"gender": "Male"}),
        ("isn't male", {"gender": "Male"}),
        ("isn't male", {}),
    ],
)
def test_negated_gender_mentions_are_not_saved_and_ask_confirmation(
    monkeypatch, user_message, extracted
):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
            },
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's gender? Please say Male, Female, or Other."},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(db, monkeypatch, extracted_fields=extracted, topic_complete=False)

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": user_message},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "gender" not in body["application_data"]
    reply = body["conversation_history"][-1]["content"].lower()
    assert "male" in reply and "female" in reply and "other" in reply


@pytest.mark.parametrize(
    ("user_message", "extracted", "expected_gender"),
    [
        ("female", {"gender": "Female"}, "Female"),
        ("boy", {"gender": "Male"}, "Male"),
        ("boy", {"gender": "boy"}, "Male"),
        ("it's female", {"gender": "Female"}, "Female"),
    ],
)
def test_plain_gender_mentions_still_save(
    monkeypatch, user_message, extracted, expected_gender
):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
            },
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's gender? Please say Male, Female, or Other."},
            ],
        }
    })
    db = ChatDB(session)
    client, _ = make_api(db, monkeypatch, extracted_fields=extracted, topic_complete=False)

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": user_message},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["application_data"]["gender"] == expected_gender
    reply = body["conversation_history"][-1]["content"].lower()
    assert "won't guess" not in reply
    assert "won’t guess" not in reply
    assert "not a recognized gender" not in reply


def test_academic_topic_transition_preface_appears_only_on_topic_change(monkeypatch):
    session = ChatSession({
        "input": {
            "current_topic": "student_details",
            "application_data": {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
                "gender": "Male",
            },
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS["nationality"]},
            ],
        }
    })
    db = ChatDB(session)
    preface = chatbot_service._TOPIC_PREFACES["academic_history"]

    # Turn 1: complete student_details -> transitions to academic_history with preface once.
    client1, _ = make_api(db, monkeypatch, extracted_fields={"nationality": "Indian"}, topic_complete=False)
    resp1 = client1.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": "Indian"})
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert body1["current_topic"] == "academic_history"
    reply1 = body1["conversation_history"][-1]["content"]
    assert preface in reply1

    # Turn 2: answer grade within academic_history -> preface must NOT repeat.
    client2, _ = make_api(db, monkeypatch, extracted_fields={"grade_applying_for": "Grade 6"}, topic_complete=False)
    resp2 = client2.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": "6"})
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["current_topic"] == "academic_history"
    assert body2["application_data"]["grade_applying_for"] == "Grade 6"
    reply2 = body2["conversation_history"][-1]["content"]
    assert preface not in reply2
    assert reply2.strip() != reply1.strip()


def test_bare_affirmative_to_optional_question_narrows_to_single_detail_without_loop(monkeypatch):
    initial_q = chatbot_service._FIELD_PROMPTS["previous_school_name"]
    session = ChatSession({
        "input": {
            "current_topic": "academic_history",
            "application_data": {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
                "gender": "Male",
                "nationality": "Indian",
                "grade_applying_for": "Grade 6",
            },
            "conversation_history": [
                {"role": "assistant", "content": initial_q},
            ],
        }
    })
    db = ChatDB(session)

    # Turn 1: bare "yes" must not save "Yes" and must narrow instead of repeating the identical question.
    client1, _ = make_api(db, monkeypatch, extracted_fields={}, topic_complete=False)
    resp1 = client1.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": "yes"})
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert "previous_school_name" not in body1["application_data"]
    reply1 = body1["conversation_history"][-1]["content"]
    assert reply1.strip() != initial_q.strip()
    assert "school" in reply1.lower()
    assert "board" not in reply1.lower() and "marks" not in reply1.lower()

    # Turn 2: unrecognized filler must trigger generic loop guard (never repeat identical reply).
    client2, _ = make_api(db, monkeypatch, extracted_fields={}, topic_complete=False)
    resp2 = client2.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": "hmm"})
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert "previous_school_name" not in body2["application_data"]
    reply2 = body2["conversation_history"][-1]["content"]
    assert reply2.strip() != reply1.strip()

    # Turn 3: provide school name -> saved, then bare "no" declines only previous_board.
    client3, _ = make_api(
        db, monkeypatch, extracted_fields={"previous_school_name": "Green Valley"}, topic_complete=False
    )
    resp3 = client3.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": "Green Valley"})
    assert resp3.status_code == 200, resp3.text
    body3 = resp3.json()
    assert body3["application_data"]["previous_school_name"] == "Green Valley"

    client4, _ = make_api(db, monkeypatch, extracted_fields={}, topic_complete=False)
    resp4 = client4.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": "no"})
    assert resp4.status_code == 200, resp4.text
    body4 = resp4.json()
    assert body4["application_data"]["previous_board"] == "None"
    assert "previous_marks" not in body4["application_data"]
    assert body4["current_topic"] == "academic_history"


@pytest.mark.parametrize(
    ("start_topic", "target_topic", "initial_data", "turns"),
    [
        (
            "student_details",
            "academic_history",
            {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
                "gender": "Male",
            },
            [
                ("Indian", {"nationality": "Indian"}),
                ("6", {"grade_applying_for": "Grade 6"}),
                ("yes", {}),
                ("Green Valley", {"previous_school_name": "Green Valley"}),
                ("no", {}),
                ("88%", {"previous_marks": "88%"}),
            ],
        ),
        (
            "academic_history",
            "additional_info",
            {
                "student_full_name": "Arjun Kumar",
                "date_of_birth": "2015-03-15",
                "gender": "Male",
                "nationality": "Indian",
                "grade_applying_for": "Grade 6",
                "previous_school_name": "Green Valley",
                "previous_board": "CBSE",
            },
            [
                ("90%", {"previous_marks": "90%"}),
                ("Priya Kumar", {"emergency_contact_name": "Priya Kumar"}),
                ("9876543210", {"emergency_contact_phone": "9876543210"}),
                ("yes", {}),
                ("Mild asthma", {"medical_conditions": "Mild asthma"}),
                ("no", {}),
            ],
        ),
    ],
)
def test_multiturn_topics_never_repeat_preface_or_identical_bot_messages(
    monkeypatch, start_topic, target_topic, initial_data, turns
):
    first_missing = next(f for f in chatbot_service.TOPIC_FIELDS[start_topic] if not initial_data.get(f))
    session = ChatSession({
        "input": {
            "current_topic": start_topic,
            "application_data": dict(initial_data),
            "conversation_history": [
                {"role": "assistant", "content": chatbot_service._FIELD_PROMPTS[first_missing]},
            ],
        }
    })
    db = ChatDB(session)
    preface = chatbot_service._TOPIC_PREFACES[target_topic]
    preface_turns = []

    for idx, (user_msg, extracted) in enumerate(turns):
        client, _ = make_api(db, monkeypatch, extracted_fields=extracted, topic_complete=False)
        resp = client.post("/api/v1/chatbot/respond", json={"session_id": str(session.id), "message": user_msg})
        assert resp.status_code == 200, resp.text
        reply = resp.json()["conversation_history"][-1]["content"]
        if preface in reply:
            preface_turns.append(idx)

    # Preface appears at most once — only on the topic-transition turn (turn 0).
    assert preface_turns == [0]

    # No two consecutive assistant messages are identical.
    assistant_msgs = [
        m["content"].strip()
        for m in session.conversation_history
        if m["role"] == "assistant"
    ]
    for prev_msg, next_msg in zip(assistant_msgs, assistant_msgs[1:]):
        assert prev_msg != next_msg, f"Repeated identical bot message: {prev_msg!r}"


def _make_school_filter_fixtures():
    return [
        School(
            id=uuid4(),
            name="Lotus CBSE Public School",
            board="CBSE",
            area="Indiranagar",
            city="Bengaluru",
            state="Karnataka",
            status="active",
            grades_offered=["Grade 1", "Grade 5"],
            required_documents=[],
        ),
        School(
            id=uuid4(),
            name="Sunrise CBSE Academy",
            board="CBSE",
            area="Adyar",
            city="Chennai",
            state="Tamil Nadu",
            status="active",
            grades_offered=["Grade 1", "Grade 5"],
            required_documents=[],
        ),
        School(
            id=uuid4(),
            name="Dormant CBSE Campus",
            board="CBSE",
            area="Koramangala",
            city="Bengaluru",
            state="Karnataka",
            status="inactive",
            grades_offered=["Grade 1"],
            required_documents=[],
        ),
        School(
            id=uuid4(),
            name="Maple ICSE International",
            board="ICSE",
            area="Whitefield",
            city="Bengaluru",
            state="Karnataka",
            status="active",
            grades_offered=["Grade 1", "Grade 5"],
            required_documents=[],
        ),
        School(
            id=uuid4(),
            name="Harbor ICSE High",
            board="ICSE",
            area="Velachery",
            city="Chennai",
            state="Tamil Nadu",
            status="active",
            grades_offered=["Grade 1", "Grade 5"],
            required_documents=[],
        ),
    ]


class SchoolFilterDB(ChatDB):
    """Fake async DB that evaluates School SELECT WHERE clauses against synthetic fixtures."""

    def __init__(self, session: ChatSession, schools: list[School]):
        super().__init__(session)
        self.schools = list(schools)

    async def scalars(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is not School:
            raise AssertionError(f"Unexpected scalars entity: {entity}")

        compiled = statement.compile()
        sql_text = str(compiled).lower()
        params = compiled.params

        matched = list(self.schools)
        for key, value in params.items():
            key_l = key.lower()
            if "status" in key_l:
                if isinstance(value, (list, tuple, set)):
                    matched = [s for s in matched if s.status in value]
                else:
                    matched = [s for s in matched if s.status == value]
            elif "board" in key_l:
                matched = [s for s in matched if s.board == value]
            elif "city" in key_l:
                needle = str(value).strip("%").lower()
                matched = [s for s in matched if needle in (s.city or "").lower()]
            elif "name" in key_l:
                needle = str(value).strip("%").lower()
                matched = [s for s in matched if needle in (s.name or "").lower()]
            elif "area" in key_l:
                needle = str(value).strip("%").lower()
                matched = [s for s in matched if needle in (s.area or "").lower()]

        assert "schools.status =" in sql_text, f"Expected active-only status predicate, got: {sql_text}"
        matched.sort(key=lambda s: s.name)
        return FakeScalars(matched)


def _make_schools_session() -> ChatSession:
    return ChatSession({
        "input": {
            "current_topic": "schools",
            "application_data": {
                "student_full_name": "Aarav Test",
                "date_of_birth": "2016-05-10",
                "gender": "Male",
                "grade_applying_for": "Grade 5",
                "emergency_contact_name": "Priya Test",
                "emergency_contact_phone": "+919876543210",
            },
            "conversation_history": [],
        }
    })


def test_school_filter_manual_icse_then_chat_only_cbse(monkeypatch):
    fixtures = _make_school_filter_fixtures()
    session = _make_schools_session()
    db = SchoolFilterDB(session, fixtures)
    client, llm_calls = make_api(db, monkeypatch)

    # Step 1: Manual ICSE dropdown filter
    manual_resp = client.get(
        "/api/v1/chatbot/search-schools",
        params={"session_id": str(session.id), "board": "ICSE"},
    )
    assert manual_resp.status_code == 200, manual_resp.text
    manual_body = manual_resp.json()
    expected_icse_ids = {str(s.id) for s in fixtures if s.status == "active" and s.board == "ICSE"}
    assert manual_body["school_filters"]["board"] == "ICSE"
    assert {s["id"] for s in manual_body["schools"]} == expected_icse_ids

    # Step 2: Chat "show me only cbse schools" replaces board=CBSE and returns all active CBSE schools
    chat_resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "show me only cbse schools"},
    )
    assert chat_resp.status_code == 200, chat_resp.text
    chat_body = chat_resp.json()
    expected_cbse_ids = {str(s.id) for s in fixtures if s.status == "active" and s.board == "CBSE"}
    assert chat_body["school_filters"] == {"board": "CBSE", "city": "", "name": ""}
    assert {s["id"] for s in chat_body["schools"]} == expected_cbse_ids
    assert all(s["board"] == "CBSE" and s["status"] == "active" for s in chat_body["schools"])
    assert llm_calls == []


def test_school_filter_preserves_unmentioned_fields_and_reply_lists_only_returned_schools(monkeypatch):
    fixtures = _make_school_filter_fixtures()
    session = _make_schools_session()
    db = SchoolFilterDB(session, fixtures)
    client, llm_calls = make_api(db, monkeypatch)

    # Set manual board=ICSE and city=Bengaluru
    manual_resp = client.get(
        "/api/v1/chatbot/search-schools",
        params={"session_id": str(session.id), "board": "ICSE", "city": "Bengaluru"},
    )
    assert manual_resp.status_code == 200, manual_resp.text
    assert manual_resp.json()["school_filters"] == {"board": "ICSE", "city": "Bengaluru", "name": ""}

    # Chat mentions only board -> board replaced by CBSE, city persists
    chat_resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "only cbse"},
    )
    assert chat_resp.status_code == 200, chat_resp.text
    body = chat_resp.json()
    assert body["school_filters"] == {"board": "CBSE", "city": "Bengaluru", "name": ""}

    expected_schools = [
        s for s in fixtures if s.status == "active" and s.board == "CBSE" and s.city == "Bengaluru"
    ]
    returned_names = {s["name"] for s in body["schools"]}
    assert returned_names == {s.name for s in expected_schools}

    reply = body["message"]
    assert str(len(expected_schools)) in reply
    for s in fixtures:
        if s.name in returned_names:
            assert s.name in reply
        else:
            assert s.name not in reply
    assert llm_calls == []


def test_school_filter_zero_results_offers_clear(monkeypatch):
    fixtures = _make_school_filter_fixtures()
    session = _make_schools_session()
    db = SchoolFilterDB(session, fixtures)
    client, llm_calls = make_api(db, monkeypatch)

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "show me schools in Atlantis"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["school_filters"]["city"] == "Atlantis"
    assert body["schools"] == []
    reply_lower = body["message"].lower()
    assert "0" in reply_lower or "no active schools" in reply_lower
    assert "clear" in reply_lower or "reset" in reply_lower
    for s in fixtures:
        assert s.name not in body["message"]
    assert llm_calls == []


@pytest.mark.parametrize("reset_phrase", ["clear filters", "reset", "all schools"])
def test_school_filter_reset_clears_all_filters(monkeypatch, reset_phrase):
    fixtures = _make_school_filter_fixtures()
    session = _make_schools_session()
    db = SchoolFilterDB(session, fixtures)
    client, llm_calls = make_api(db, monkeypatch)

    # Apply manual filters first
    manual_resp = client.get(
        "/api/v1/chatbot/search-schools",
        params={"session_id": str(session.id), "board": "ICSE", "city": "Chennai", "name": "Harbor"},
    )
    assert manual_resp.status_code == 200, manual_resp.text
    assert manual_resp.json()["school_filters"] == {"board": "ICSE", "city": "Chennai", "name": "Harbor"}

    # Reset via chat
    reset_resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": reset_phrase},
    )
    assert reset_resp.status_code == 200, reset_resp.text
    body = reset_resp.json()
    expected_active = [s for s in fixtures if s.status == "active"]
    assert body["school_filters"] == {"board": "", "city": "", "name": ""}
    assert {s["id"] for s in body["schools"]} == {str(s.id) for s in expected_active}
    assert all(s["status"] == "active" for s in body["schools"])
    for s in fixtures:
        if s.status == "active":
            assert s.name in body["message"]
        else:
            assert s.name not in body["message"]
    assert llm_calls == []









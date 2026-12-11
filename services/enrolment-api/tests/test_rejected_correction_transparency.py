"""API-turn tests for rejected-correction transparency and ack-only re-asking."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.services import chatbot_service, chatbot_validation
from tests.test_parent_chatbot_dataset import ChatDB, ChatSession, make_api


def _mock_clock(monkeypatch, dt_utc: datetime) -> None:
    monkeypatch.setattr(chatbot_validation, "_now_utc", lambda: dt_utc)


def _new_session(
    *,
    topic: str = "student_details",
    application_data: dict | None = None,
    conversation_history: list | None = None,
) -> tuple[ChatSession, ChatDB]:
    session = ChatSession(
        {
            "input": {
                "current_topic": topic,
                "application_data": dict(application_data or {}),
                "conversation_history": list(conversation_history or []),
            }
        }
    )
    return session, ChatDB(session)


def test_saved_dob_invalid_correction_explains_kept_value_and_valid_correction_clears(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="student_details",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2006-07-09",
        },
    )
    client, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": "2026-07-09"})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "no no its 9th july 2026"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["application_data"]["date_of_birth"] == "2006-07-09"
    assert session.application_data["date_of_birth"] == "2006-07-09"
    assert "2006-07-09" in body["message"]
    assert "gender" in body["message"].lower()
    assert body["message"].count("?") == 1

    rc = body["rejected_corrections"]["date_of_birth"]
    assert rc["kept_value"] == "2006-07-09"
    assert rc["attempted_value"] == "2026-07-09"
    assert rc["reason"] == "implausible_age_too_young"

    # Valid correction updates state and clears rejected_corrections.
    client2, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": "2008-07-09"})
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "sorry, 9 july 2008"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["application_data"]["date_of_birth"] == "2008-07-09"
    assert "rejected_corrections" not in body2
    assert "_rejected_corrections" not in session.application_data


def test_confirming_kept_value_clears_rejected_correction(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="student_details",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2006-07-09",
        },
    )
    client1, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": "2026-07-09"})
    resp1 = client1.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "no no its 9th july 2026"},
    )
    assert resp1.status_code == 200, resp1.text
    assert "date_of_birth" in resp1.json()["rejected_corrections"]

    client2, _ = make_api(db, monkeypatch, extracted_fields={})
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "keep 2006-07-09"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["application_data"]["date_of_birth"] == "2006-07-09"
    assert "rejected_corrections" not in body2
    assert "_rejected_corrections" not in session.application_data


def test_saved_name_invalid_correction_and_valid_clear(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="student_details",
        application_data={"student_full_name": "Arjun"},
    )
    client1, _ = make_api(db, monkeypatch, extracted_fields={"student_full_name": "Ananya"})

    resp1 = client1.post(
        "/api/v1/chatbot/respond",
        json={
            "session_id": str(session.id),
            "message": "Change student name to Ananya and my daughter Mira too.",
        },
    )
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert body1["application_data"]["student_full_name"] == "Arjun"
    assert "Arjun" in body1["message"]
    assert "date of birth" in body1["message"].lower()
    assert body1["message"].count("?") == 1
    assert body1["rejected_corrections"]["student_full_name"]["kept_value"] == "Arjun"
    assert body1["rejected_corrections"]["student_full_name"]["attempted_value"] == "Ananya"

    client2, _ = make_api(db, monkeypatch, extracted_fields={"student_full_name": "Arjun Mehta"})
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "sorry, Arjun Mehta"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["application_data"]["student_full_name"] == "Arjun Mehta"
    assert "rejected_corrections" not in body2
    assert "_rejected_corrections" not in session.application_data


def test_saved_grade_invalid_correction_and_valid_clear(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
            "grade_applying_for": "Grade 5",
            "previous_school_name": "Sunrise School",
        },
    )
    client1, _ = make_api(db, monkeypatch, extracted_fields={"grade_applying_for": "Grade 99"})

    resp1 = client1.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "change grade to Grade 99"},
    )
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert body1["application_data"]["grade_applying_for"] == "Grade 5"
    assert "Grade 5" in body1["message"]
    assert "board" in body1["message"].lower()
    assert body1["message"].count("?") == 1
    assert body1["rejected_corrections"]["grade_applying_for"]["kept_value"] == "Grade 5"
    assert body1["rejected_corrections"]["grade_applying_for"]["attempted_value"] == "Grade 99"

    client2, _ = make_api(db, monkeypatch, extracted_fields={"grade_applying_for": "Grade 6"})
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "change grade to Grade 6"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["application_data"]["grade_applying_for"] == "Grade 6"
    assert "rejected_corrections" not in body2
    assert "_rejected_corrections" not in session.application_data


def test_unsaved_field_rejection_keeps_existing_ask_again_behavior(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="student_details",
        application_data={"student_full_name": "Arjun"},
    )
    client, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": "2026-07-09"})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "9 July 2026"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "date_of_birth" not in body["application_data"]
    assert "rejected_corrections" not in body
    assert "_rejected_corrections" not in session.application_data
    assert "previously saved" not in body["message"].lower()
    assert "gender" not in body["message"].lower()


@pytest.mark.parametrize("ack_word", ["proceed", "ok", "continue"])
def test_unrecognized_ack_reasks_pending_question_once_without_preface(monkeypatch, ack_word):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    preface = chatbot_service._TOPIC_PREFACES["academic_history"]
    initial_q = chatbot_service._FIELD_PROMPTS["grade_applying_for"]
    session, db = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
        },
        conversation_history=[
            {"role": "assistant", "content": f"{preface} {initial_q}"},
        ],
    )
    client, _ = make_api(db, monkeypatch, extracted_fields={})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": ack_word},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["current_topic"] == "academic_history"
    assert preface not in body["message"]
    assert body["message"] == initial_q
    assert body["message"].count("?") == 1

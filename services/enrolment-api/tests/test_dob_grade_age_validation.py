"""API-turn tests for config-driven DOB and grade-age validation.

Policy status: policy-dependent, outside the 39 confirmed dataset cases.
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.config import get_settings
from app.services import chatbot_validation
from tests.test_parent_chatbot_dataset import ChatDB, ChatSession, make_api

POLICY_STATUS = "policy_dependent"
OUTSIDE_CONFIRMED_39 = True


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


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
                "application_data": application_data or {"student_full_name": "Arjun"},
                "conversation_history": conversation_history or [],
            }
        }
    )
    return session, ChatDB(session)


@pytest.mark.parametrize(
    "clock_utc",
    [
        datetime(2026, 4, 15, 6, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc),
    ],
)
def test_nine_july_2026_is_rejected_with_clear_message(monkeypatch, clock_utc):
    _mock_clock(monkeypatch, clock_utc)
    session, db = _new_session()
    client, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": "2026-07-09"})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "DOB is 9 July 2026"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "date_of_birth" not in body["application_data"]
    assert "date_of_birth" not in session.application_data
    assert "?" in body["message"] or "date of birth" in body["message"].lower()


def test_today_and_tomorrow_are_rejected(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 4, 15, 6, 0, tzinfo=timezone.utc))

    for message, candidate in [
        ("DOB is 15 April 2026", "2026-04-15"),
        ("DOB is 16 April 2026", "2026-04-16"),
    ]:
        session, db = _new_session()
        client, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": candidate})
        resp = client.post(
            "/api/v1/chatbot/respond",
            json={"session_id": str(session.id), "message": message},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "date_of_birth" not in body["application_data"]
        assert "date_of_birth" not in session.application_data


def test_2016_05_10_with_grade_5_passes(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
        },
    )
    client, _ = make_api(db, monkeypatch, extracted_fields={"grade_applying_for": "Grade 5"})

    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Grade 5"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["application_data"]["date_of_birth"] == "2016-05-10"
    assert body["application_data"]["grade_applying_for"] == "Grade 5"
    assert "age_grade_warning" not in body
    assert "_age_grade_warning" not in session.application_data


def test_2016_dob_with_grade_12_warns_and_records_acknowledgement(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
        },
    )
    client, _ = make_api(db, monkeypatch, extracted_fields={"grade_applying_for": "Grade 12"})

    resp1 = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Grade 12"},
    )
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert body1["application_data"]["date_of_birth"] == "2016-05-10"
    assert body1["application_data"]["grade_applying_for"] == "Grade 12"
    warning1 = body1["age_grade_warning"]
    assert warning1["status"] == "pending"
    assert warning1["age_years"] == 10
    assert warning1["min_age_years"] == 17
    assert body1["message"].count("?") == 1
    assert "10" in body1["message"] and "17" in body1["message"]

    # Parent acknowledges both values are intended -> marks acknowledged and does not ask again.
    client2, _ = make_api(db, monkeypatch, extracted_fields={})
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "yes"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["age_grade_warning"]["status"] == "acknowledged"
    assert "17" not in body2["message"]

    # Subsequent turn keeps acknowledgement and never repeats the warning.
    client3, _ = make_api(db, monkeypatch, extracted_fields={"previous_school_name": "Sunrise Public School"})
    resp3 = client3.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Sunrise Public School"},
    )
    assert resp3.status_code == 200, resp3.text
    body3 = resp3.json()
    assert body3["age_grade_warning"]["status"] == "acknowledged"
    assert "17" not in body3["message"]


def test_grade_then_dob_arrival_order(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))

    # Grade 12 already stored, then 2016-05-10 arrives -> warns
    session_warn, db_warn = _new_session(
        topic="student_details",
        application_data={
            "student_full_name": "Arjun",
            "gender": "Male",
            "grade_applying_for": "Grade 12",
        },
    )
    client_warn, _ = make_api(db_warn, monkeypatch, extracted_fields={"date_of_birth": "2016-05-10"})
    resp_warn = client_warn.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session_warn.id), "message": "10 May 2016"},
    )
    assert resp_warn.status_code == 200, resp_warn.text
    body_warn = resp_warn.json()
    assert body_warn["application_data"]["date_of_birth"] == "2016-05-10"
    assert body_warn["application_data"]["grade_applying_for"] == "Grade 12"
    assert body_warn["age_grade_warning"]["status"] == "pending"

    # Grade 5 already stored, then 2016-05-10 arrives -> passes
    session_ok, db_ok = _new_session(
        topic="student_details",
        application_data={
            "student_full_name": "Arjun",
            "gender": "Male",
            "grade_applying_for": "Grade 5",
        },
    )
    client_ok, _ = make_api(db_ok, monkeypatch, extracted_fields={"date_of_birth": "2016-05-10"})
    resp_ok = client_ok.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session_ok.id), "message": "10 May 2016"},
    )
    assert resp_ok.status_code == 200, resp_ok.text
    body_ok = resp_ok.json()
    assert body_ok["application_data"]["date_of_birth"] == "2016-05-10"
    assert "age_grade_warning" not in body_ok


def test_dob_correction_clears_warning(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
        },
    )
    client1, _ = make_api(db, monkeypatch, extracted_fields={"grade_applying_for": "Grade 12"})
    resp1 = client1.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Grade 12"},
    )
    assert resp1.status_code == 200
    assert resp1.json()["age_grade_warning"]["status"] == "pending"

    client2, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": "2009-05-10"})
    resp2 = client2.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "Sorry, DOB is 10 May 2009"},
    )
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["application_data"]["date_of_birth"] == "2009-05-10"
    assert "age_grade_warning" not in body2
    assert "_age_grade_warning" not in session.application_data


def test_29_feb_valid_and_invalid_years(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))

    # Valid leap year 2016
    s_valid, db_valid = _new_session()
    client_valid, _ = make_api(db_valid, monkeypatch, extracted_fields={"date_of_birth": "2016-02-29"})
    resp_valid = client_valid.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_valid.id), "message": "29 February 2016"},
    )
    assert resp_valid.status_code == 200, resp_valid.text
    assert resp_valid.json()["application_data"]["date_of_birth"] == "2016-02-29"

    # Invalid non-leap year 2015
    s_invalid, db_invalid = _new_session()
    client_invalid, _ = make_api(db_invalid, monkeypatch, extracted_fields={"date_of_birth": "2015-02-29"})
    resp_invalid = client_invalid.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_invalid.id), "message": "29 February 2015"},
    )
    assert resp_invalid.status_code == 200, resp_invalid.text
    assert "date_of_birth" not in resp_invalid.json()["application_data"]


@pytest.mark.parametrize(
    ("message", "candidate"),
    [
        ("31 February 2015", "2015-02-31"),
        ("31/02/2015", "31/02/2015"),
    ],
)
def test_31_feb_rejected(monkeypatch, message, candidate):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session()
    client, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": candidate})
    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": message},
    )
    assert resp.status_code == 200, resp.text
    assert "date_of_birth" not in resp.json()["application_data"]


@pytest.mark.parametrize("candidate", ["09/08/06", "2006-08-09"])
def test_two_digit_year_09_08_06_rejected_asking_full_year(monkeypatch, candidate):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))
    session, db = _new_session()
    client, _ = make_api(db, monkeypatch, extracted_fields={"date_of_birth": candidate})
    resp = client.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(session.id), "message": "09/08/06"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "date_of_birth" not in body["application_data"]
    assert "4-digit year" in body["message"].lower()


def test_ist_day_boundary_uses_asia_kolkata_not_utc(monkeypatch):
    # 2026-07-08 19:00 UTC == 2026-07-09 00:30 IST
    monkeypatch.setenv("MIN_PLAUSIBLE_AGE_YEARS", "0")
    get_settings.cache_clear()
    _mock_clock(monkeypatch, datetime(2026, 7, 8, 19, 0, tzinfo=timezone.utc))

    # 2026-07-08 is yesterday in IST -> accepted (with MIN_PLAUSIBLE_AGE_YEARS=0)
    s_yest, db_yest = _new_session()
    client_yest, _ = make_api(db_yest, monkeypatch, extracted_fields={"date_of_birth": "2026-07-08"})
    resp_yest = client_yest.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_yest.id), "message": "8 July 2026"},
    )
    assert resp_yest.status_code == 200, resp_yest.text
    assert resp_yest.json()["application_data"]["date_of_birth"] == "2026-07-08"

    # 2026-07-09 is today in IST (even though UTC date is still July 8) -> rejected
    s_today, db_today = _new_session()
    client_today, _ = make_api(db_today, monkeypatch, extracted_fields={"date_of_birth": "2026-07-09"})
    resp_today = client_today.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_today.id), "message": "9 July 2026"},
    )
    assert resp_today.status_code == 200, resp_today.text
    assert "date_of_birth" not in resp_today.json()["application_data"]


def test_warn_vs_block_modes_reject_later_value_in_block_mode(monkeypatch):
    _mock_clock(monkeypatch, datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc))

    # Block mode, DOB-then-grade -> grade rejected, DOB preserved
    monkeypatch.setenv("AGE_GRADE_MODE", "block")
    get_settings.cache_clear()
    s_block_g, db_block_g = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
        },
    )
    client_block_g, _ = make_api(db_block_g, monkeypatch, extracted_fields={"grade_applying_for": "Grade 12"})
    resp_block_g = client_block_g.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_block_g.id), "message": "Grade 12"},
    )
    assert resp_block_g.status_code == 200, resp_block_g.text
    body_block_g = resp_block_g.json()
    assert body_block_g["application_data"]["date_of_birth"] == "2016-05-10"
    assert "grade_applying_for" not in body_block_g["application_data"]
    assert "age_grade_warning" not in body_block_g

    # Block mode, grade-then-DOB -> DOB rejected, grade preserved
    s_block_d, db_block_d = _new_session(
        topic="student_details",
        application_data={
            "student_full_name": "Arjun",
            "gender": "Male",
            "grade_applying_for": "Grade 12",
        },
    )
    client_block_d, _ = make_api(db_block_d, monkeypatch, extracted_fields={"date_of_birth": "2016-05-10"})
    resp_block_d = client_block_d.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_block_d.id), "message": "10 May 2016"},
    )
    assert resp_block_d.status_code == 200, resp_block_d.text
    body_block_d = resp_block_d.json()
    assert body_block_d["application_data"]["grade_applying_for"] == "Grade 12"
    assert "date_of_birth" not in body_block_d["application_data"]

    # Warn mode -> saves both and records pending warning
    monkeypatch.setenv("AGE_GRADE_MODE", "warn")
    get_settings.cache_clear()
    s_warn, db_warn = _new_session(
        topic="academic_history",
        application_data={
            "student_full_name": "Arjun",
            "date_of_birth": "2016-05-10",
            "gender": "Male",
        },
    )
    client_warn, _ = make_api(db_warn, monkeypatch, extracted_fields={"grade_applying_for": "Grade 12"})
    resp_warn = client_warn.post(
        "/api/v1/chatbot/respond",
        json={"session_id": str(s_warn.id), "message": "Grade 12"},
    )
    assert resp_warn.status_code == 200, resp_warn.text
    body_warn = resp_warn.json()
    assert body_warn["application_data"]["date_of_birth"] == "2016-05-10"
    assert body_warn["application_data"]["grade_applying_for"] == "Grade 12"
    assert body_warn["age_grade_warning"]["status"] == "pending"

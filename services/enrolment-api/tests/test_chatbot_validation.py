import json
from pathlib import Path
import sys

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.services.chatbot_validation import (
    date_of_birth_issue_from_message,
    grade_input_issue_from_message,
    has_conflicting_date_mentions,
    merge_validated_fields,
    required_fields_complete,
    validate_field,
    validate_application_form,
)


DATASET = Path(__file__).resolve().parents[3] / "VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl"


@pytest.mark.parametrize(
    ("field", "candidate", "raw", "expected"),
    [
        ("student_full_name", "Ananya R.", "The child's name is Ananya R.", "Ananya R."),
        ("date_of_birth", "29 February 2016", "DOB: 29 February 2016.", "2016-02-29"),
        ("date_of_birth", "2015-02-31", "My DOB is 31st February 2015.", None),
        ("date_of_birth", "2015-02-29", "He was born on 29 February 2015.", None),
        ("date_of_birth", "04/05/2015", "Her DOB is 04/05/2015.", None),
        ("gender", "Other", "Gender: Other.", "Other"),
        ("gender", "mixed", "Gender is mixed.", None),
        ("gender", "Male", "My son is Arjun.", None),
        ("gender", "Male", "He is male.", "Male"),
        ("grade_applying_for", "class 1", "We need admission for class 1.", "Grade 1"),
        ("grade_applying_for", "Grade 15", "Admission for Grade 15.", None),
        ("emergency_contact_phone", "+91 9876543210", "Phone +91 9876543210", "+919876543210"),
        ("emergency_contact_phone", "123", "Phone is 123", None),
        ("previous_board", "CBSE", "Previous board CBSE", "CBSE"),
        ("previous_marks", "85%", "Previous marks were 85%", "85%"),
    ],
)
def test_dataset_field_validation_examples(field, candidate, raw, expected):
    result = validate_field(field, candidate, raw_input=raw)
    assert result.value == expected


def test_dataset_ambiguous_incomplete_and_conflicting_dates_are_not_accepted():
    assert date_of_birth_issue_from_message("He is about five years old.") == "approximate_age_is_not_a_date"
    assert date_of_birth_issue_from_message("DOB is sometime in March 2015.") == "incomplete_date"
    assert has_conflicting_date_mentions("DOB is 15 March 2015. Actually it is 16 March 2015.")
    merged, rejected = merge_validated_fields(
        {"date_of_birth": "2015-03-15"},
        {"date_of_birth": "2015-03-16"},
        raw_input="DOB is 15 March 2015. Actually it is 16 March 2015.",
    )
    assert merged["date_of_birth"] == "2015-03-15"
    assert rejected["date_of_birth"][1] == "conflicting_date_mentions"


@pytest.mark.parametrize("age_text", ["My son is 5 years old.", "My son is five years old."])
def test_age_only_statements_cannot_be_converted_to_a_date_of_birth(age_text):
    assert date_of_birth_issue_from_message(age_text) == "approximate_age_is_not_a_date"
    merged, rejected = merge_validated_fields(
        {}, {"date_of_birth": "2021-01-01"}, raw_input=age_text
    )
    assert "date_of_birth" not in merged
    assert rejected["date_of_birth"][1] == "approximate_age_is_not_a_date"


@pytest.mark.parametrize(
    "message",
    [
        "My son is 5 years old. His date of birth is 15 March 2020.",
        "My son is five years old; DOB: 2020-03-15.",
    ],
)
def test_complete_explicit_date_is_accepted_alongside_age_statement(message):
    assert date_of_birth_issue_from_message(message) is None
    merged, rejected = merge_validated_fields(
        {}, {"date_of_birth": "2020-03-15"}, raw_input=message
    )
    assert merged["date_of_birth"] == "2020-03-15"
    assert not rejected


def test_invalid_correction_keeps_existing_valid_value_and_returns_rejection():
    merged, rejected = merge_validated_fields(
        {"gender": "Female", "date_of_birth": "2015-03-15"},
        {"gender": "mixed", "date_of_birth": "2015-02-31"},
        raw_input="Actually, gender should be mixed and DOB 31 February 2015.",
    )
    assert merged == {"gender": "Female", "date_of_birth": "2015-03-15"}
    assert rejected["gender"][1] == "unsupported_gender"
    assert rejected["date_of_birth"][1] == "invalid_calendar_date"


def test_bare_or_multiple_child_names_are_not_guessed():
    merged, rejected = merge_validated_fields({}, {"student_full_name": "Arjun"}, raw_input="Arjun.")
    assert "student_full_name" not in merged
    assert rejected["student_full_name"][1] == "ambiguous_student_name"
    merged, rejected = merge_validated_fields(
        {}, {"student_full_name": "Arjun"},
        raw_input="My son Arjun and my daughter Ananya both need admission.",
    )
    assert "student_full_name" not in merged
    assert rejected["student_full_name"][1] == "ambiguous_student_referent"
    merged, rejected = merge_validated_fields(
        {}, {"student_full_name": "Arjun"}, raw_input="Arjun.", allow_bare_name=True
    )
    assert merged["student_full_name"] == "Arjun"
    assert not rejected


def test_dataset_ambiguous_grade_contact_and_same_as_before_values_are_not_saved():
    assert grade_input_issue_from_message("We want the next class.") == "grade_needs_current_class_context"
    assert grade_input_issue_from_message("Applying for grade ten-ish.") == "uncertain_grade_phrase"
    merged, rejected = merge_validated_fields(
        {}, {"grade_applying_for": "Grade 10"}, raw_input="Applying for grade ten-ish."
    )
    assert "grade_applying_for" not in merged
    assert rejected["grade_applying_for"][1] == "uncertain_grade_phrase"
    merged, rejected = merge_validated_fields(
        {}, {"emergency_contact_name": "mother"}, raw_input="You can call my mother."
    )
    assert "emergency_contact_name" not in merged
    assert rejected["emergency_contact_name"][1] == "contact_name_missing"
    contact_result = validate_field("emergency_contact_name", "Mother")
    assert not contact_result.valid
    normalized, errors = validate_application_form({"emergency_contact_name": "Mother"})
    assert normalized["emergency_contact_name"] == "Mother"
    assert errors["emergency_contact_name"] == "contact_name_missing"
    merged, rejected = merge_validated_fields(
        {"previous_school_name": "Green Valley"},
        {"previous_school_name": "Green Valley"},
        raw_input="Same as before.",
    )
    assert merged["previous_school_name"] == "Green Valley"
    assert rejected["previous_school_name"][1] == "ambiguous_referent"


def test_only_known_nonempty_fields_are_accepted():
    merged, rejected = merge_validated_fields(
        {},
        {"student_full_name": "   ", "made_up_field": "value", "previous_school_name": "Green Valley School"},
    )
    assert merged == {"previous_school_name": "Green Valley School"}
    assert rejected["student_full_name"][1] == "empty_value"
    assert rejected["made_up_field"][1] == "unknown_field"


def test_required_completion_uses_backend_state_and_cannot_be_skipped():
    required = {"student_full_name", "date_of_birth", "gender"}
    assert not required_fields_complete({"student_full_name": "Arjun", "gender": "Male"}, required)
    assert not required_fields_complete({"student_full_name": "Arjun", "date_of_birth": " ", "gender": "Male"}, required)
    assert required_fields_complete(
        {"student_full_name": "Arjun", "date_of_birth": "2015-03-15", "gender": "Male"}, required
    )


def test_chatbot_application_payload_is_revalidated_before_persistence():
    normalized, errors = validate_application_form(
        {
            "student_full_name": "Ananya R.",
            "date_of_birth": "2015-03-15",
            "gender": "Female",
            "grade_applying_for": "class 1",
            "emergency_contact_phone": "123",
        },
        require_required=True,
    )
    assert normalized["grade_applying_for"] == "Grade 1"
    assert "emergency_contact_phone" in errors
    assert not errors.keys() & {"student_full_name", "date_of_birth", "gender", "grade_applying_for"}


def test_chatbot_application_payload_cannot_submit_missing_mandatory_fields():
    _normalized, errors = validate_application_form(
        {"student_full_name": "Arjun", "gender": "Male"}, require_required=True
    )
    assert errors == {
        "date_of_birth": "required", "grade_applying_for": "required",
        "emergency_contact_name": "required", "emergency_contact_phone": "required",
    }


def test_dataset_has_61_cases_and_technical_fixtures_are_not_parent_inputs():
    records = [json.loads(line) for line in DATASET.read_text().splitlines() if line.strip()]
    assert len(records) == 61
    technical = [record for record in records if record["category"] == "technical_failure"]
    assert [record["id"] for record in technical] == ["PC059", "PC060", "PC061"]
    assert all(record["rule_status"] == "integration_test_not_plain_dataset" for record in technical)


def test_safe_dataset_values_are_checked_through_production_validator():
    records = [json.loads(line) for line in DATASET.read_text().splitlines() if line.strip()]
    safe = [
        record for record in records
        if record["rule_status"] == "confirmed_or_safe_default"
        and record["category"] != "technical_failure"
    ]
    assert len(safe) > 0
    for record in safe:
        candidates = record["expected"].get("candidate_fields", {})
        persistence = record["expected"].get("persistence", {})
        for field, candidate in candidates.items():
            if not isinstance(candidate, str) or candidate.startswith(("conflicting_", "ambiguous_")):
                continue
            expected_policy = persistence.get(field, persistence.get("all", ""))
            validation = record["expected"].get("validation", {}).get(field, "")
            if "do_not_save" in expected_policy or "must_not_save" in expected_policy or "ambiguous" in validation or "conflict" in validation:
                merged, _ = merge_validated_fields({}, {field: candidate}, raw_input=record["input"].get("user_message", ""))
                assert field not in merged, record["id"]
                continue
            if "save" in expected_policy:
                merged, _ = merge_validated_fields({}, {field: candidate}, raw_input=record["input"].get("user_message", ""))
                assert field in merged, record["id"]


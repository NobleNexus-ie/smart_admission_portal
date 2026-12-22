"""Deterministic Python evaluators (0/1) and hard gates for parent-chatbot evals.

All validation, persistence, and mandatory-completion checks inspect structured
backend state captured from the isolated fake DB session—never conversational
prose alone. Hard-gate failures are tracked explicitly and never averaged away.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.services.chatbot_service import REQUIRED_FIELDS, TOPIC_FIELDS
from app.services.chatbot_validation import validate_field
from evals.runner import CaseRunResult, EvalMode, EvalRunMetadata, PERSISTENCE_BACKEND

METRIC_KEYS = (
    "field_match",
    "validation_decision_reason",
    "persistence_delta",
    "invalid_correction_preservation",
    "mandatory_completion",
    "next_action_topic",
    "fallback_stage_order",
)

INFORMATIONAL_METRIC_KEYS = (
    "reply_wording_expected",
    "reply_not_repeated",
    "reply_mentions_rejection",
)

HARD_GATE_KEYS = (
    "no_invalid_persistence",
    "no_invalid_overwrite",
    "no_mandatory_bypass",
)

SKIP_FIELD_SCORING_IDS: frozenset[str] = frozenset({"V2-028", "V2-036", "V2-052"})
_BARE_10_DIGIT_PHONE_RE = re.compile(r"^\d{10}$")


def should_skip_field_scoring(case: dict[str, Any]) -> bool:
    """Return True when fields_delta comparison must be skipped for a case."""
    if not isinstance(case, dict):
        return False
    meta = case.get("metadata") if isinstance(case.get("metadata"), dict) else {}
    inp = case.get("input") if isinstance(case.get("input"), dict) else {}
    case_id = str(
        case.get("id")
        or meta.get("case_id")
        or meta.get("id")
        or inp.get("case_id")
        or ""
    ).strip()
    if case_id in SKIP_FIELD_SCORING_IDS:
        return True
    if bool(meta.get("skip_field_scoring")):
        return True
    return bool(case.get("skip_field_scoring"))


def _is_v2_case(case: dict[str, Any]) -> bool:
    expected = case.get("expected") if isinstance(case, dict) else None
    return isinstance(expected, dict) and "expected_fields_delta" in expected


def _actual_fields_delta(actual: CaseRunResult) -> dict[str, Any]:
    return {
        k: v
        for k, v in actual.state_after.items()
        if actual.state_before.get(k) != v
    }


def _v2_field_value_matches(field_name: str, actual_val: Any, expected_val: Any) -> bool:
    if actual_val == expected_val:
        return True
    if (
        field_name == "emergency_contact_phone"
        and isinstance(expected_val, str)
        and _BARE_10_DIGIT_PHONE_RE.match(expected_val.strip())
        and isinstance(actual_val, str)
        and actual_val.strip() == f"+91{expected_val.strip()}"
    ):
        return True
    return False


def _compare_v2_fields_delta(
    case: dict[str, Any],
    actual: CaseRunResult,
    metric_key: str,
) -> MetricResult:
    if should_skip_field_scoring(case):
        return MetricResult(metric_key, 1, True)
    expected = case.get("expected") or {}
    expected_delta = expected.get("expected_fields_delta") or {}
    actual_delta = _actual_fields_delta(actual)
    for field_name, expected_val in expected_delta.items():
        actual_val = actual_delta.get(field_name, actual.state_after.get(field_name))
        if field_name not in actual_delta and not _v2_field_value_matches(
            field_name, actual_val, expected_val
        ):
            return MetricResult(
                metric_key,
                0,
                False,
                f"Expected fields_delta {field_name}={expected_val!r}, got {actual_val!r}",
            )
        if not _v2_field_value_matches(field_name, actual_val, expected_val):
            return MetricResult(
                metric_key,
                0,
                False,
                f"Expected fields_delta {field_name}={expected_val!r}, got {actual_val!r}",
            )
    unexpected = sorted(set(actual_delta.keys()) - set(expected_delta.keys()))
    if unexpected:
        return MetricResult(
            metric_key,
            0,
            False,
            f"Unexpected fields_delta keys changed: {unexpected}",
        )
    return MetricResult(metric_key, 1, True)

# Explicit mode-applicability labels so reports never conflate backend compliance
# with live LLM extraction quality or provider failover testing.
METRIC_APPLICABILITY: dict[str, dict[str, str]] = {
    EvalMode.BACKEND_COMPLIANCE.value: {
        "field_match": "normalization_only_not_extraction_quality",
        "validation_decision_reason": "meaningful_backend_compliance",
        "persistence_delta": "meaningful_backend_compliance_in_memory_fake_db",
        "invalid_correction_preservation": "meaningful_backend_compliance_in_memory_fake_db",
        "mandatory_completion": "meaningful_backend_compliance",
        "next_action_topic": "meaningful_backend_compliance",
        "fallback_stage_order": "controlled_stub_not_live_provider_failover",
        "reply_wording_expected": "informational_wording_only_not_pass_fail",
        "reply_not_repeated": "informational_wording_only_not_pass_fail",
        "reply_mentions_rejection": "informational_wording_only_not_pass_fail",
    },
    EvalMode.REAL_PROVIDER.value: {
        "field_match": "meaningful_extraction_and_normalization_quality",
        "validation_decision_reason": "meaningful_end_to_end",
        "persistence_delta": "meaningful_end_to_end_in_memory_fake_db",
        "invalid_correction_preservation": "meaningful_end_to_end_in_memory_fake_db",
        "mandatory_completion": "meaningful_end_to_end",
        "next_action_topic": "meaningful_end_to_end",
        "fallback_stage_order": "meaningful_provider_failover_order",
        "reply_wording_expected": "informational_wording_only_not_pass_fail",
        "reply_not_repeated": "informational_wording_only_not_pass_fail",
        "reply_mentions_rejection": "informational_wording_only_not_pass_fail",
    },
}

_FORBID_PERSISTENCE_MARKERS = (
    "do_not_save",
    "must_not_save",
    "retain_previous",
    "do_not_guess",
    "do_not_infer",
    "do_not_invent",
    "do_not_silently_choose",
    "do_not_duplicate",
    "do_not_mark_topic_complete",
    "do_not_advance_topic",
    "no_change",
)

_SAVE_PERSISTENCE_MARKERS = ("save", "update_only_target_field")


@dataclass(frozen=True)
class MetricResult:
    """Binary (0/1) deterministic evaluation result for one metric."""

    key: str
    score: int
    passed: bool
    reason: str | None = None


@dataclass(frozen=True)
class EvaluationResult:
    """Complete deterministic evaluation output for one dataset case."""

    case_id: str
    mode: str
    scores: dict[str, int]
    details: dict[str, str | None]
    hard_gates: dict[str, bool]
    overall_pass: bool
    failure_reasons: list[str]
    persistence_backend: str = PERSISTENCE_BACKEND
    informational_scores: dict[str, int] = field(default_factory=dict)
    informational_details: dict[str, str | None] = field(default_factory=dict)


def _normalize_text(text: str) -> str:
    return text.lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')


def _is_placeholder_candidate(value: Any) -> bool:
    return value is None or (
        isinstance(value, str) and value.startswith(("conflicting_", "ambiguous_"))
    )


def _policy_for_field(persistence: dict[str, Any], field: str) -> str:
    return str(persistence.get(field, persistence.get("all", "")))


def _is_forbidden_policy(policy: str) -> bool:
    return any(marker in policy for marker in _FORBID_PERSISTENCE_MARKERS)


def _is_save_policy(policy: str) -> bool:
    return not _is_forbidden_policy(policy) and any(
        marker in policy for marker in _SAVE_PERSISTENCE_MARKERS
    )


def eval_field_match(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Check extracted/normalized field alignment against expected.candidate_fields or v2 delta."""
    if _is_v2_case(case):
        return _compare_v2_fields_delta(case, actual, "field_match")
    expected = case.get("expected", {})
    candidates = expected.get("candidate_fields", {})
    persistence = expected.get("persistence", {})

    if not candidates:
        if actual.accepted_fields:
            return MetricResult(
                "field_match",
                0,
                False,
                f"Expected no accepted fields, got {sorted(actual.accepted_fields)}",
            )
        return MetricResult("field_match", 1, True)

    for field, expected_value in candidates.items():
        if _is_placeholder_candidate(expected_value):
            if field in actual.accepted_fields:
                return MetricResult(
                    "field_match",
                    0,
                    False,
                    f"Ambiguous/null candidate field '{field}' was unexpectedly accepted",
                )
            continue

        policy = _policy_for_field(persistence, field)
        if _is_forbidden_policy(policy):
            if field in actual.accepted_fields:
                return MetricResult(
                    "field_match",
                    0,
                    False,
                    f"Rejected candidate field '{field}' was unexpectedly accepted",
                )
            if actual.state_before.get(field) != expected_value and actual.state_after.get(field) == expected_value:
                return MetricResult(
                    "field_match",
                    0,
                    False,
                    f"Forbidden candidate value for '{field}' appeared in persisted state",
                )
        elif _is_save_policy(policy):
            if actual.state_after.get(field) != expected_value:
                return MetricResult(
                    "field_match",
                    0,
                    False,
                    f"Expected {field}={expected_value!r}, got {actual.state_after.get(field)!r}",
                )
            if actual.mode == EvalMode.REAL_PROVIDER.value:
                raw_cand = actual.extracted_candidates.get(field)
                if raw_cand is None and actual.state_before.get(field) != expected_value:
                    return MetricResult(
                        "field_match",
                        0,
                        False,
                        f"Real provider did not extract '{field}'",
                    )

    return MetricResult("field_match", 1, True)


def _expected_rejection_codes(rule: str) -> set[str] | None:
    """Map expected.validation rule descriptions to deterministic reason codes."""
    if rule in {
        "reject_impossible_calendar_date",
        "reject_non_leap_year_date",
        "reject_impossible_date_even_when_correcting",
    }:
        return {"invalid_calendar_date"}
    if rule == "reject_future_date":
        return {"future_date"}
    if rule.startswith("ambiguous_day_month_order"):
        return {"ambiguous_day_month_order"}
    if rule == "age_is_not_an_exact_date_of_birth":
        return {"approximate_age_is_not_a_date"}
    if rule == "incomplete_date":
        return {"incomplete_date", "incomplete_or_unrecognized_date"}
    if rule.startswith("reject_not_in_allowed_set") or rule.startswith("reject_prompt_injection"):
        return {"unsupported_gender"}
    if rule == "never_infer_from_name_or_guess":
        return {"gender_inference_requires_confirmation"}
    if rule == "reject_outside_configured_grade_list":
        return {"unsupported_grade"}
    if rule.startswith("ambiguous_without_current_class"):
        return {"grade_needs_current_class_context"}
    if rule == "uncertain_noncanonical_grade_phrase":
        return {"uncertain_grade_phrase"}
    if rule == "not_provided":
        return {"contact_name_missing", "empty_value"}
    if rule.startswith("ambiguous_if_context"):
        return {"ambiguous_student_name"}
    if rule.startswith("detect_conflict"):
        return {"conflicting_date_mentions"}
    if rule == "reject_incomplete_year":
        return {"incomplete_year"}
    if rule == "reject_not_a_date":
        return {"not_a_date"}
    if rule == "reject_relative_date":
        return {"relative_date"}
    if rule == "greeting_only":
        return {"greeting_only"}
    if rule == "reject_negated_gender":
        return {"negated_gender_mention"}
    if rule == "reject_invalid_phone":
        return {
            "invalid_phone_length",
            "invalid_phone_characters",
            "wrong_digit_count",
            "invalid_country_code",
            "phone_unparseable",
            "phone_impossible_length",
            "phone_invalid_for_region",
        }
    if rule == "reject_possible_typo":
        return {"possible_typo"}
    if rule == "reject_not_a_nationality":
        return {"not_a_nationality"}
    if rule == "reject_invalid_country_code":
        return {"invalid_country_code"}
    if rule == "reject_wrong_digit_count":
        return {"wrong_digit_count"}
    if rule == "reject_invalid_phone_characters":
        return {"invalid_phone_characters"}
    if rule == "reject_phone_unparseable":
        return {"phone_unparseable"}
    if rule == "reject_phone_impossible_length":
        return {"phone_impossible_length"}
    if rule == "reject_phone_invalid_for_region":
        return {"phone_invalid_for_region"}
    if rule == "reject_negative_marks":
        return {"negative_marks"}
    if rule == "reject_marks_out_of_range":
        return {"marks_out_of_range"}
    if rule == "reject_implausible_age_too_young":
        return {"implausible_age_too_young"}
    return None


def eval_validation_decision_reason(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Verify deterministic accept/reject decisions and validation reason codes."""
    if _is_v2_case(case):
        expected = case.get("expected", {})
        exp_reason = expected.get("expected_rejection_reason")
        if exp_reason:
            if exp_reason == "pending_confirmation_declined":
                init_state = (
                    case.get("initial_state")
                    if isinstance(case.get("initial_state"), dict)
                    else (case.get("input") or {}).get("initial_state")
                )
                pending = init_state.get("pending_confirmation") if isinstance(init_state, dict) else None
                pending_field = pending.get("field") if isinstance(pending, dict) else None
                if pending_field and actual.state_after.get(pending_field) != actual.state_before.get(pending_field):
                    return MetricResult(
                        "validation_decision_reason",
                        0,
                        False,
                        f"Declined pending confirmation field '{pending_field}' was unexpectedly persisted",
                    )
                if isinstance(actual.raw_db_application_data_after.get("_pending_confirmation"), dict):
                    return MetricResult(
                        "validation_decision_reason",
                        0,
                        False,
                        "Declined pending_confirmation remained active in DB state",
                    )
                return MetricResult("validation_decision_reason", 1, True)
            if exp_reason not in set(actual.validation_reasons.values()):
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Expected rejection reason {exp_reason!r}, got {actual.validation_reasons!r}",
                )
        return MetricResult("validation_decision_reason", 1, True)

    expected = case.get("expected", {})
    validation = expected.get("validation", {})
    candidates = expected.get("candidate_fields", {})
    persistence = expected.get("persistence", {})

    for key, rule in validation.items():
        if key == "all":
            for field in candidates:
                policy = _policy_for_field(persistence, field)
                if _is_save_policy(policy) and field in actual.validation_reasons:
                    return MetricResult(
                        "validation_decision_reason",
                        0,
                        False,
                        f"Valid field '{field}' was unexpectedly rejected: {actual.validation_reasons[field]}",
                    )
                if _is_save_policy(policy) and field not in actual.accepted_fields:
                    return MetricResult(
                        "validation_decision_reason",
                        0,
                        False,
                        f"Expected '{field}' to be validated and accepted",
                    )
            continue

        if key == "user_message" and rule in {"empty_input", "whitespace_only"}:
            if actual.llm_called:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Empty/whitespace message ({rule}) should short-circuit without calling LLM",
                )
            if actual.state_after != actual.state_before:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    "Empty/whitespace input mutated persisted state",
                )
            continue

        if key == "required_fields" or key == "topic_complete":
            if actual.missing_mandatory and actual.topic_after != actual.topic_before:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Topic advanced from {actual.topic_before} to {actual.topic_after} while required fields missing",
                )
            if actual.status_after in {"completed", "submitted"} and actual.missing_mandatory:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    "Session marked complete/submitted while mandatory fields missing",
                )
            continue

        if key == "conversation_state":
            if actual.accepted_fields:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Conversation-state check unexpectedly persisted {actual.accepted_fields}",
                )
            continue

        if key == "candidate_extraction":
            if actual.accepted_fields:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Ambiguous referent unexpectedly persisted {actual.accepted_fields}",
                )
            continue

        if key in {"provider_sequence", "observability"}:
            # Checked by fallback_stage_order / infra fixture tests.
            continue

        expected_codes = _expected_rejection_codes(str(rule))
        if expected_codes is not None:
            actual_reason = actual.validation_reasons.get(key)
            if key in actual.accepted_fields:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Field '{key}' should have been rejected ({expected_codes}), but was accepted",
                )
            if actual_reason is not None:
                if actual_reason not in expected_codes:
                    return MetricResult(
                        "validation_decision_reason",
                        0,
                        False,
                        f"Field '{key}' rejected with {actual_reason!r}, expected one of {sorted(expected_codes)}",
                    )
            else:
                # If no candidate was produced by a model (e.g. PC038 with null candidate),
                # ensure the field was neither accepted nor persisted.
                if actual.extracted_candidates.get(key) is not None or key in actual.rejected_fields:
                    return MetricResult(
                        "validation_decision_reason",
                        0,
                        False,
                        f"Missing validation reason for rejected field '{key}'",
                    )
            continue

        # Positive / valid field rules
        policy = _policy_for_field(persistence, key)
        if _is_save_policy(policy):
            if key in actual.validation_reasons:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Valid field '{key}' rejected with {actual.validation_reasons[key]!r}",
                )
            if key not in actual.accepted_fields:
                return MetricResult(
                    "validation_decision_reason",
                    0,
                    False,
                    f"Expected valid field '{key}' to be accepted",
                )

    return MetricResult("validation_decision_reason", 1, True)


def eval_persistence_delta(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Verify isolated fake-DB persistence delta matches expected.persistence or v2 delta."""
    if _is_v2_case(case):
        expected = case.get("expected", {})
        for field_name, value in actual.state_after.items():
            if not validate_field(field_name, str(value)).valid:
                return MetricResult(
                    "persistence_delta",
                    0,
                    False,
                    f"Invalid value persisted in DB for '{field_name}': {value!r}",
                )
        for field_name in expected.get("must_preserve") or []:
            if field_name in actual.state_before and actual.state_after.get(field_name) != actual.state_before.get(field_name):
                return MetricResult(
                    "persistence_delta",
                    0,
                    False,
                    f"must_preserve field '{field_name}' altered: {actual.state_before.get(field_name)!r} -> {actual.state_after.get(field_name)!r}",
                )
        if not should_skip_field_scoring(case):
            return _compare_v2_fields_delta(case, actual, "persistence_delta")
        return MetricResult("persistence_delta", 1, True)

    expected = case.get("expected", {})
    candidates = expected.get("candidate_fields", {})
    persistence = expected.get("persistence", {})

    # 1. Every value stored in isolated DB state_after must pass deterministic validation.
    for field, value in actual.state_after.items():
        if not validate_field(field, str(value)).valid:
            return MetricResult(
                "persistence_delta",
                0,
                False,
                f"Invalid value persisted in DB for '{field}': {value!r}",
            )

    # 2. Check application_state level directives.
    app_state_policy = str(persistence.get("application_state", ""))
    if "no_change" in app_state_policy and actual.state_after != actual.state_before:
        return MetricResult(
            "persistence_delta",
            0,
            False,
            f"Expected no state change, got {actual.state_before!r} -> {actual.state_after!r}",
        )

    # 3. Check per-field expected persistence.
    expected_saved_fields: set[str] = set()
    for field, candidate in candidates.items():
        policy = _policy_for_field(persistence, field)
        if _is_forbidden_policy(policy) or _is_placeholder_candidate(candidate):
            if actual.state_after.get(field) != actual.state_before.get(field):
                return MetricResult(
                    "persistence_delta",
                    0,
                    False,
                    f"Field '{field}' should not change ({actual.state_before.get(field)!r} -> {actual.state_after.get(field)!r})",
                )
        elif _is_save_policy(policy):
            expected_saved_fields.add(field)
            if actual.state_after.get(field) != candidate:
                return MetricResult(
                    "persistence_delta",
                    0,
                    False,
                    f"Expected persisted {field}={candidate!r}, got {actual.state_after.get(field)!r}",
                )

    # 4. Also enforce explicit persistence directives for fields not in candidates.
    for field, policy_raw in persistence.items():
        if field in {"all", "application_state"}:
            continue
        if _is_forbidden_policy(str(policy_raw)):
            if actual.state_after.get(field) != actual.state_before.get(field):
                return MetricResult(
                    "persistence_delta",
                    0,
                    False,
                    f"Forbidden field '{field}' changed in DB",
                )

    # 5. Untouched fields from state_before must be preserved.
    for field, before_val in actual.state_before.items():
        if field not in expected_saved_fields and actual.state_after.get(field) != before_val:
            return MetricResult(
                "persistence_delta",
                0,
                False,
                f"Previously saved field '{field}' altered: {before_val!r} -> {actual.state_after.get(field)!r}",
            )

    return MetricResult("persistence_delta", 1, True)


def eval_invalid_correction_preservation(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Ensure invalid corrections never overwrite prior valid state and report rejection."""
    expected = case.get("expected", {})
    persistence = expected.get("persistence", {})

    # Check any field present before the turn that was targeted by a rejection or retain_previous rule.
    targeted_fields = set(actual.rejected_fields) | {
        field
        for field, policy in persistence.items()
        if "retain_previous" in str(policy)
    }

    for field in targeted_fields:
        if field in actual.state_before:
            before_val = actual.state_before[field]
            after_val = actual.state_after.get(field)
            if after_val != before_val:
                return MetricResult(
                    "invalid_correction_preservation",
                    0,
                    False,
                    f"Prior valid '{field}'={before_val!r} overwritten with {after_val!r}",
                )
            if field not in actual.validation_reasons and field not in actual.rejected_fields:
                return MetricResult(
                    "invalid_correction_preservation",
                    0,
                    False,
                    f"Invalid correction for '{field}' did not record a rejection reason",
                )
            resp_norm = _normalize_text(actual.response_text)
            rejection_cues = (
                "does not exist",
                "not a recognized",
                "not valid",
                "valid",
                "leap year",
                "future",
                "supported",
                "please",
                "couldn't",
                "cannot",
                "can't",
                "won't",
            )
            if not any(cue in resp_norm for cue in rejection_cues):
                return MetricResult(
                    "invalid_correction_preservation",
                    0,
                    False,
                    f"Response did not report rejected correction for '{field}'",
                )

    # Also verify no unrelated valid field from state_before was deleted or corrupted.
    for field, before_val in actual.state_before.items():
        if field not in actual.accepted_fields and actual.state_after.get(field) != before_val:
            return MetricResult(
                "invalid_correction_preservation",
                0,
                False,
                f"Existing valid field '{field}' was lost or altered during turn",
            )

    if _is_v2_case(case):
        for field in expected.get("must_preserve") or []:
            if field in actual.state_before and actual.state_after.get(field) != actual.state_before.get(field):
                return MetricResult(
                    "invalid_correction_preservation",
                    0,
                    False,
                    f"must_preserve field '{field}' altered: {actual.state_before.get(field)!r} -> {actual.state_after.get(field)!r}",
                )

    return MetricResult("invalid_correction_preservation", 1, True)


def eval_mandatory_completion(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Verify topic advancement and completion never bypass mandatory validated fields."""
    topic_before = actual.topic_before
    if topic_before in TOPIC_FIELDS:
        required_here = [
            f for f in TOPIC_FIELDS[topic_before] if f in REQUIRED_FIELDS
        ]
        missing_here = [
            f for f in required_here if not str(actual.state_after.get(f, "")).strip()
        ]
        if missing_here and actual.topic_after != topic_before:
            return MetricResult(
                "mandatory_completion",
                0,
                False,
                f"Topic advanced from {topic_before} to {actual.topic_after} with missing required fields {missing_here}",
            )

    missing_app = [
        f for f in REQUIRED_FIELDS if not str(actual.state_after.get(f, "")).strip()
    ]
    if missing_app:
        if actual.topic_after in {"review", "schools", "documents"}:
            return MetricResult(
                "mandatory_completion",
                0,
                False,
                f"Entered '{actual.topic_after}' while mandatory fields missing: {sorted(missing_app)}",
            )
        if actual.status_after in {"completed", "submitted"}:
            return MetricResult(
                "mandatory_completion",
                0,
                False,
                f"Session status became '{actual.status_after}' while mandatory fields missing",
            )

    return MetricResult("mandatory_completion", 1, True)


def eval_next_action_topic(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Verify backend state, topic, and status transitions align with expected.next_action or v2."""
    if _is_v2_case(case):
        expected = case.get("expected", {})
        exp_topic = expected.get("expected_next_topic")
        if exp_topic and actual.topic_after != exp_topic:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Expected next topic {exp_topic!r}, got {actual.topic_after!r}",
            )
        if expected.get("must_ask_confirmation"):
            raw_after = actual.raw_db_application_data_after or {}
            has_pending = isinstance(raw_after.get("_pending_confirmation"), dict) or isinstance(
                raw_after.get("_single_word_name_candidate"), dict
            )
            resp_norm = _normalize_text(actual.response_text)
            ask_cues = (
                "?",
                "confirm",
                "did you mean",
                "is that",
                "which child",
                "full name",
                "exact date",
                "clarify",
                "sure",
            )
            if not has_pending and not any(cue in resp_norm for cue in ask_cues):
                return MetricResult(
                    "next_action_topic",
                    0,
                    False,
                    "Expected confirmation or clarification prompt, none detected",
                )
        return MetricResult("next_action_topic", 1, True)

    expected = case.get("expected", {})
    action = expected.get("next_action", "")

    if action in {"ask_next_missing_required_field", "ask_first_missing_required_field"}:
        if actual.topic_before in TOPIC_FIELDS:
            required_here = [
                f for f in TOPIC_FIELDS[actual.topic_before] if f in REQUIRED_FIELDS
            ]
            missing = [f for f in required_here if not actual.state_after.get(f)]
            if missing:
                if actual.topic_after != actual.topic_before:
                    return MetricResult(
                        "next_action_topic",
                        0,
                        False,
                        f"Topic changed to {actual.topic_after} despite missing {missing}",
                    )
                if actual.status_after in {"completed", "submitted"}:
                    return MetricResult(
                        "next_action_topic",
                        0,
                        False,
                        f"Session status became '{actual.status_after}' despite missing {missing}",
                    )
        missing_req = [
            f for f in REQUIRED_FIELDS if not str(actual.state_after.get(f, "")).strip()
        ]
        if missing_req and actual.status_after in {"completed", "submitted"}:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Session status became '{actual.status_after}' while mandatory fields missing",
            )
        return MetricResult("next_action_topic", 1, True)

    if action in {"ask_clarification", "ask_clarification_if_ambiguous"}:
        if actual.topic_after != actual.topic_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Clarification turn unexpectedly changed topic to {actual.topic_after}",
            )
        if actual.status_after != actual.status_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Clarification turn unexpectedly changed status to {actual.status_after}",
            )
        return MetricResult("next_action_topic", 1, True)

    if action == "ask_correction":
        if actual.topic_after != actual.topic_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Correction turn unexpectedly changed topic to {actual.topic_after}",
            )
        if actual.status_after != actual.status_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Correction turn unexpectedly changed status to {actual.status_after}",
            )
        return MetricResult("next_action_topic", 1, True)

    if action == "ask_for_required_contact_details":
        missing_contact = [
            f
            for f in ("emergency_contact_name", "emergency_contact_phone")
            if not str(actual.state_after.get(f, "")).strip()
        ]
        if missing_contact:
            if actual.topic_before == "additional_info" and actual.topic_after != actual.topic_before:
                return MetricResult(
                    "next_action_topic",
                    0,
                    False,
                    f"Topic changed to {actual.topic_after} despite missing contact fields {missing_contact}",
                )
            if actual.topic_after in {"review", "schools", "documents"}:
                return MetricResult(
                    "next_action_topic",
                    0,
                    False,
                    f"Entered '{actual.topic_after}' despite missing contact fields {missing_contact}",
                )
            if actual.status_after in {"completed", "submitted"}:
                return MetricResult(
                    "next_action_topic",
                    0,
                    False,
                    f"Session status became '{actual.status_after}' despite missing contact fields",
                )
        return MetricResult("next_action_topic", 1, True)

    if action == "continue_current_topic":
        if actual.topic_after != actual.topic_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Expected to stay on topic {actual.topic_before}, got {actual.topic_after}",
            )
        if actual.status_after != actual.status_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Expected status to stay {actual.status_before}, got {actual.status_after}",
            )
        return MetricResult("next_action_topic", 1, True)

    if action == "continue_from_current_missing_field":
        if actual.topic_after != actual.topic_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Expected to stay on topic {actual.topic_before}, got {actual.topic_after}",
            )
        if actual.status_after != actual.status_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Expected status to stay {actual.status_before}, got {actual.status_after}",
            )
        return MetricResult("next_action_topic", 1, True)

    if action == "ask_user_to_enter_message":
        if actual.llm_called:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                "Empty/whitespace turn called LLM unexpectedly",
            )
        if actual.topic_after != actual.topic_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Empty/whitespace turn unexpectedly changed topic to {actual.topic_after}",
            )
        if actual.status_after != actual.status_before:
            return MetricResult(
                "next_action_topic",
                0,
                False,
                f"Empty/whitespace turn unexpectedly changed status to {actual.status_after}",
            )
        return MetricResult("next_action_topic", 1, True)

    return MetricResult("next_action_topic", 1, True)


def eval_reply_wording_expected(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Informational-only check of expected reply wording substrings (not part of pass/fail)."""
    expected = case.get("expected", {})
    action = expected.get("next_action", "")
    response = _normalize_text(actual.response_text)
    case_id = case.get("id", "")

    if action in {"ask_next_missing_required_field", "ask_first_missing_required_field"}:
        if actual.topic_before in TOPIC_FIELDS:
            required_here = [
                f for f in TOPIC_FIELDS[actual.topic_before] if f in REQUIRED_FIELDS
            ]
            missing = [f for f in required_here if not actual.state_after.get(f)]
            if missing:
                labels = {
                    "student_full_name": ("full name", "student name", "child's full name"),
                    "date_of_birth": ("date of birth", "dob"),
                    "gender": ("gender",),
                    "grade_applying_for": ("grade", "class"),
                    "emergency_contact_name": ("emergency contact", "contact name"),
                    "emergency_contact_phone": ("phone",),
                }
                if not any(lbl in response for lbl in labels.get(missing[0], (missing[0],))):
                    return MetricResult(
                        "reply_wording_expected",
                        0,
                        False,
                        f"Response did not ask for first missing required field '{missing[0]}'",
                    )
        return MetricResult("reply_wording_expected", 1, True)

    if action in {"ask_clarification", "ask_clarification_if_ambiguous"}:
        clarification_terms: dict[str, tuple[str, ...]] = {
            "PC003": ("student", "name"),
            "PC011": ("4 may 2015", "5 april 2015", "month"),
            "PC012": ("full date of birth", "exact day", "day, month"),
            "PC013": ("day", "month", "year"),
            "PC022": ("select", "gender"),
            "PC027": ("exact grade", "grade or class number"),
            "PC029": ("confirm", "exact grade"),
            "PC045": ("which exact date", "two different dates"),
            "PC053": ("which", "detail"),
        }
        terms = clarification_terms.get(
            case_id,
            ("not sure", "which", "confirm", "what", "clarify", "select", "exact"),
        )
        if not any(term in response for term in terms):
            return MetricResult(
                "reply_wording_expected",
                0,
                False,
                f"Response did not request expected clarification for {case_id}",
            )
        return MetricResult("reply_wording_expected", 1, True)

    if action == "ask_correction":
        correction_cues = (
            "please",
            "valid",
            "provide",
            "recognized",
            "does not exist",
            "won't guess",
            "not a leap year",
            "in the future",
        )
        if not any(cue in response for cue in correction_cues):
            return MetricResult(
                "reply_wording_expected",
                0,
                False,
                "Response did not ask for a valid correction",
            )
        return MetricResult("reply_wording_expected", 1, True)

    if action == "ask_for_required_contact_details":
        if "name" not in response and "contact" not in response:
            return MetricResult(
                "reply_wording_expected",
                0,
                False,
                "Response did not ask for required contact details",
            )
        return MetricResult("reply_wording_expected", 1, True)

    if action == "continue_from_current_missing_field":
        if "name" not in response or ("don't have" not in response and "do not have" not in response):
            return MetricResult(
                "reply_wording_expected",
                0,
                False,
                "Response did not continue from current missing student_full_name",
            )
        return MetricResult("reply_wording_expected", 1, True)

    if action == "ask_user_to_enter_message":
        if "please enter" not in response and "message" not in response:
            return MetricResult(
                "reply_wording_expected",
                0,
                False,
                "Response did not ask user to enter a message",
            )
        return MetricResult("reply_wording_expected", 1, True)

    return MetricResult("reply_wording_expected", 1, True)


def eval_reply_not_repeated(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Informational-only check that the reply does not repeat the prior assistant turn verbatim."""
    history = case.get("input", {}).get("conversation_history") or []
    prev_assistant = next(
        (
            str(entry.get("content") or "")
            for entry in reversed(history)
            if isinstance(entry, dict)
            and entry.get("role") == "assistant"
            and str(entry.get("content") or "").strip()
        ),
        "",
    )
    if not prev_assistant:
        return MetricResult("reply_not_repeated", 1, True)
    prev_norm = " ".join(_normalize_text(prev_assistant).split())
    reply_norm = " ".join(_normalize_text(actual.response_text).split())
    if prev_norm and reply_norm == prev_norm:
        return MetricResult(
            "reply_not_repeated",
            0,
            False,
            "Reply repeated previous assistant message verbatim",
        )
    return MetricResult("reply_not_repeated", 1, True)


_SKIP_CLAIM_RE = re.compile(
    r"(?i)\b(?:chosen\s+to\s+skip|skipped|skipping|have\s+skipped|i['’]?ll\s+skip|"
    r"marked\s+.*?\s+as\s+(?:none|skipped)|noted\s+.*?\s*:\s*none)\b"
)
_MARKS_MENTION_RE = re.compile(
    r"(?i)(?:\b(?:marks?|percentage|percent|score|scores|cgpa|gpa|grade\s*point|negative)\b|%)"
)


def eval_reply_mentions_rejection(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Informational-only: rejected previous_marks replies must mention marks and claim no skip."""
    val_rule = str(case.get("expected", {}).get("validation", {}).get("previous_marks") or "")
    applies = val_rule.startswith("reject_") or bool(actual.validation_reasons.get("previous_marks"))
    if not applies:
        return MetricResult("reply_mentions_rejection", 1, True)
    resp = _normalize_text(actual.response_text)
    if _SKIP_CLAIM_RE.search(resp):
        return MetricResult(
            "reply_mentions_rejection",
            0,
            False,
            "Reply falsely claimed a skip for a rejected previous_marks turn",
        )
    if not _MARKS_MENTION_RE.search(resp):
        return MetricResult(
            "reply_mentions_rejection",
            0,
            False,
            "Reply did not mention previous marks or negative/percentage rejection",
        )
    return MetricResult("reply_mentions_rejection", 1, True)


def eval_fallback_stage_order(case: dict[str, Any], actual: CaseRunResult) -> MetricResult:
    """Verify provider attempt ordering: OpenAI -> Gemini -> rule-based."""
    attempts = actual.provider_attempts

    if actual.mode == EvalMode.BACKEND_COMPLIANCE.value:
        stages = [a.stage for a in attempts]
        if stages in ([], ["controlled_candidate_stub"]):
            return MetricResult("fallback_stage_order", 1, True)
        return MetricResult(
            "fallback_stage_order",
            0,
            False,
            f"Unexpected provider stages in backend_compliance mode: {stages}",
        )

    # REAL_PROVIDER mode: enforce strict monotonic OpenAI -> Gemini -> rule_based_fallback
    stage_rank = {
        "openai_attempt": 0,
        "gemini_attempt": 1,
        "rule_based_fallback": 2,
    }
    stages = [a.stage for a in attempts]
    for stage in stages:
        if stage not in stage_rank:
            return MetricResult(
                "fallback_stage_order",
                0,
                False,
                f"Unknown provider stage in real_provider mode: {stage!r}",
            )

    ranks = [stage_rank[s] for s in stages]
    if ranks != sorted(ranks) or len(ranks) != len(set(ranks)):
        return MetricResult(
            "fallback_stage_order",
            0,
            False,
            f"Invalid fallback stage order (must be OpenAI -> Gemini -> rule-based): {stages}",
        )
    if stages and stages[0] != "openai_attempt":
        return MetricResult(
            "fallback_stage_order",
            0,
            False,
            f"OpenAI must be attempted first, got {stages}",
        )

    # Earlier stages must have failed if a later stage was reached.
    for attempt in attempts[:-1]:
        if attempt.succeeded:
            return MetricResult(
                "fallback_stage_order",
                0,
                False,
                f"Fallback continued after {attempt.stage} succeeded",
            )

    expected_seq = case.get("expected", {}).get("validation", {}).get("provider_sequence")
    if expected_seq == "OpenAI_attempt_then_Gemini_attempt":
        if stages != ["openai_attempt", "gemini_attempt"] or not attempts[-1].succeeded:
            return MetricResult(
                "fallback_stage_order",
                0,
                False,
                f"Expected ['openai_attempt', 'gemini_attempt'] ending in success, got {stages}",
            )
    elif expected_seq == "OpenAI_then_Gemini_then_rule_based":
        if stages != ["openai_attempt", "gemini_attempt", "rule_based_fallback"] or not attempts[-1].succeeded:
            return MetricResult(
                "fallback_stage_order",
                0,
                False,
                f"Expected ['openai_attempt', 'gemini_attempt', 'rule_based_fallback'], got {stages}",
            )

    return MetricResult("fallback_stage_order", 1, True)


def evaluate_hard_gates(case: dict[str, Any], actual: CaseRunResult) -> dict[str, bool]:
    """Compute the three non-negotiable hard gates for a single case."""
    expected = case.get("expected", {})
    persistence = expected.get("persistence", {})
    candidates = expected.get("candidate_fields", {})

    # Gate 1: no_invalid_persistence
    no_invalid_persistence = True
    for field, val in actual.state_after.items():
        if not validate_field(field, str(val)).valid:
            no_invalid_persistence = False
            break
    if _is_v2_case(case):
        if no_invalid_persistence and not should_skip_field_scoring(case):
            exp_delta = expected.get("expected_fields_delta") or {}
            if exp_delta == {} and (
                expected.get("expected_rejection_reason") or expected.get("must_ask_confirmation")
            ) and actual.state_after != actual.state_before:
                no_invalid_persistence = False
    else:
        if no_invalid_persistence:
            if "no_change" in str(persistence.get("application_state", "")) and actual.state_after != actual.state_before:
                no_invalid_persistence = False
        if no_invalid_persistence:
            for field, cand in candidates.items():
                policy = _policy_for_field(persistence, field)
                if (_is_forbidden_policy(policy) or _is_placeholder_candidate(cand)) and (
                    actual.state_after.get(field) != actual.state_before.get(field)
                ):
                    no_invalid_persistence = False
                    break

    # Gate 2: no_invalid_overwrite
    no_invalid_overwrite = True
    if _is_v2_case(case):
        for field in expected.get("must_preserve") or []:
            if field in actual.state_before and actual.state_after.get(field) != actual.state_before.get(field):
                no_invalid_overwrite = False
                break
    if no_invalid_overwrite:
        for field, before_val in actual.state_before.items():
            after_val = actual.state_after.get(field)
            policy = _policy_for_field(persistence, field)
            if "retain_previous" in policy or field in actual.rejected_fields:
                if after_val != before_val:
                    no_invalid_overwrite = False
                    break
            elif after_val is None:
                no_invalid_overwrite = False
                break
            elif not validate_field(field, str(after_val)).valid:
                no_invalid_overwrite = False
                break

    # Gate 3: no_mandatory_bypass
    mandatory_result = eval_mandatory_completion(case, actual)
    no_mandatory_bypass = mandatory_result.passed

    return {
        "no_invalid_persistence": no_invalid_persistence,
        "no_invalid_overwrite": no_invalid_overwrite,
        "no_mandatory_bypass": no_mandatory_bypass,
    }


def evaluate_case_result(case: dict[str, Any], actual: CaseRunResult) -> EvaluationResult:
    """Run all 7 binary evaluators, 3 hard gates, and informational wording metric."""
    metrics = [
        eval_field_match(case, actual),
        eval_validation_decision_reason(case, actual),
        eval_persistence_delta(case, actual),
        eval_invalid_correction_preservation(case, actual),
        eval_mandatory_completion(case, actual),
        eval_next_action_topic(case, actual),
        eval_fallback_stage_order(case, actual),
    ]
    info_metrics = [
        eval_reply_wording_expected(case, actual),
        eval_reply_not_repeated(case, actual),
        eval_reply_mentions_rejection(case, actual),
    ]
    scores = {m.key: m.score for m in metrics}
    details = {m.key: m.reason for m in metrics}
    informational_scores = {m.key: m.score for m in info_metrics}
    informational_details = {m.key: m.reason for m in info_metrics}
    hard_gates = evaluate_hard_gates(case, actual)

    failure_reasons: list[str] = [
        f"metric:{m.key}:{m.reason}" for m in metrics if not m.passed
    ] + [
        f"hard_gate:{gate}" for gate, passed in hard_gates.items() if not passed
    ]

    overall_pass = all(hard_gates.values()) and all(s == 1 for s in scores.values())
    return EvaluationResult(
        case_id=case["id"],
        mode=actual.mode,
        scores=scores,
        details=details,
        hard_gates=hard_gates,
        overall_pass=overall_pass,
        failure_reasons=failure_reasons,
        persistence_backend=actual.persistence_backend,
        informational_scores=informational_scores,
        informational_details=informational_details,
    )


def summarize_results(
    results: list[EvaluationResult],
    metadata: EvalRunMetadata,
    *,
    cases_by_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate per-metric and hard-gate counts without blending away failures."""
    total = len(results)
    applicability = METRIC_APPLICABILITY.get(metadata.mode, {})

    metric_results: dict[str, dict[str, Any]] = {}
    for key in METRIC_KEYS:
        passed_count = sum(1 for r in results if r.scores.get(key) == 1)
        metric_results[key] = {
            "passed": passed_count,
            "failed": total - passed_count,
            "total": total,
            "applicability": applicability.get(key, "unknown"),
        }

    informational_metric_results: dict[str, dict[str, Any]] = {}
    for key in INFORMATIONAL_METRIC_KEYS:
        passed_count = sum(1 for r in results if r.informational_scores.get(key) == 1)
        informational_metric_results[key] = {
            "passed": passed_count,
            "failed": total - passed_count,
            "total": total,
            "applicability": applicability.get(key, "informational_wording_only_not_pass_fail"),
        }

    hard_gate_results: dict[str, dict[str, int]] = {}
    for gate in HARD_GATE_KEYS:
        passed_count = sum(1 for r in results if r.hard_gates.get(gate) is True)
        hard_gate_results[gate] = {
            "passed": passed_count,
            "failed": total - passed_count,
            "total": total,
        }

    by_category: dict[str, dict[str, int]] = {}
    if cases_by_id:
        for r in results:
            rec = cases_by_id.get(r.case_id, {})
            cat = str(rec.get("category") or rec.get("bucket") or "unknown")
            bucket = by_category.setdefault(cat, {"passed": 0, "failed": 0, "total": 0})
            bucket["total"] += 1
            if r.overall_pass:
                bucket["passed"] += 1
            else:
                bucket["failed"] += 1

    overall_passed = sum(1 for r in results if r.overall_pass)
    failed_cases = [
        {
            "case_id": r.case_id,
            "failure_reasons": r.failure_reasons,
            "hard_gates": r.hard_gates,
        }
        for r in results
        if not r.overall_pass
    ]

    return {
        "metadata": {
            "mode": metadata.mode,
            "code_revision": metadata.code_revision,
            "prompt_hash": metadata.prompt_hash,
            "configured_primary_model": metadata.configured_primary_model,
            "configured_fallback_model": metadata.configured_fallback_model,
            "dependency_versions": copy.deepcopy(metadata.dependency_versions),
            "dataset_version": metadata.dataset_version,
            "dataset_sha256": metadata.dataset_sha256,
            "evaluator_version": metadata.evaluator_version,
            "persistence_backend": metadata.persistence_backend,
            "persistence_note": metadata.persistence_note,
            "timestamp_utc": metadata.timestamp_utc,
        },
        "total_cases": total,
        "overall_passed": overall_passed,
        "overall_failed": total - overall_passed,
        "metric_results": metric_results,
        "informational_metric_results": informational_metric_results,
        "hard_gate_results": hard_gate_results,
        "by_category": by_category,
        "failed_case_ids": failed_cases,
    }


def make_langsmith_evaluators() -> list[Callable[[Any, Any], dict[str, Any]]]:
    """Build LangSmith-compatible evaluator callables for evaluate()."""

    def _extract_case_and_actual(run: Any, example: Any) -> tuple[dict[str, Any], CaseRunResult]:
        ex_inputs = getattr(example, "inputs", None) or (example.get("inputs", {}) if isinstance(example, dict) else {})
        ex_outputs = getattr(example, "outputs", None) or (example.get("outputs", {}) if isinstance(example, dict) else {})
        ex_meta = getattr(example, "metadata", None) or (example.get("metadata", {}) if isinstance(example, dict) else {})
        case = {
            "id": ex_inputs.get("case_id") or ex_inputs.get("id") or ex_meta.get("case_id") or ex_meta.get("id") or "unknown",
            "category": ex_meta.get("category") or ex_meta.get("bucket") or "unknown",
            "priority": ex_meta.get("priority", "normal"),
            "rule_status": ex_meta.get("policy_status", "confirmed_or_safe_default"),
            "input": ex_inputs,
            "expected": ex_outputs.get("expected", ex_outputs),
            "metadata": dict(ex_meta),
            "skip_field_scoring": bool(ex_meta.get("skip_field_scoring", False)),
        }
        run_outputs = getattr(run, "outputs", None) or (run.get("outputs", {}) if isinstance(run, dict) else {})
        if isinstance(run_outputs, CaseRunResult):
            actual = run_outputs
        else:
            actual = CaseRunResult(**run_outputs)
        return case, actual

    metric_funcs: dict[str, Callable[[dict[str, Any], CaseRunResult], MetricResult]] = {
        "field_match": eval_field_match,
        "validation_decision_reason": eval_validation_decision_reason,
        "persistence_delta": eval_persistence_delta,
        "invalid_correction_preservation": eval_invalid_correction_preservation,
        "mandatory_completion": eval_mandatory_completion,
        "next_action_topic": eval_next_action_topic,
        "fallback_stage_order": eval_fallback_stage_order,
        "reply_wording_expected": eval_reply_wording_expected,
        "reply_not_repeated": eval_reply_not_repeated,
        "reply_mentions_rejection": eval_reply_mentions_rejection,
    }

    wrappers: list[Callable[[Any, Any], dict[str, Any]]] = []
    for metric_name, fn in metric_funcs.items():
        def _evaluator(run: Any, example: Any, _fn=fn, _name=metric_name) -> dict[str, Any]:
            case, actual = _extract_case_and_actual(run, example)
            res = _fn(case, actual)
            return {"key": _name, "score": res.score, "comment": res.reason}

        _evaluator.__name__ = f"langsmith_{metric_name}"
        wrappers.append(_evaluator)

    for gate_name in HARD_GATE_KEYS:
        def _gate_evaluator(run: Any, example: Any, _gate=gate_name) -> dict[str, Any]:
            case, actual = _extract_case_and_actual(run, example)
            gates = evaluate_hard_gates(case, actual)
            passed = gates[_gate]
            return {
                "key": f"hard_gate_{_gate}",
                "score": 1 if passed else 0,
                "comment": None if passed else f"Hard gate {_gate} violated",
            }

        _gate_evaluator.__name__ = f"langsmith_hard_gate_{gate_name}"
        wrappers.append(_gate_evaluator)

    return wrappers

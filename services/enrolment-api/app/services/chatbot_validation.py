"""Deterministic validation for untrusted parent-chatbot extraction results.

This module deliberately contains no LLM calls or database access so the same
rules are applied to model output, regex extraction, and tests.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone


CHATBOT_FIELDS = frozenset({
    "student_full_name", "date_of_birth", "gender", "nationality",
    "grade_applying_for", "previous_school_name", "previous_board",
    "previous_marks", "emergency_contact_name", "emergency_contact_phone",
    "medical_conditions", "special_needs",
})

VALID_GENDERS = {"male": "Male", "female": "Female", "other": "Other"}
VALID_GRADES = {
    "nursery": "Nursery", "lkg": "LKG", "ukg": "UKG",
    **{f"grade {n}": f"Grade {n}" for n in range(1, 13)},
}
GRADE_ALIASES = {
    "pre-nursery": "Nursery", "prenursery": "Nursery",
    "lower kg": "LKG", "lower kindergarten": "LKG",
    "upper kg": "UKG", "upper kindergarten": "UKG",
}
BOARD_ALIASES = {
    "cbse": "CBSE", "icse": "ICSE", "isc": "ICSE",
    "matriculation": "Matriculation", "matric": "Matriculation",
    "state board": "State Board", "state": "State Board",
    "international": "International", "ib": "International",
    "igcse": "International", "cambridge": "International",
}


@dataclass(frozen=True)
class FieldValidation:
    value: str | None
    reason: str | None = None

    @property
    def valid(self) -> bool:
        return self.value is not None


def _normalize_name(text: str) -> str:
    """Collapse internal whitespace and title-case name tokens."""
    return re.sub(r"\s+", " ", text).strip().title()


def _name_key(value: object) -> str:
    """Case- and whitespace-insensitive comparison key for names."""
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _parse_date(value: str) -> tuple[date | None, str | None]:
    """Parse unambiguous date forms; numeric day/month ambiguity is rejected."""
    raw = re.sub(r"(?i)(\d)(st|nd|rd|th)\b", r"\1", value.strip())
    iso = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
    numeric = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", raw)
    formats = ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y")
    parsed: date | None = None
    if iso:
        try:
            parsed = date(int(iso[1]), int(iso[2]), int(iso[3]))
        except ValueError:
            return None, "invalid_calendar_date"
    elif numeric:
        first, second, year = map(int, numeric.groups())
        if first <= 12 and second <= 12 and first != second:
            return None, "ambiguous_day_month_order"
        # Dataset and current Indian-facing UX use day/month/year. If the
        # first component exceeds 12, the ordering is unambiguous.
        day_num, month_num = (first, second) if first > 12 else (second, first)
        try:
            parsed = date(year, month_num, day_num)
        except ValueError:
            return None, "invalid_calendar_date"
    else:
        normalized = re.sub(r"[,]+", " ", raw)
        normalized = re.sub(r"\s+", " ", normalized)
        for fmt in formats:
            try:
                parsed = datetime.strptime(normalized, fmt).date()
                break
            except ValueError:
                continue
        if parsed is None:
            return None, "incomplete_or_unrecognized_date"
    if parsed > datetime.now(timezone.utc).date():
        return None, "future_date"
    # The previously implemented two-year minimum is intentionally omitted:
    # the supplied guide marks that admission rule as awaiting product approval.
    return parsed, None


def has_ambiguous_numeric_date(raw_input: str) -> bool:
    for match in re.finditer(r"(?<!\d)(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})(?!\d)", raw_input):
        first, second = int(match[1]), int(match[2])
        if first <= 12 and second <= 12 and first != second:
            return True
    return False


def date_of_birth_issue_from_message(raw_input: str) -> str | None:
    """Catch age-only, ambiguous, or incomplete DOB statements an LLM may normalize away."""
    if re.search(r"(?i)\b(?:sometime|some time)\s+in\s+[a-z]+\s+\d{4}\b", raw_input):
        return "incomplete_date"
    if has_ambiguous_numeric_date(raw_input):
        return "ambiguous_day_month_order"
    age_number = (
        r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
        r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
        r"eighteen|nineteen|twenty)"
    )
    explicit_date_patterns = (
        r"(?<!\d)\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)",
        r"(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{4}(?!\d)",
        r"(?i)\b\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}\b",
        r"(?i)\b[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4}\b",
    )
    has_explicit_date = False
    for pattern in explicit_date_patterns:
        for match in re.finditer(pattern, raw_input):
            parsed, reason = _parse_date(match.group())
            if parsed is not None and reason is None:
                has_explicit_date = True
                break
        if has_explicit_date:
            break
    age_patterns = (
        rf"(?i)\b(?:about|around|approximately|roughly)\s+{age_number}\s*(?:years?|yrs?)(?:\s+old)?\b",
        rf"(?i)\b{age_number}[ -]years?[ -]old\b",
        rf"(?i)\b(?:age(?:d)?\s*){age_number}\b",
        rf"(?i)\b(?:he|she|they|my\s+(?:son|daughter|child)|the\s+child)\s+(?:is|turns|has\s+turned)\s+{age_number}\s*(?:years?|yrs?)(?:\s+old)?\b",
        rf"(?i)\b(?:he|she|they|my\s+(?:son|daughter|child)|the\s+child)\s+(?:is|turns|has\s+turned)\s+{age_number}\b",
    )
    if not has_explicit_date and any(re.search(pattern, raw_input) for pattern in age_patterns):
        return "approximate_age_is_not_a_date"
    return None


def has_conflicting_date_mentions(raw_input: str) -> bool:
    candidates: list[date] = []
    patterns = (
        r"(?<!\d)\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)",
        r"(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{4}(?!\d)",
        r"(?i)\b\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}\b",
        r"(?i)\b[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4}\b",
    )
    matches = [m for pattern in patterns for m in re.finditer(pattern, raw_input)]
    for match in sorted(matches, key=lambda m: m.start()):
        parsed, reason = _parse_date(match.group())
        if parsed and not reason:
            candidates.append(parsed)
    unique = set(candidates)
    return len(unique) > 1


def grade_input_issue_from_message(raw_input: str) -> str | None:
    if re.search(r"(?i)\bnext class\b", raw_input):
        return "grade_needs_current_class_context"
    if re.search(r"(?i)\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)[ -]?ish\b", raw_input):
        return "uncertain_grade_phrase"
    return None


def validate_field(key: str, value: object, *, raw_input: str = "") -> FieldValidation:
    """Return a normalized value only when it passes deterministic checks."""
    if key not in CHATBOT_FIELDS:
        return FieldValidation(None, "unknown_field")
    if value is None:
        return FieldValidation(None, "empty_value")
    text = str(value).strip()
    if not text:
        return FieldValidation(None, "empty_value")

    if key == "gender":
        normalized = VALID_GENDERS.get(text.casefold())
        if not normalized:
            return FieldValidation(None, "unsupported_gender")
        # Relationship words are not treated as an explicit gender answer.
        explicit = re.search(r"(?i)(?<![a-z])(male|female|other)(?![a-z])", raw_input)
        if raw_input and not explicit:
            return FieldValidation(None, "gender_inference_requires_confirmation")
        return FieldValidation(normalized)

    if key == "grade_applying_for":
        normalized_text = re.sub(r"\s+", " ", text).strip().casefold().rstrip(".")
        normalized_text = re.sub(r"^(?:class|std\.?|standard)\s*", "grade ", normalized_text)
        normalized_text = GRADE_ALIASES.get(normalized_text, normalized_text)
        if normalized_text.isdigit():
            normalized_text = f"grade {int(normalized_text)}"
        result = VALID_GRADES.get(normalized_text)
        return FieldValidation(result, None if result else "unsupported_grade")

    if key == "date_of_birth":
        parsed, reason = _parse_date(text)
        return FieldValidation(parsed.isoformat() if parsed else None, reason)

    if key == "emergency_contact_name" and text.casefold() in {
        "mother", "mom", "father", "dad", "parent", "guardian", "uncle", "aunt", "grandparent",
    }:
        return FieldValidation(None, "contact_name_missing")

    if key == "emergency_contact_phone":
        cleaned = re.sub(r"[\s()\-]", "", text)
        if not re.fullmatch(r"\+?\d+", cleaned):
            return FieldValidation(None, "invalid_phone_characters")
        digits = cleaned.lstrip("+")
        if cleaned.startswith("+"):
            if not 7 <= len(digits) <= 15:
                return FieldValidation(None, "invalid_phone_length")
            return FieldValidation(f"+{digits}")
        if len(digits) == 10:
            return FieldValidation(digits)
        if len(digits) == 12 and digits.startswith("91"):
            return FieldValidation(f"+91{digits[2:]}")
        if len(digits) == 11 and digits.startswith("0"):
            return FieldValidation(digits[1:])
        return FieldValidation(None, "invalid_phone_length")

    # Existing board aliases are retained, but the current free-text policy is
    # not narrowed while the dataset marks the board allow-list unconfirmed.
    if key == "previous_board":
        board = text.casefold().removesuffix(" board").strip()
        return FieldValidation(BOARD_ALIASES.get(board, text))
    if key == "nationality":
        return FieldValidation(text.title())
    if key in {"student_full_name", "emergency_contact_name"}:
        return FieldValidation(_normalize_name(text))
    if key == "previous_marks":
        return FieldValidation(text)
    # School names and sensitive free-text answers have no approved
    # character/range restrictions; reject only empty values.
    return FieldValidation(text)


def validate_field_candidates(
    candidates: dict[str, object], *, raw_input: str = ""
) -> tuple[dict[str, str], dict[str, str]]:
    """Split untrusted extraction into accepted normalized values and rejects."""
    accepted: dict[str, str] = {}
    rejected: dict[str, str] = {}
    for key, value in candidates.items():
        result = validate_field(key, value, raw_input=raw_input)
        if result.valid:
            accepted[key] = result.value  # type: ignore[assignment]
        else:
            rejected[key] = result.reason or "invalid_value"
    return accepted, rejected


def merge_validated_fields(
    current: dict[str, object], candidates: dict[str, object], *, raw_input: str = "",
    allow_bare_name: bool = False,
) -> tuple[dict[str, object], dict[str, tuple[str, str]]]:
    """Apply only valid candidates, retaining existing values on rejection."""
    updated = dict(current)
    # Treat previously stored state as untrusted too; discard invalid known
    # field values before considering the new turn's candidates.
    for key in CHATBOT_FIELDS:
        if key not in updated:
            continue
        existing = validate_field(key, updated[key])
        if existing.valid:
            updated[key] = existing.value
        else:
            updated.pop(key, None)
    rejected: dict[str, tuple[str, str]] = {}
    date_issue = date_of_birth_issue_from_message(raw_input)
    conflicting_dates = has_conflicting_date_mentions(raw_input)
    for key, value in candidates.items():
        if value is None or value == "":
            continue
        if re.search(r"(?i)\bsame as before\b", raw_input):
            rejected[key] = (str(value), "ambiguous_referent")
            continue
        if key == "student_full_name":
            if re.search(r"(?i)\b(?:both need admission|and my (?:son|daughter|child))\b", raw_input):
                rejected[key] = (str(value), "ambiguous_student_referent")
                continue
            existing_name = updated.get("student_full_name")
            if existing_name and _name_key(value) == _name_key(existing_name):
                # Redundant re-extraction of the already-stored name must not
                # trigger a name conflict or block other valid fields.
                continue
            has_parent_intro = bool(re.search(
                r"(?i)\b(?:my\s+name\s+is|i\s+am|i['’]m|this\s+is)\b",
                raw_input,
            ))
            has_child_referent = bool(re.search(
                r"(?i)\b(?:my\s+(?:child|son|daughter|kid)|(?:the|this)\s+(?:child|student)|(?:child|student|son|daughter|his|her)(?:['’]s)?\s+name\s+is)\b",
                raw_input,
            ))
            if has_parent_intro and not has_child_referent:
                rejected[key] = (str(value), "parent_name_not_student_name")
                continue
            is_bare_name = bool(re.fullmatch(r"[\w.'’\-]+(?:\s+[\w.'’\-]+){0,3}[.!]?", raw_input.strip()))
            # Name-introduction or correction phrases carry an explicit field
            # relation; do not mistake them for context-dependent bare names.
            has_explicit_name_phrase = bool(re.search(
                r"(?i)\b(?:it['’]?s|its|(?:child|student|son|daughter|his|her|full)?\s*name\s+(?:is|to)|(?:change|update|correct|fix|set|edit)\s+(?:the\s+|student['’]?s?\s+|child['’]?s?\s+)?(?:full\s+)?name\s+(?:to|is)|(?:called|named))\b",
                raw_input,
            ))
            is_bare_name = is_bare_name and not has_explicit_name_phrase
            if is_bare_name and not allow_bare_name:
                rejected[key] = (str(value), "ambiguous_student_name")
                continue
        if key == "grade_applying_for":
            grade_issue = grade_input_issue_from_message(raw_input)
            if grade_issue:
                rejected[key] = (str(value), grade_issue)
                continue
        if key == "date_of_birth" and (date_issue or conflicting_dates):
            rejected[key] = (str(value), "conflicting_date_mentions" if conflicting_dates else date_issue or "invalid_date")
            continue
        result = validate_field(key, value, raw_input=raw_input)
        if result.valid:
            updated[key] = result.value
        else:
            rejected[key] = (str(value), result.reason or "invalid_value")
    return updated, rejected


def required_fields_complete(fields: dict[str, object], required: set[str]) -> bool:
    """Completion is based only on non-empty, already validated state."""
    return all(bool(str(fields.get(key, "")).strip()) for key in required)


APPLICATION_REQUIRED_FIELDS = frozenset({
    "student_full_name", "date_of_birth", "gender", "grade_applying_for",
    "emergency_contact_name", "emergency_contact_phone",
})


def validate_application_form(
    form_data: dict[str, object], *, require_required: bool = False
) -> tuple[dict[str, object], dict[str, str]]:
    """Validate and normalize chatbot application data at persistence boundaries."""
    normalized = dict(form_data or {})
    errors: dict[str, str] = {}
    for key in CHATBOT_FIELDS:
        if key not in normalized:
            continue
        if normalized[key] is None or (isinstance(normalized[key], str) and not normalized[key].strip()):
            normalized[key] = None
            continue
        result = validate_field(key, normalized[key])
        if result.valid:
            normalized[key] = result.value
        else:
            errors[key] = result.reason or "invalid_value"
    if require_required:
        for key in APPLICATION_REQUIRED_FIELDS:
            if not normalized.get(key):
                errors.setdefault(key, "required")
    return normalized, errors


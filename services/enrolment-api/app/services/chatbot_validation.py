"""Deterministic validation for untrusted parent-chatbot extraction results.

This module deliberately contains no LLM calls or database access so the same
rules are applied to model output, regex extraction, and tests.
"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import phonenumbers
from phonenumbers import (
    Leniency,
    NumberParseException,
    PhoneNumberFormat,
    PhoneNumberMatcher,
    ValidationResult,
)
from phonenumbers.phonemetadata import PhoneMetadata

from app.config import get_settings


CHATBOT_FIELDS = frozenset({
    "student_full_name", "date_of_birth", "gender", "nationality",
    "grade_applying_for", "previous_school_name", "previous_board",
    "previous_marks", "emergency_contact_name", "emergency_contact_phone",
    "medical_conditions", "special_needs",
})

VALID_GENDERS = {
    "male": "Male",
    "female": "Female",
    "other": "Other",
    "non-binary": "Non-binary",
    "nonbinary": "Non-binary",
    "non binary": "Non-binary",
    "prefer not to say": "Prefer not to say",
    "transgender": "Transgender",
    "trans": "Transgender",
    "genderfluid": "Genderfluid",
    "gender fluid": "Genderfluid",
    "genderqueer": "Genderqueer",
    "agender": "Agender",
    "intersex": "Intersex",
    "third gender": "Third gender",
}
GENDER_ALIASES = {"boy": "Male", "girl": "Female"}
_GENDER_CONTENT_WORDS = frozenset({
    "gender", "sex", "male", "female", "other", "boy", "girl",
    "son", "daughter", "he", "she", "him", "her", "his",
    "man", "woman", "ladka", "ladki", "beta", "beti",
    "mixed", "nonbinary", "trans", "transgender",
    "genderfluid", "genderqueer", "agender", "intersex",
})
_GENDER_CONTENT_PHRASES = (
    "non-binary",
    "non binary",
    "prefer not to say",
    "third gender",
    "gender fluid",
)
_DISALLOWED_CUSTOM_GENDERS = frozenset({
    "mixed", "unknown", "none", "skip", "n/a", "na", "invalid", "test",
})
_NEGATED_GENDER_RE = re.compile(
    r"(?i)(?<![a-z])(?:not|no|isn['’]t|is\s+not|ain['’]t|aren['’]t|are\s+not|wasn['’]t|was\s+not|never)"
    r"\s+(?:a\s+|an\s+|the\s+)?(?:male|female|other|boy|girl)(?![a-z])"
)
VALID_GRADES = {
    "nursery": "Nursery", "lkg": "LKG", "ukg": "UKG",
    **{f"grade {n}": f"Grade {n}" for n in range(1, 13)},
}
GRADE_ALIASES = {
    "pre-nursery": "Nursery", "prenursery": "Nursery",
    "lower kg": "LKG", "lower kindergarten": "LKG",
    "upper kg": "UKG", "upper kindergarten": "UKG",
}
_GRADE_ORDINAL_TO_NUM = {
    f"{n}{'st' if n == 1 else 'nd' if n == 2 else 'rd' if n == 3 else 'th'}": n
    for n in range(1, 13)
}
_GRADE_WORD_TO_NUM = {
    "one": 1, "first": 1,
    "two": 2, "second": 2,
    "three": 3, "third": 3,
    "four": 4, "fourth": 4,
    "five": 5, "fifth": 5,
    "six": 6, "sixth": 6,
    "seven": 7, "seventh": 7,
    "eight": 8, "eighth": 8,
    "nine": 9, "ninth": 9,
    "ten": 10, "tenth": 10,
    "eleven": 11, "eleventh": 11,
    "twelve": 12, "twelfth": 12,
}
_GRADE_ROMAN_TO_NUM = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6,
    "vii": 7, "viii": 8, "ix": 9, "x": 10, "xi": 11, "xii": 12,
}
_AGE_GRADE_RE = re.compile(r"(?i)\b(?:age(?:d)?|years?|yrs?|old)\b")
DECLINE_MARKERS = frozenset({"none", "skip"})
_BARE_NUMERIC_RE = re.compile(
    r"(?i)^(?:"
    r"[+-]?\s*\d+(?:\.\d+)?\s*(?:%|percent\b|per\s+cent\b)?"
    r"|(?:minus|negative)\s+\d+(?:\.\d+)?\s*(?:%|percent\b|per\s+cent\b)?"
    r")$"
)


def is_decline_marker(value: object) -> bool:
    """Return True when value is a decline marker ('none' or 'skip', any case)."""
    if value is None:
        return False
    cleaned = str(value).strip().rstrip(".!?").strip().casefold()
    return cleaned in DECLINE_MARKERS


def is_bare_numeric_value(value: object) -> bool:
    """Return True when value is solely a signed/unsigned number (optionally with %/percent)."""
    if value is None:
        return False
    cleaned = str(value).strip().rstrip(".!?").strip()
    return bool(cleaned and _BARE_NUMERIC_RE.fullmatch(cleaned))


def normalize_grade_value(value: object) -> str | None:
    """Normalize grade strings (digits, ordinals, number words, Roman numerals, KG aliases)."""
    if value is None:
        return None
    cleaned = re.sub(r"\s+", " ", str(value)).strip().casefold().rstrip(".")
    if not cleaned or _AGE_GRADE_RE.search(cleaned):
        return None
    if cleaned in VALID_GRADES:
        return VALID_GRADES[cleaned]
    if cleaned in GRADE_ALIASES:
        return GRADE_ALIASES[cleaned]

    core = re.sub(r"^(?:grade|class|std\.?|standard)(?:\s+|(?=\d))", "", cleaned)
    core = re.sub(r"\s+(?:grade|class|std\.?|standard)$", "", core).strip()
    if not core:
        return None
    if core in VALID_GRADES:
        return VALID_GRADES[core]
    if core in GRADE_ALIASES:
        return GRADE_ALIASES[core]

    num: int | None = None
    if core.isdigit():
        num = int(core)
    elif core in _GRADE_ORDINAL_TO_NUM:
        num = _GRADE_ORDINAL_TO_NUM[core]
    elif core in _GRADE_WORD_TO_NUM:
        num = _GRADE_WORD_TO_NUM[core]
    elif core in _GRADE_ROMAN_TO_NUM:
        num = _GRADE_ROMAN_TO_NUM[core]

    if num is not None and 1 <= num <= 12:
        return VALID_GRADES.get(f"grade {num}")
    return None


def extract_grade_mentions(raw_input: str) -> set[str]:
    """Return canonical grade values explicitly mentioned in raw_input, ignoring ages/dates."""
    if not raw_input or not raw_input.strip():
        return set()
    direct = normalize_grade_value(raw_input)
    if direct is not None:
        return {direct}

    masked = raw_input
    for pattern in (
        r"(?<!\d)\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)",
        r"(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}(?!\d)",
        r"(?i)\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{2,4}\b",
        r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{2,4}\b",
        r"(?i)\b(?:about|around|approximately|roughly)?\s*(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s*(?:years?|yrs?)(?:\s+old)?\b",
        r"(?i)\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)[ -]years?[ -]old\b",
        r"(?i)\bage(?:d)?\s*(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b",
        r"(?i)\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)[ -]?ish\b",
    ):
        masked = re.sub(pattern, " ", masked)

    found: set[str] = set()
    low_masked = masked.casefold()
    for alias, canonical in {**VALID_GRADES, **GRADE_ALIASES}.items():
        if re.search(rf"(?i)(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", low_masked):
            found.add(canonical)

    for m in re.finditer(
        r"(?i)\b(?:grade|class|std\.?|standard)\s+([a-z0-9]+)\b|\b([a-z0-9]+)\s+(?:grade|class|std\.?|standard)\b",
        masked,
    ):
        token = m.group(1) or m.group(2)
        norm = normalize_grade_value(token)
        if norm:
            found.add(norm)

    for m in re.finditer(r"(?i)\b(1[0-2]|[1-9])(?:st|nd|rd|th)\b", masked):
        norm = normalize_grade_value(m.group(0))
        if norm:
            found.add(norm)

    for m in re.finditer(r"(?<![+\d/-])\b(1[0-2]|[1-9])\b(?![\d/-])", masked):
        norm = normalize_grade_value(m.group(1))
        if norm:
            found.add(norm)

    for m in re.finditer(r"\b([A-Za-z]+)\b", masked):
        tok = m.group(1).casefold()
        if tok in _GRADE_WORD_TO_NUM or (tok in _GRADE_ROMAN_TO_NUM and tok != "i"):
            norm = normalize_grade_value(tok)
            if norm:
                found.add(norm)

    return found
BOARD_ALIASES = {
    "cbse": "CBSE", "icse": "ICSE", "isc": "ICSE",
    "matriculation": "Matriculation", "matric": "Matriculation",
    "state board": "State Board", "state": "State Board",
    "international": "International", "ib": "International",
    "igcse": "International", "cambridge": "International",
}


_RELATIVE_DATE_RE = re.compile(
    r"(?i)\b(?:yesterday|tomorrow|last\s+(?:year|month|week|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|next\s+(?:year|month|week)|(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:days?|weeks?|months?)\s+ago)\b"
)
_MONTH_NAMES = frozenset({
    "january", "jan", "february", "feb", "march", "mar", "april", "apr",
    "may", "june", "jun", "july", "jul", "august", "aug",
    "september", "sep", "sept", "october", "oct", "november", "nov",
    "december", "dec",
})
_TWO_DIGIT_DATE_PATTERNS = (
    r"(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{2}(?!\d)",
    r"(?i)\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{2}\b",
    r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{2}\b",
)


@dataclass(frozen=True)
class FieldValidation:
    value: str | None
    reason: str | None = None
    details: dict[str, Any] | None = None

    @property
    def valid(self) -> bool:
        return self.value is not None


@dataclass(frozen=True)
class GradeAgeCheck:
    fits: bool
    dob: str
    grade: str
    cutoff_date: str
    age_years: int
    age_months: int
    min_age_years: int
    relaxation_months: int


def _now_utc() -> datetime:
    """Return current UTC time; isolated as a helper for deterministic clock mocking."""
    return datetime.now(timezone.utc)


def today_in_app_tz() -> date:
    """Return today's date in the configured application timezone."""
    settings = get_settings()
    return _now_utc().astimezone(ZoneInfo(settings.APP_TIMEZONE)).date()


def admission_cutoff_date() -> date:
    """Return the configured admission cut-off date for ADMISSION_SESSION_YEAR."""
    settings = get_settings()
    month_str, day_str = settings.ADMISSION_CUTOFF_MONTH_DAY.split("-", 1)
    return date(settings.ADMISSION_SESSION_YEAR, int(month_str), int(day_str))


def age_at_date(dob: date, reference: date) -> tuple[int, int]:
    """Return completed (years, months) of age on reference date."""
    years = reference.year - dob.year
    months = reference.month - dob.month
    if reference.day < dob.day:
        months -= 1
    if months < 0:
        years -= 1
        months += 12
    return years, months


def check_grade_age_fit(dob_iso: str, grade: str) -> GradeAgeCheck | None:
    """Evaluate Layer 2 grade-age fit against the configured session cut-off."""
    settings = get_settings()
    min_age = settings.GRADE_MIN_AGE.get(grade)
    if min_age is None:
        return None
    dob = date.fromisoformat(dob_iso)
    cutoff = admission_cutoff_date()
    age_years, age_months = age_at_date(dob, cutoff)
    actual_months = age_years * 12 + age_months
    min_months = min_age * 12 - settings.RELAXATION_MONTHS
    return GradeAgeCheck(
        fits=actual_months >= min_months,
        dob=dob_iso,
        grade=grade,
        cutoff_date=cutoff.isoformat(),
        age_years=age_years,
        age_months=age_months,
        min_age_years=min_age,
        relaxation_months=settings.RELAXATION_MONTHS,
    )


def _normalize_name(text: str) -> str:
    """Collapse internal whitespace and title-case name tokens."""
    return re.sub(r"\s+", " ", text).strip().title()


def _name_key(value: object) -> str:
    """Case- and whitespace-insensitive comparison key for names."""
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


_GREETING_ONLY_PHRASES = frozenset({
    "hi", "hii", "hiii", "hai", "helo", "hello", "hey",
    "hi there", "hello there", "hey there",
    "good morning", "good afternoon", "good evening",
    "thanks", "thank you", "thank u", "thx", "ty",
    "thanks a lot", "ok thanks", "okay thanks",
    "how are you", "nice to meet you",
    "vanakkam", "vanakam", "nandri", "nanri",
    "namaste", "namaskar", "namaskaram",
    "dhanyawad", "dhanyavaad", "shukriya", "shukriyaa",
})

_CONFIRM_SINGLE_NAME_PHRASES = frozenset({
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "correct", "right",
    "that's it", "thats it", "that's all", "thats all",
    "yes that's the full name", "yes thats the full name",
    "yes it is", "yes full name", "full name",
    "no surname", "no last name", "no middle name", "single name",
    "only first name", "just first name",
    "ama", "aama", "aamam", "ama thaan",
    "haan", "ha", "ji", "haan ji", "sahi", "bas", "sirf",
})

_CONFIRM_NEGATION_OR_NEW_NAME_RE = re.compile(
    r"(?i)\b(?:surname\s+is|last\s+name\s+is|middle\s+name\s+is|actually|add\s+|his\s+full\s+name\s+is|her\s+full\s+name\s+is)\b"
)

_EXPLICIT_DECLINE_ACTION_RE = re.compile(
    r"(?i)\b(?:don['’]?t|do\s+not|never|stop|cancel)\s+"
    r"(?:add|save|confirm|keep|use|create|proceed|set|update|change|do\s+it)\b"
    r"|\b(?:wait|hold\s+on)[,\s]+(?:don['’]?t|do\s+not|not|no)\b"
)
_CONFIRM_TRAILING_NEGATION_TOKENS = frozenset({
    "not", "no", "nope", "nah", "don't", "dont", "doesn't", "doesnt",
    "wrong", "cancel", "wait", "never", "stop",
})


def is_explicit_confirmation_cancel(raw_input: object) -> bool:
    if raw_input is None:
        return False
    return bool(_EXPLICIT_DECLINE_ACTION_RE.search(str(raw_input)))


_VALID_NAME_TOKEN_RE = re.compile(r"[^\W\d_]+(?:[.'’\-][^\W\d_]+)*\.?")
_DISALLOWED_FIELD_SYMBOL_RE = re.compile(r"[_#@$%^&*+=\\|<>{}\[\]~`;]")
_MARKS_DISALLOWED_SYMBOL_RE = re.compile(r"[_#@$^&*=\\|<>{}\[\]~`;]")
_SCHOOL_DISALLOWED_SYMBOL_RE = re.compile(r"[_#@$%^*+=\\|<>{}\[\]~`;]")
_FREE_TEXT_DISALLOWED_SYMBOL_RE = re.compile(r"[_#@$^*=\\|<>{}\[\]~`]")
_ID_CODE_TOKEN_RE = re.compile(r"^(?:[A-Za-z]+\d+|\d+[A-Za-z]+)$")
_MARKS_ID_CODE_TOKEN_RE = re.compile(r"^(?:[A-Za-z]{2,}\d+|\d+[A-Za-z]{3,})$")
_ALLOWED_MARKS_UNIT_WORDS = frozenset({"percent", "cgpa", "gpa"})
_NATIONALITY_LEGACY_ALLOWED_RE = re.compile(r"^[^\W\d_]+(?:[\s.'’\-][^\W\d_]+)*\.?$")


def _validate_person_name(text: str) -> FieldValidation:
    """Validate a human name: Unicode letters, spaces, '.', '-', and apostrophes only."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned or len(cleaned) > 100:
        return FieldValidation(None, "invalid_name")
    if re.search(r"\d", cleaned):
        return FieldValidation(None, "invalid_name")
    tokens = cleaned.split(" ")
    if not all(_VALID_NAME_TOKEN_RE.fullmatch(tok) for tok in tokens):
        return FieldValidation(None, "invalid_name")
    if sum(1 for ch in cleaned if ch.isalpha()) < 2:
        return FieldValidation(None, "invalid_name")
    return FieldValidation(_normalize_name(cleaned))


_DECLINE_COURTESY_PHRASES_RE = re.compile(r"(?i)\b(?:no\s+problem|no\s+worries)\b")
_DECLINE_INTENT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:skip|none|nil|nothing|nope|nah|n/a|na|pass|no|nahi|nahin|illa|illai)\b"
    r"|(?:\b(?:leave|keep)\s+(?:it\s+)?blank\b|^\s*blank\s*[.!?]*\s*$)"
    r"|\b(?:not\s+applicable|no\s+thanks|no\s+thank\s+you|don['’]?t\s+know|do\s+not\s+know|"
    r"not\s+sure|no\s+idea|no\s+clue|prefer\s+not\s+to|rather\s+not|"
    r"don['’]?t\s+want\s+to|do\s+not\s+want\s+to|doesn['’]?t\s+have|does\s+not\s+have|"
    r"don['’]?t\s+have|do\s+not\s+have|has\s+no|have\s+no|had\s+no|"
    r"didn['’]?t\s+attend|did\s+not\s+attend|never\s+attended|never\s+went|"
    r"first\s+school|first\s+time|home\s*schooled|kuch\s+nahi|koi\s+nahi|"
    r"onnum\s+illa|edhum\s+illa|not\s+really)\b"
    r")"
)
_MULTI_SKIP_RE = re.compile(r"(?i)\b(?:skip\s+all|skip\s+optionals?|skip\s+the\s+rest)\b")
_OPTIONAL_FIELD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "nationality": ("nationality", "citizen", "citizenship", "country"),
    "previous_school_name": (
        "previous school", "prev school", "prior school", "last school",
        "attended", "school", "homeschool", "home school", "first school", "first time",
    ),
    "previous_board": ("board", "cbse", "icse", "state board", "curriculum", "syllabus"),
    "previous_marks": (
        "marks", "mark", "score", "scores", "percentage", "percent",
        "cgpa", "gpa", "result", "results",
    ),
    "medical_conditions": (
        "medical", "health", "allergy", "allergies", "condition", "conditions",
        "asthma", "illness", "medication",
    ),
    "special_needs": (
        "special need", "special needs", "disability", "disabilities",
        "accommodation", "accommodations", "learning support", "iep", "support need",
    ),
}


def has_decline_intent(evidence: str, user_message: str) -> bool:
    """Return True only when both evidence and user_message express skip/none/decline intent."""
    if not evidence or not user_message or is_greeting_or_chitchat_only(user_message):
        return False
    ev_probe = _DECLINE_COURTESY_PHRASES_RE.sub(" ", str(evidence))
    msg_probe = _DECLINE_COURTESY_PHRASES_RE.sub(" ", str(user_message))
    return bool(_DECLINE_INTENT_RE.search(ev_probe) and _DECLINE_INTENT_RE.search(msg_probe))


def _message_mentions_optional_field(text: str, field: str) -> bool:
    keywords = _OPTIONAL_FIELD_KEYWORDS.get(field, ())
    if not keywords:
        return False
    low = str(text or "").casefold()
    return any(re.search(rf"(?<![a-z]){re.escape(kw)}(?![a-z])", low) for kw in keywords)


def is_decline_relevant_to_field(
    field: str,
    evidence: str,
    user_message: str,
    *,
    awaiting_field: str | None = None,
    next_field: str | None = None,
) -> bool:
    """Return True when declining ``field`` matches the parent's current message/context."""
    if field not in _OPTIONAL_FIELD_KEYWORDS:
        return False
    if _message_mentions_optional_field(user_message, field):
        return True
    if _MULTI_SKIP_RE.search(user_message):
        return True
    target = awaiting_field or next_field
    if field == target:
        other_mentioned = any(
            other != field and _message_mentions_optional_field(user_message, other)
            for other in _OPTIONAL_FIELD_KEYWORDS
        )
        return not other_mentioned
    return False


def is_single_word_name(value: object) -> bool:
    """Return True when value is a single alphabetic word/name token."""
    if value is None:
        return False
    cleaned = str(value).strip().rstrip(".!?").strip()
    tokens = [tok for tok in re.split(r"\s+", cleaned) if tok]
    if len(tokens) != 1:
        return False
    tok = tokens[0]
    if re.search(r"\d", tok) or sum(1 for ch in tok if ch.isalpha()) < 2:
        return False
    return bool(re.fullmatch(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", tok))


def is_greeting_or_chitchat_only(raw_input: object) -> bool:
    """Return True when raw_input is solely a greeting or chit-chat phrase."""
    if raw_input is None:
        return False
    cleaned = re.sub(r"[.!?,~]+", " ", str(raw_input))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    return cleaned in _GREETING_ONLY_PHRASES


_CONFIRM_FILLER_WORDS = frozenset({
    "yes", "yess", "yea", "yeah", "yah", "yep", "yepp", "yup", "yupp", "ya", "ys",
    "correct", "right", "sure", "ok", "okay",
    "that", "thats", "that's", "it", "its", "it's", "this", "is", "the", "a",
    "my", "his", "her", "their", "our", "he", "she", "they",
    "child", "childs", "child's", "kid", "kids", "kid's",
    "son", "sons", "son's", "daughter", "daughters", "daughter's",
    "full", "name", "fullname", "only", "just", "all", "single", "first", "new", "as",
    "no", "surname", "last", "middle", "family", "other", "please",
    "has", "have", "does", "doesn't", "doesnt", "don't", "dont", "not",
    "ama", "aama", "aamam", "thaan", "haan", "ha", "ji", "sahi", "bas", "sirf",
})
_CONFIRM_AFFIRMATIVE_STARTERS = frozenset({
    "yes", "yeah", "yep", "yup", "yess", "yea", "yah", "ys", "ya",
    "sure", "ok", "okay",
    "correct", "right", "ama", "aama", "aamam", "haan", "ha", "ji", "sahi", "bas", "sirf",
})
_CONFIRM_NEGATIVE_WORDS = frozenset({"no", "nope", "nah", "nahi", "nahin", "illa", "illai"})
_CONFIRM_TYPO_TARGETS = ("yeah", "correct", "right", "fullname", "single")
_CONFIRM_EXACT_NEGATIVE_PHRASES = frozenset({
    "no", "nope", "nah", "not really", "not full", "not the full name",
    "no it is not", "no it's not", "no its not",
    "that is not the full name", "it is not the full name",
    "nahi", "nahin", "illa", "illai",
})
_CONFIRM_NO_SURNAME_RE = re.compile(
    r"(?i)\b(?:no|doesn't\s+have|doesnt\s+have|does\s+not\s+have|don't\s+have|dont\s+have|has\s+no)\s+(?:a\s+)?(?:surname|last\s+name|middle\s+name|family\s+name|other\s+name)\b"
)
_CONFIRM_MORE_NAME_RE = re.compile(
    r"(?i)\b(?:there(?:'?s|\s+is)\s+more|it\s+has\s+more|more\s+to\s+it)\b"
    r"|\b(?:he|she|they|child|it|there)\s+(?:has|have|is)\s+(?:a\s+)?(?:surname|last\s+name|middle\s+name|family\s+name)\b"
    r"|\b(?:has|have)\s+(?:a\s+)?(?:surname|last\s+name|middle\s+name|family\s+name)\b"
)
_CHILD_MATCH_NEW_PHRASES = frozenset({
    "no", "nope", "nah", "illa", "illai", "nahi", "nahin",
    "new", "new child", "new one", "different", "different child",
    "another child", "separate child", "not the same", "not same",
    "start fresh", "fresh", "create new",
})
_CHILD_MATCH_SAME_PHRASES = frozenset({
    "yes", "yeah", "yep", "yup", "correct", "right", "ama", "aama", "haan", "haan ji",
    "same", "same child", "same one", "existing", "existing child", "already saved",
    "that's her", "thats her", "that's him", "thats him",
    "use her details", "use his details", "load", "prefill", "pre-fill",
})
_CHILD_MATCH_NEW_RE = re.compile(
    r"(?i)\b(?:new\s+child|new\s+one|different\s+child|another\s+child|separate\s+child|not\s+(?:the\s+)?same|start\s+fresh|create\s+new)\b"
)
_CHILD_MATCH_SKIP_ONLY_WORDS = frozenset({
    "yes", "yeah", "yep", "yup", "no", "nope", "nah", "ok", "okay", "sure",
    "correct", "right", "skip", "none", "ama", "aama", "haan", "ha", "ji",
    "illa", "illai", "nahi", "nahin",
})
_CHILD_MATCH_LEADING_WRAPPER_RE = re.compile(
    r"(?i)^(?:(?:i\s+want\s+to\s+|i['’]?d\s+like\s+to\s+|please\s+)?"
    r"(?:apply\s+(?:for|to)|enrol+l?\s+(?:for)?|"
    r"(?:my\s+)?(?:child|student|son|daughter|kid)(?:['’]?s)?\s+(?:full\s+)?name\s+is|"
    r"(?:his|her|their)\s+(?:full\s+)?name\s+is|"
    r"(?:the\s+)?(?:full\s+)?name\s+is|"
    r"it['’]?s|its|it\s+is|actually|for)\s+)+"
)
_CHILD_MATCH_TRAILING_WRAPPER_RE = re.compile(
    r"(?i)\s+(?:is\s+(?:the\s+|my\s+child['’]?s?\s+|his\s+|her\s+|their\s+)?full\s*name|only|please)$"
)


def _normalize_confirm_text(raw_input: object) -> str:
    s = str(raw_input or "").replace("’", "'").replace("‘", "'")
    s = re.sub(r"[.!?,~]+", " ", s)
    return re.sub(r"\s+", " ", s).strip().casefold()


def _normalize_confirm_token(tok: str) -> str:
    if tok in _CONFIRM_FILLER_WORDS:
        return tok
    if len(tok) >= 4:
        for target in _CONFIRM_TYPO_TARGETS:
            if abs(len(tok) - len(target)) <= 1 and _damerau_levenshtein(tok, target) <= 1:
                return target
    return tok


def classify_single_word_name_reply(
    raw_input: object, pending_value: str
) -> Literal["affirmative", "negative", "other"]:
    """Deterministically classify a reply to a pending single-word name confirmation."""
    if raw_input is None or not pending_value:
        return "other"
    raw_str = str(raw_input).strip()
    pending_key = _name_key(pending_value.rstrip(".!?"))
    cleaned = _normalize_confirm_text(raw_str)
    if not cleaned or not pending_key:
        return "other"
    if is_explicit_confirmation_cancel(raw_str):
        return "other"
    if _CONFIRM_NEGATION_OR_NEW_NAME_RE.search(raw_str):
        return "other"
    if cleaned == pending_key:
        return "affirmative"

    tokens = cleaned.split()
    norm_tokens = [_normalize_confirm_token(tok) for tok in tokens]
    all_known_tokens = all(
        nt in _CONFIRM_FILLER_WORDS or tok == pending_key
        for tok, nt in zip(tokens, norm_tokens)
    )

    if _CONFIRM_NO_SURNAME_RE.search(cleaned) and all_known_tokens:
        return "affirmative"

    if cleaned in _CONFIRM_EXACT_NEGATIVE_PHRASES:
        return "negative"
    if _CONFIRM_MORE_NAME_RE.search(cleaned):
        return "negative"
    if tokens and tokens[0] in _CONFIRM_NEGATIVE_WORDS and all_known_tokens:
        return "negative"

    if any(
        tok in (_CONFIRM_NEGATIVE_WORDS | {"not", "don't", "dont", "doesn't", "doesnt"})
        for tok in tokens
    ):
        return "negative" if all_known_tokens else "other"

    if not all_known_tokens:
        return "other"

    norm_joined = " ".join(norm_tokens)
    if cleaned in _CONFIRM_SINGLE_NAME_PHRASES:
        return "affirmative"
    if norm_tokens[0] in _CONFIRM_AFFIRMATIVE_STARTERS:
        return "affirmative"
    has_fullname = "fullname" in norm_tokens or "full name" in norm_joined
    has_ref = any(
        tok in {"that", "thats", "that's", "it", "its", "it's", "this", "my", "his", "her", "child", "child's", "childs"}
        or tok == pending_key
        for tok in tokens
    )
    if has_fullname and has_ref:
        return "affirmative"
    if pending_key in tokens and any(kw in norm_tokens for kw in ("only", "just", "thaan", "sirf")):
        return "affirmative"
    return "other"


def classify_child_match_reply(
    raw_input: object, saved_child_name: str, typed_name: str = ""
) -> Literal["same_child", "new_child", "other"]:
    """Deterministically classify a reply to a possible_existing_child clarification."""
    cleaned = _normalize_confirm_text(raw_input)
    if not cleaned:
        return "other"
    tokens = cleaned.split()
    typed_key = _name_key(typed_name)
    saved_key = _name_key(saved_child_name)

    if cleaned in _CHILD_MATCH_NEW_PHRASES or _CHILD_MATCH_NEW_RE.search(cleaned):
        return "new_child"
    if tokens[0] in _CONFIRM_NEGATIVE_WORDS:
        if any(kw in cleaned for kw in ("new", "different", "another", "separate", "child", "fresh", "not")):
            return "new_child"
        if typed_key and typed_key in cleaned:
            return "new_child"
        if len(tokens) == 1:
            return "new_child"

    if any(tok in {"new", "different", "another", "separate", "not"} for tok in tokens):
        return "other"

    if cleaned in _CHILD_MATCH_SAME_PHRASES:
        return "same_child"
    if tokens[0] in {"yes", "yeah", "yep", "yup", "correct", "right", "ama", "aama", "haan", "ha", "ji"}:
        if any(
            kw in cleaned
            for kw in ("same", "child", "one", "her", "him", "saved", "existing", "prefill", "pre-fill", "load", "it is", "that's it", "thats it")
        ) or (saved_key and saved_key in cleaned):
            return "same_child"
    return "other"


_SELF_INTRO_PREFIX_RE = re.compile(
    r"(?i)^\s*(?:(?:hi|hello|hey|namaste|vanakkam)[,!.\s]+)*"
    r"(?:i['’]?m|i\s+am|my\s+name\s+is)\s+(.+?)\s*[.!?]*$"
)
_CHILD_REFERENT_RE = re.compile(
    r"(?i)\b(?:my\s+(?:child|son|daughter|kid)|(?:the|this)\s+(?:child|student)|"
    r"(?:child|student|son|daughter|his|her)(?:['’]?s)?\s+name\s+is)\b"
)
_SELF_INTRO_NON_NAME_FIRST_WORDS = frozenset({
    "applying", "looking", "trying", "here", "calling", "writing", "asking",
    "not", "fine", "good", "okay", "ok", "sorry", "sure", "ready", "done",
    "from", "in", "a", "an", "the",
})


def extract_self_intro_name(raw_input: object) -> str | None:
    """Return the normalized name if raw_input starts with a self-introduction
    ('im ', 'i'm ', 'i am ', 'my name is ') without an explicit child referent."""
    if raw_input is None:
        return None
    raw = str(raw_input).strip()
    if not raw or "?" in raw or _CHILD_REFERENT_RE.search(raw):
        return None
    match = _SELF_INTRO_PREFIX_RE.match(raw)
    if not match:
        return None
    candidate = match.group(1).strip().rstrip(".!?").strip()
    if not candidate or re.search(r"\d", candidate) or not re.search(r"[A-Za-z]", candidate):
        return None
    words = candidate.split()
    if len(words) > 4 or words[0].casefold() in _SELF_INTRO_NON_NAME_FIRST_WORDS:
        return None
    return _normalize_name(candidate)


def extract_typed_name_for_child_match(message: str) -> str:
    """Extract a bare or lightly wrapped child name from a turn message, or ''."""
    if not message or not message.strip():
        return ""
    raw = message.strip()
    if "?" in raw or is_greeting_or_chitchat_only(raw) or is_decline_marker(raw):
        return ""
    if extract_self_intro_name(raw) is not None:
        return ""
    norm = _normalize_confirm_text(raw)
    if (
        not norm
        or norm in _CHILD_MATCH_SKIP_ONLY_WORDS
        or norm in _CHILD_MATCH_NEW_PHRASES
        or norm in _CHILD_MATCH_SAME_PHRASES
        or _CHILD_MATCH_NEW_RE.search(norm)
    ):
        return ""
    cand = raw.rstrip(".!?").strip()
    cand = _CHILD_MATCH_LEADING_WRAPPER_RE.sub("", cand).strip()
    cand = _CHILD_MATCH_TRAILING_WRAPPER_RE.sub("", cand).strip()
    cand = cand.rstrip(".!?").strip()
    if not cand or re.search(r"\d", cand) or not re.search(r"[A-Za-z]", cand):
        return ""
    words = cand.split()
    if len(words) > 5:
        return ""
    if _normalize_confirm_text(cand) in _CHILD_MATCH_SKIP_ONLY_WORDS:
        return ""
    return _normalize_name(cand)


def match_saved_child(children: list[dict[str, Any]], message: str) -> dict[str, Any] | None:
    """Match a message against saved children: exact full-name first, else partial.

    Shared surnames alone (e.g. 'Rohan Test' vs 'Aarav Test') do NOT match.
    """
    if not children:
        return None
    typed_display = extract_typed_name_for_child_match(message)
    if not typed_display:
        return None
    typed_norm = _name_key(typed_display)
    typed_tokens = typed_norm.split()
    if not typed_tokens:
        return None
    typed_first = typed_tokens[0]

    # Pass 1: exact normalized full-name match across all saved children.
    for idx, child in enumerate(children):
        child_name = str(child.get("name") or "").strip()
        child_norm = _name_key(child_name)
        if child_norm and typed_norm == child_norm:
            return {
                "match_type": "exact",
                "index": idx,
                "child": child,
                "display_name": child_name,
                "typed_name": typed_display,
            }

    # Pass 2: partial / prefix / first-name substring match (never surname-only).
    for idx, child in enumerate(children):
        child_name = str(child.get("name") or "").strip()
        child_norm = _name_key(child_name)
        if not child_norm:
            continue
        child_first = child_norm.split()[0]
        is_partial = (
            (len(child_norm) >= 3 and typed_norm.startswith(child_norm))
            or (len(typed_norm) >= 3 and child_norm.startswith(typed_norm))
            or (len(child_first) >= 2 and child_first == typed_first)
            or (len(child_first) >= 3 and child_first in typed_norm)
            or (len(typed_tokens) == 1 and len(typed_first) >= 3 and child_first.startswith(typed_first))
        )
        if is_partial:
            return {
                "match_type": "partial",
                "index": idx,
                "child": child,
                "display_name": child_name,
                "typed_name": typed_display,
            }
    return None


def is_single_word_name_confirmation(raw_input: object, pending_value: str) -> bool:
    """Return True when raw_input confirms a pending single-word student_full_name."""
    if _strict_validation_enabled():
        return classify_single_word_name_reply(raw_input, pending_value) == "affirmative"
    if raw_input is None or not pending_value:
        return False
    raw_str = str(raw_input).strip()
    if not raw_str or is_explicit_confirmation_cancel(raw_str) or _CONFIRM_NEGATION_OR_NEW_NAME_RE.search(raw_str):
        return False
    pending_key = _name_key(pending_value.rstrip(".!?"))
    cleaned = re.sub(r"[.!?,~]+", " ", raw_str)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    if not cleaned:
        return False
    if cleaned == pending_key:
        return True
    if cleaned in _CONFIRM_SINGLE_NAME_PHRASES:
        return True
    if cleaned in {
        f"only {pending_key}",
        f"just {pending_key}",
        f"yes {pending_key}",
        f"yes, {pending_key}",
        f"yes just {pending_key}",
        f"yes only {pending_key}",
        f"{pending_key} only",
        f"{pending_key} is the full name",
        f"{pending_key} is full name",
        f"sirf {pending_key}",
        f"{pending_key} thaan",
    }:
        return True
    tokens = cleaned.split()
    if tokens and tokens[0] in {"yes", "yeah", "yep", "yup", "haan", "ama", "aama", "ji", "correct", "right"}:
        # Allow short natural confirmations like "yes that's his full name" or "yes no surname"
        if any(
            kw in cleaned
            for kw in (
                "full name",
                "only",
                "just",
                "no surname",
                "no last name",
                "no middle name",
                "single name",
                "that's it",
                "thats it",
                "that's all",
                "thats all",
                pending_key,
            )
        ):
            return True
    return False


def _parse_date(value: str) -> tuple[date | None, str | None]:
    """Parse unambiguous date forms; apply Layer 1 sanity checks."""
    raw = re.sub(r"(?i)(\d)(st|nd|rd|th)\b", r"\1", value.strip())
    iso = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
    numeric = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", raw)
    numeric_two_digit = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2})", raw)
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
    elif numeric_two_digit:
        return None, "two_digit_year"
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
            two_digit_spelled = re.fullmatch(
                r"(?i)(?:\d{1,2}\s+([a-z]+)\s+\d{2}|([a-z]+)\s+\d{1,2}\s+\d{2})",
                normalized,
            )
            if two_digit_spelled:
                month_token = (two_digit_spelled.group(1) or two_digit_spelled.group(2) or "").casefold()
                if month_token in _MONTH_NAMES:
                    return None, "two_digit_year"
            four_digit_spelled = re.fullmatch(
                r"(?i)(?:\d{1,2}\s+([a-z]+)\s+\d{4}|([a-z]+)\s+\d{1,2}\s+\d{4})",
                normalized,
            )
            if four_digit_spelled:
                month_token = (four_digit_spelled.group(1) or four_digit_spelled.group(2) or "").casefold()
                if month_token in _MONTH_NAMES:
                    return None, "invalid_calendar_date"
            if (
                re.fullmatch(r"\d{1,2}[/.-]\d{1,2}[/.-](?:\d{1}|\d{3})", raw)
                or re.fullmatch(r"\d{1,2}[/.-]\d{1,2}", raw)
            ):
                return None, "incomplete_year"
            day_month_spelled = re.fullmatch(
                r"(?i)(?:\d{1,2}\s+([a-z]+)|([a-z]+)\s+\d{1,2})",
                normalized,
            )
            if day_month_spelled:
                month_token = (day_month_spelled.group(1) or day_month_spelled.group(2) or "").casefold()
                if month_token in _MONTH_NAMES:
                    return None, "incomplete_year"
            if _RELATIVE_DATE_RE.search(raw):
                return None, "relative_date"
            if re.fullmatch(
                r"(?i)(?:\d{1,2}\s+[a-z]{3,}\s+\d{2,4}|[a-z]{3,}\s+\d{1,2}\s+\d{2,4})",
                normalized,
            ):
                return None, "incomplete_or_unrecognized_date"
            if raw.isdigit():
                return None, ("incomplete_or_unrecognized_date" if len(raw) == 4 else "not_a_date")
            if not re.search(r"\d[/.-]\d", raw):
                words = {w.casefold() for w in re.findall(r"[a-zA-Z]+", normalized)}
                if not (words & _MONTH_NAMES):
                    return None, "not_a_date"
            return None, "incomplete_or_unrecognized_date"
    today = today_in_app_tz()
    if parsed > today:
        return None, "future_date"
    if parsed == today:
        return None, "today_date"
    settings = get_settings()
    age_years, _ = age_at_date(parsed, admission_cutoff_date())
    if age_years < settings.MIN_PLAUSIBLE_AGE_YEARS:
        return None, "implausible_age_too_young"
    if age_years > settings.MAX_PLAUSIBLE_AGE_YEARS:
        return None, "implausible_age_too_old"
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
    if not has_explicit_date and any(re.search(pattern, raw_input) for pattern in _TWO_DIGIT_DATE_PATTERNS):
        return "two_digit_year"
    if not has_explicit_date and any(re.search(pattern, raw_input) for pattern in age_patterns):
        return "approximate_age_is_not_a_date"
    if not has_explicit_date and _RELATIVE_DATE_RE.search(raw_input):
        return "relative_date"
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


def message_has_gender_content(raw_input: str) -> bool:
    """Return True when the user's message mentions gender or gender-related terms."""
    if not raw_input:
        return False
    lowered = " ".join(raw_input.split()).casefold()
    words = set(re.findall(r"[a-zA-Z]+", lowered))
    return bool(words & _GENDER_CONTENT_WORDS) or any(
        phrase in lowered for phrase in _GENDER_CONTENT_PHRASES
    )


def _normalize_custom_other_gender(text: str) -> str | None:
    """Accept explicit custom 'Other: <label>' or 'Other (<label>)' self-descriptions."""
    stripped = " ".join(text.split()).strip()
    lowered = stripped.casefold()
    label = ""
    if lowered.startswith("other:"):
        label = stripped[6:].strip()
    elif lowered.startswith("other (") and stripped.endswith(")"):
        label = stripped[7:-1].strip()
    else:
        return None
    if not (2 <= len(label) <= 40):
        return None
    if not all(ch.isalpha() or ch in {" ", "-"} for ch in label):
        return None
    if sum(1 for ch in label if ch.isalpha()) < 2:
        return None
    label_cf = " ".join(label.split()).casefold()
    if label_cf in _DISALLOWED_CUSTOM_GENDERS:
        return None
    if label_cf in VALID_GENDERS:
        return VALID_GENDERS[label_cf]
    return f"Other: {label}"


def _raw_input_explicit_prefer_not_to_say(raw_input: str) -> bool:
    """Return True when the parent explicitly stated 'prefer not to say'."""
    return bool(raw_input and "prefer not to say" in " ".join(raw_input.split()).casefold())


def has_negated_gender_mention(raw_input: str) -> bool:
    """Return True when the user's message explicitly negates a gender term."""
    return bool(raw_input and _NEGATED_GENDER_RE.search(raw_input))


def _message_targets_field(
    key: str, raw_value: str, raw_input: str, reason: str | None = None
) -> bool:
    """Return True only when raw_input plausibly attempted to set the given field."""
    if not raw_input or not raw_input.strip():
        return True
    if reason == "ambiguous_referent":
        return True
    lowered = raw_input.casefold()
    val_clean = raw_value.strip().casefold()
    if len(val_clean) >= 2 and val_clean in lowered:
        return True

    if is_decline_marker(raw_value):
        return is_decline_marker(raw_input) or any(
            is_decline_marker(tok) for tok in re.findall(r"[a-zA-Z]+", lowered)
        )

    if key == "gender":
        return message_has_gender_content(raw_input)
    if key == "date_of_birth":
        return bool(
            date_of_birth_issue_from_message(raw_input)
            or has_conflicting_date_mentions(raw_input)
            or re.search(
                r"(?i)\b(?:dob|birth|birthday|born|age|years?|yrs?|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b|\d",
                raw_input,
            )
        )
    if key == "student_full_name":
        if re.search(
            r"(?i)\b(?:name|child|student|son|daughter|kid|called|named|my\s+name|i\s+am|i['’]m|this\s+is)\b",
            raw_input,
        ):
            return True
        val_tokens = {w for w in re.findall(r"[a-zA-Z]+", val_clean) if len(w) >= 2}
        msg_tokens = set(re.findall(r"[a-zA-Z]+", lowered))
        return bool(val_tokens and (val_tokens & msg_tokens))
    if key == "grade_applying_for":
        return bool(
            grade_input_issue_from_message(raw_input)
            or normalize_grade_value(raw_input) is not None
            or extract_grade_mentions(raw_input)
            or re.search(r"(?i)\b(?:grade|class|std|standard|nursery|lkg|ukg|kg|kindergarten)\b|\d", raw_input)
        )
    if key == "emergency_contact_phone":
        return bool(re.search(r"(?i)\b(?:phone|mobile|contact|number|call)\b|\d", raw_input))
    if key == "emergency_contact_name":
        if re.search(
            r"(?i)\b(?:emergency|contact|mother|mom|father|dad|parent|guardian|uncle|aunt|grandparent|call|name)\b",
            raw_input,
        ):
            return True
        val_tokens = {w for w in re.findall(r"[a-zA-Z]+", val_clean) if len(w) >= 2}
        msg_tokens = set(re.findall(r"[a-zA-Z]+", lowered))
        return bool(val_tokens and (val_tokens & msg_tokens))
    if key == "nationality":
        if re.search(r"(?i)\b(?:nationality|citizen|country)\b", raw_input):
            return True
        val_tokens = {w for w in re.findall(r"[a-zA-Z]+", val_clean) if len(w) >= 2}
        msg_tokens = set(re.findall(r"[a-zA-Z]+", lowered))
        return bool(val_tokens and (val_tokens & msg_tokens))

    val_tokens = {w for w in re.findall(r"[a-zA-Z0-9]+", val_clean) if len(w) >= 2}
    msg_tokens = set(re.findall(r"[a-zA-Z0-9]+", lowered))
    return bool(val_tokens and (val_tokens & msg_tokens))


_COUNTRIES_DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "countries.json"
_NATIONALITY_STOPWORDS = frozenset({
    "my", "child", "childs", "children", "son", "daughter", "nationality",
    "citizenship", "citizen", "country", "from", "is", "are", "was", "the",
    "a", "an", "in", "of", "and", "he", "she", "his", "her", "they", "their",
    "actually", "change", "update", "set", "to", "yes", "no",
})
_AFFIRMATIVE_CONFIRM_WORDS = frozenset({
    "yes", "yeah", "yep", "yup", "correct", "right", "confirm", "confirmed",
    "ok", "okay", "sure", "haan", "ha", "ji", "ama", "aama", "aamam",
})
_AFFIRMATIVE_CONFIRM_PHRASES = frozenset({
    *_AFFIRMATIVE_CONFIRM_WORDS,
    "yes please", "yes it is", "that's right", "thats right",
    "yes that's right", "yes thats right", "that's correct", "thats correct",
    "yes that's correct", "yes thats correct", "that's it", "thats it",
    "yes that's it", "yes thats it", "keep it", "yes keep it", "use it",
    "yes use it", "haan ji", "ama thaan",
})
_DECLINE_CONFIRM_PHRASES = frozenset({
    "no", "nope", "nah", "not really", "neither", "wrong", "incorrect",
    "change it", "different", "no thanks", "no that's wrong", "no thats wrong",
    "no it's not", "no its not", "nahi", "nahin", "illa", "illai",
})


def _strict_validation_enabled() -> bool:
    """Return True when AGENT_STRICT_FIELD_VALIDATION is enabled in settings."""
    return bool(getattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", False))


def _norm_country_term(text: str) -> str:
    cleaned = str(text or "").replace(".", "").replace("’", "'").replace("‘", "'")
    return re.sub(r"\s+", " ", cleaned).strip().rstrip(",!?").strip().casefold()


@lru_cache(maxsize=1)
def _country_index() -> tuple[
    dict[str, dict[str, str]],
    dict[str, tuple[str, ...]],
    list[tuple[str, str]],
]:
    """Load committed ISO 3166 country/demonym index from app/data/countries.json."""
    rows = json.loads(_COUNTRIES_DATA_PATH.read_text(encoding="utf-8"))
    exact_map: dict[str, dict[str, str]] = {}
    terms_by_demonym: dict[str, list[str]] = {}
    fuzzy_terms: list[tuple[str, str]] = []
    seen_fuzzy: set[tuple[str, str]] = set()

    for row in rows:
        demonym = str(row["demonym"]).strip()
        info = {
            "alpha2": str(row["alpha2"]).strip().upper(),
            "name": str(row["name"]).strip(),
            "demonym": demonym,
            "calling_code": str(row["calling_code"]).strip(),
        }
        raw_terms = [row["name"], row["demonym"], *(row.get("aliases") or [])]
        bucket = terms_by_demonym.setdefault(demonym, [])
        for raw_term in raw_terms:
            norm = _norm_country_term(str(raw_term))
            if not norm:
                continue
            exact_map.setdefault(norm, info)
            if norm not in bucket:
                bucket.append(norm)
            if len(norm) >= 4 and (norm, demonym) not in seen_fuzzy:
                seen_fuzzy.add((norm, demonym))
                fuzzy_terms.append((norm, demonym))

    return (
        exact_map,
        {k: tuple(v) for k, v in terms_by_demonym.items()},
        fuzzy_terms,
    )


def _damerau_levenshtein(a: str, b: str) -> int:
    """Compute optimal string alignment (Damerau-Levenshtein) edit distance."""
    la, lb = len(a), len(b)
    if a == b:
        return 0
    if la == 0:
        return lb
    if lb == 0:
        return la
    dp = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        dp[i][0] = i
    for j in range(lb + 1):
        dp[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            best = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, dp[i - 2][j - 2] + cost)
            dp[i][j] = best
    return dp[la][lb]


def _fuzzy_nationality_candidates(term: str, *, limit: int = 3) -> list[str]:
    """Return up to ``limit`` canonical demonyms closely matching a suspected typo."""
    cleaned = _norm_country_term(term)
    if len(cleaned) < 4 or not re.fullmatch(r"[a-z][a-z\s'\-]*", cleaned):
        return []
    _, _, fuzzy_terms = _country_index()
    best_by_demonym: dict[str, tuple[int, float]] = {}
    for ref_term, demonym in fuzzy_terms:
        if abs(len(cleaned) - len(ref_term)) > 2:
            continue
        dist = _damerau_levenshtein(cleaned, ref_term)
        ratio = difflib.SequenceMatcher(None, cleaned, ref_term).ratio()
        if (
            (dist <= 1 and len(cleaned) >= 4)
            or (dist <= 2 and len(cleaned) >= 6 and ratio >= 0.75)
            or (ratio >= 0.80 and dist <= 2)
        ):
            score = (dist, -ratio)
            prev = best_by_demonym.get(demonym)
            if prev is None or score < prev:
                best_by_demonym[demonym] = score
    ranked = sorted(best_by_demonym.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0]))
    return [demonym for demonym, _ in ranked[:limit]]


def _raw_input_mentions_country(raw_input: str, demonym: str) -> bool:
    """Return True when raw_input explicitly contains a valid name/demonym/alias for demonym."""
    _, terms_by_demonym, _ = _country_index()
    norm_raw = _norm_country_term(raw_input)
    for term in terms_by_demonym.get(demonym, ()):
        if re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", norm_raw):
            return True
    return False


def _validate_strict_nationality(text: str, *, raw_input: str = "") -> FieldValidation:
    """Strict nationality validation: real country/demonym, no silent typo auto-correction."""
    if text.casefold() in {"none", "no"}:
        return FieldValidation(text)
    if re.search(r"\d", text):
        return FieldValidation(None, "not_a_nationality")
    cleaned = _norm_country_term(text)
    if len(cleaned) < 2 or not re.search(r"[a-z]", cleaned):
        return FieldValidation(None, "not_a_nationality")

    exact_map, _, _ = _country_index()
    matched = exact_map.get(cleaned)
    if matched is not None:
        demonym = matched["demonym"]
        if not raw_input or _raw_input_mentions_country(raw_input, demonym):
            return FieldValidation(demonym)
        # LLM silently auto-corrected a typo (e.g. "amerca" -> "American").
        # Re-evaluate tokens from raw_input to return typo candidates instead.
        norm_raw = _norm_country_term(raw_input)
        tokens = [
            tok for tok in re.findall(r"[a-z][a-z'\-]*", norm_raw)
            if tok not in _NATIONALITY_STOPWORDS and len(tok) >= 3
        ]
        probe_phrases = [" ".join(tokens[i:i + 2]) for i in range(max(0, len(tokens) - 1))] + tokens
        for probe in probe_phrases:
            cands = _fuzzy_nationality_candidates(probe, limit=3)
            if cands:
                return FieldValidation(None, "possible_typo", details={"candidates": cands})
        return FieldValidation(None, "not_a_nationality")

    candidates = _fuzzy_nationality_candidates(cleaned, limit=3)
    if candidates:
        return FieldValidation(None, "possible_typo", details={"candidates": candidates})
    return FieldValidation(None, "not_a_nationality")


def calling_code_for_nationality(nationality: str | None) -> str | None:
    """Return calling code digits (e.g. '91', '1') for a country/demonym, or None."""
    if not nationality:
        return None
    exact_map, _, _ = _country_index()
    entry = exact_map.get(_norm_country_term(nationality))
    return entry["calling_code"] if entry else None


def _expected_lengths_for_country_code(country_code: int) -> list[int]:
    """Return sorted possible NSN digit counts for a ITU calling code."""
    if country_code == 91:
        return [10]
    lengths: set[int] = set()
    for region in phonenumbers.region_codes_for_country_code(country_code):
        meta = PhoneMetadata.metadata_for_region(region, None)
        if meta is None:
            continue
        for length in meta.general_desc.possible_length:
            if isinstance(length, int) and length > 0:
                lengths.add(length)
    return sorted(lengths)


def _validate_strict_phone(text: str) -> FieldValidation:
    """Strict phone validation using real numbering plans (preserving 10-digit/0+10/91+10)."""
    cleaned = re.sub(r"[\s()\-]", "", text)
    if not re.fullmatch(r"\+?\d+", cleaned):
        return FieldValidation(None, "invalid_phone_characters")
    digits = cleaned.lstrip("+")

    if not cleaned.startswith("+"):
        if len(digits) == 10:
            return FieldValidation(digits)
        if len(digits) == 12 and digits.startswith("91"):
            return FieldValidation(f"+91{digits[2:]}")
        if len(digits) == 11 and digits.startswith("0"):
            return FieldValidation(digits[1:])
        return FieldValidation(
            None,
            "wrong_digit_count",
            details={"country_code": "+91", "expected_lengths": [10], "actual_length": len(digits)},
        )

    # Check explicit space/separator-delimited calling code first so "+21 8798172625"
    # is rejected as invalid_country_code (+21) instead of merging into +218 (Libya).
    sep_cc = re.match(r"^\+(\d{1,4})[\s\-()]+", text.strip())
    if sep_cc:
        explicit_cc = int(sep_cc.group(1))
        if explicit_cc not in phonenumbers.COUNTRY_CODE_TO_REGION_CODE:
            return FieldValidation(
                None,
                "invalid_country_code",
                details={"country_code": f"+{sep_cc.group(1)}"},
            )

    try:
        parsed = phonenumbers.parse(cleaned, None)
    except NumberParseException as exc:
        if exc.error_type == NumberParseException.INVALID_COUNTRY_CODE:
            return FieldValidation(None, "invalid_country_code")
        if exc.error_type in {
            NumberParseException.TOO_SHORT_AFTER_IDD,
            NumberParseException.TOO_SHORT_NSN,
            NumberParseException.TOO_LONG,
        }:
            return FieldValidation(
                None,
                "wrong_digit_count",
                details={"actual_length": len(digits)},
            )
        return FieldValidation(None, "invalid_phone_characters")

    cc = parsed.country_code
    if not cc or cc not in phonenumbers.COUNTRY_CODE_TO_REGION_CODE:
        return FieldValidation(None, "invalid_country_code")

    nsn = phonenumbers.national_significant_number(parsed)
    expected_lengths = _expected_lengths_for_country_code(cc)
    length_ok = phonenumbers.is_possible_number(parsed) and (
        len(nsn) == 10 if cc == 91 else (not expected_lengths or len(nsn) in expected_lengths)
    )
    if not length_ok:
        return FieldValidation(
            None,
            "wrong_digit_count",
            details={
                "country_code": f"+{cc}",
                "expected_lengths": expected_lengths,
                "actual_length": len(nsn),
            },
        )
    return FieldValidation(f"+{digits}")


def intl_phone_validation_enabled() -> bool:
    """Return True when AGENT_INTL_PHONE_VALIDATION is enabled in settings."""
    return bool(getattr(get_settings(), "AGENT_INTL_PHONE_VALIDATION", False))


def region_for_nationality(nationality: str | None) -> str | None:
    """Return ISO 3166-1 alpha-2 region code for a country/demonym, or None."""
    if not nationality:
        return None
    exact_map, _, _ = _country_index()
    entry = exact_map.get(_norm_country_term(nationality))
    if not entry:
        return None
    alpha2 = str(entry.get("alpha2") or "").strip().upper()
    return alpha2 if alpha2 in phonenumbers.SUPPORTED_REGIONS else None


def derive_default_phone_region(
    nationality: str | None = None, *, school_region: str | None = None
) -> str:
    """Derive default libphonenumber region from nationality, school context, or config."""
    nat_region = region_for_nationality(nationality)
    if nat_region:
        return nat_region
    if school_region:
        cand = str(school_region).strip().upper()
        if cand in phonenumbers.SUPPORTED_REGIONS:
            return cand
    cfg = str(getattr(get_settings(), "DEFAULT_PHONE_REGION", "IN") or "IN").strip().upper()
    return cfg if cfg in phonenumbers.SUPPORTED_REGIONS else "IN"


@dataclass(frozen=True)
class PhoneExtractionResult:
    status: Literal[
        "valid",
        "phone_region_mismatch",
        "phone_unparseable",
        "phone_impossible_length",
        "phone_invalid_for_region",
    ]
    e164: str | None = None
    raw_match: str | None = None
    region: str | None = None
    country_code: str | None = None
    reason: str | None = None
    details: dict[str, Any] | None = None


_NON_PHONE_NUMERIC_PATTERNS = (
    r"(?<![+\d])\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)",
    r"(?<![+\d])\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}(?!\d)",
    r"(?i)\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[,]?\s+\d{2,4}\b",
    r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{2,4}\b",
    r"(?<![+\d])\d{1,4}/\d{1,4}(?!\d)",
)
_POSSIBLE_REASON_NAMES: dict[int, str] = {
    ValidationResult.IS_POSSIBLE: "IS_POSSIBLE",
    ValidationResult.INVALID_COUNTRY_CODE: "INVALID_COUNTRY_CODE",
    ValidationResult.TOO_SHORT: "TOO_SHORT",
    ValidationResult.TOO_LONG: "TOO_LONG",
    ValidationResult.IS_POSSIBLE_LOCAL_ONLY: "IS_POSSIBLE_LOCAL_ONLY",
    ValidationResult.INVALID_LENGTH: "INVALID_LENGTH",
}
_SEP_CALLING_CODE_RE = re.compile(r"(?<!\w)\+(\d{1,4})[\s\-()]+(\d[\d\s\-()]{1,})")
_STANDALONE_PHONE_SPAN_RE = re.compile(
    r"(?<![A-Za-z0-9])\+\d[\d\s().\-]{0,22}\d(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])\+\d(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])\d[\d\s().\-]{0,22}\d(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])\d{1,20}(?![A-Za-z0-9])"
)
_PHONE_REGION_CONFIRM_PHRASES = (
    "keep it",
    "use it",
    "save it",
    "go ahead",
    "confirm",
    "that's right",
    "thats right",
    "that is right",
    "that's correct",
    "thats correct",
    "correct number",
    "right number",
    "it is correct",
    "it's correct",
    "its correct",
)
_PHONE_REGION_NEGATION_TOKENS = frozenset({"not", "no", "nope", "nah", "wrong", "change", "different"})


def _mask_non_phone_numeric_spans(text: str) -> str:
    """Replace date and fraction spans (not preceded by '+') with equal-length spaces."""
    masked = text
    for pattern in _NON_PHONE_NUMERIC_PATTERNS:
        masked = re.sub(pattern, lambda m: " " * len(m.group(0)), masked)
    return masked


def _classify_parsed_intl_phone(
    parsed: phonenumbers.PhoneNumber,
    *,
    raw_match: str,
    default_region: str,
    nationality: str | None,
) -> PhoneExtractionResult:
    """Classify a parsed PhoneNumber using libphonenumber possible/valid/region checks."""
    cc = parsed.country_code
    if not cc or cc not in phonenumbers.COUNTRY_CODE_TO_REGION_CODE:
        return PhoneExtractionResult(
            status="phone_unparseable",
            raw_match=raw_match,
            reason="phone_unparseable",
            details={"subreason": "invalid_country_code"},
        )
    pos_reason = phonenumbers.is_possible_number_with_reason(parsed)
    nsn = phonenumbers.national_significant_number(parsed)
    if pos_reason == ValidationResult.INVALID_COUNTRY_CODE:
        return PhoneExtractionResult(
            status="phone_unparseable",
            raw_match=raw_match,
            country_code=f"+{cc}",
            reason="phone_unparseable",
            details={"subreason": "invalid_country_code", "country_code": f"+{cc}"},
        )
    if pos_reason != ValidationResult.IS_POSSIBLE:
        return PhoneExtractionResult(
            status="phone_impossible_length",
            raw_match=raw_match,
            country_code=f"+{cc}",
            reason="phone_impossible_length",
            details={
                "country_code": f"+{cc}",
                "expected_lengths": _expected_lengths_for_country_code(cc),
                "actual_length": len(nsn),
                "possible_reason": _POSSIBLE_REASON_NAMES.get(pos_reason, "INVALID_LENGTH"),
            },
        )
    if not phonenumbers.is_valid_number(parsed):
        detected_region = phonenumbers.region_code_for_number(parsed) or default_region
        return PhoneExtractionResult(
            status="phone_invalid_for_region",
            raw_match=raw_match,
            region=detected_region,
            country_code=f"+{cc}",
            reason="phone_invalid_for_region",
            details={"country_code": f"+{cc}", "region": detected_region},
        )
    e164 = phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    detected_region = phonenumbers.region_code_for_number(parsed) or default_region
    nat_region = region_for_nationality(nationality)
    if nat_region and detected_region and detected_region != nat_region:
        nat_cc = calling_code_for_nationality(nationality)
        return PhoneExtractionResult(
            status="phone_region_mismatch",
            e164=e164,
            raw_match=raw_match,
            region=detected_region,
            country_code=f"+{cc}",
            reason="phone_region_mismatch",
            details={
                "e164": e164,
                "phone_region": detected_region,
                "phone_country_code": f"+{cc}",
                "nationality": nationality,
                "nationality_region": nat_region,
                "nationality_country_code": f"+{nat_cc}" if nat_cc else None,
            },
        )
    return PhoneExtractionResult(
        status="valid",
        e164=e164,
        raw_match=raw_match,
        region=detected_region,
        country_code=f"+{cc}",
        reason=None,
        details={"e164": e164, "region": detected_region, "country_code": f"+{cc}"},
    )


def extract_and_validate_intl_phone(
    text: str,
    *,
    default_region: str | None = None,
    nationality: str | None = None,
    school_region: str | None = None,
) -> PhoneExtractionResult:
    """Extract and validate a phone number from free text using PhoneNumberMatcher."""
    region = (
        default_region.strip().upper()
        if default_region and default_region.strip().upper() in phonenumbers.SUPPORTED_REGIONS
        else derive_default_phone_region(nationality, school_region=school_region)
    )
    raw = str(text or "").strip()
    if not raw:
        return PhoneExtractionResult(status="phone_unparseable", reason="phone_unparseable")

    scan_text = _mask_non_phone_numeric_spans(raw)

    # Catch explicit separator-delimited invalid calling codes (e.g. "+21 8798172625")
    # before PhoneNumberMatcher can strip "+21" or merge it into "+218" (Libya).
    for sep_match in _SEP_CALLING_CODE_RE.finditer(scan_text):
        explicit_cc = int(sep_match.group(1))
        if explicit_cc not in phonenumbers.COUNTRY_CODE_TO_REGION_CODE:
            return PhoneExtractionResult(
                status="phone_unparseable",
                raw_match=sep_match.group(0).strip(),
                country_code=f"+{sep_match.group(1)}",
                reason="phone_unparseable",
                details={
                    "subreason": "invalid_country_code",
                    "country_code": f"+{sep_match.group(1)}",
                },
            )

    matches = [
        m
        for m in PhoneNumberMatcher(scan_text, region, leniency=Leniency.POSSIBLE)
        if not (m.start > 0 and scan_text[m.start - 1].isascii() and scan_text[m.start - 1].isalpha())
        and not (
            m.end < len(scan_text)
            and scan_text[m.end].isascii()
            and scan_text[m.end].isalpha()
        )
    ]
    if matches:
        chosen = next(
            (
                m
                for m in matches
                if phonenumbers.is_possible_number_with_reason(m.number) == ValidationResult.IS_POSSIBLE
                and phonenumbers.is_valid_number(m.number)
            ),
            matches[0],
        )
        return _classify_parsed_intl_phone(
            chosen.number,
            raw_match=chosen.raw_string.strip(),
            default_region=region,
            nationality=nationality,
        )

    spans = [m.group(0).strip() for m in _STANDALONE_PHONE_SPAN_RE.finditer(scan_text)]
    if not spans:
        return PhoneExtractionResult(status="phone_unparseable", reason="phone_unparseable")

    cand = max(
        spans,
        key=lambda s: (len(re.sub(r"\D", "", s)), 1 if s.startswith("+") else 0),
    )
    try:
        parsed = phonenumbers.parse(cand, region)
    except NumberParseException as exc:
        if exc.error_type in {
            NumberParseException.TOO_SHORT_AFTER_IDD,
            NumberParseException.TOO_SHORT_NSN,
            NumberParseException.TOO_LONG,
        }:
            return PhoneExtractionResult(
                status="phone_impossible_length",
                raw_match=cand,
                reason="phone_impossible_length",
                details={
                    "actual_length": len(re.sub(r"\D", "", cand)),
                    "possible_reason": (
                        "TOO_LONG"
                        if exc.error_type == NumberParseException.TOO_LONG
                        else "TOO_SHORT"
                    ),
                },
            )
        if exc.error_type == NumberParseException.INVALID_COUNTRY_CODE:
            return PhoneExtractionResult(
                status="phone_unparseable",
                raw_match=cand,
                reason="phone_unparseable",
                details={"subreason": "invalid_country_code"},
            )
        return PhoneExtractionResult(
            status="phone_unparseable",
            raw_match=cand,
            reason="phone_unparseable",
        )
    return _classify_parsed_intl_phone(
        parsed,
        raw_match=cand,
        default_region=region,
        nationality=nationality,
    )


def check_phone_region_mismatch(
    e164_phone: str | None, stored_nationality: str | None
) -> dict[str, Any] | None:
    """Return structured region-mismatch details if phone region differs from nationality."""
    if not e164_phone or not stored_nationality:
        return None
    nat_region = region_for_nationality(stored_nationality)
    if not nat_region:
        return None
    phone_str = str(e164_phone).strip()
    try:
        parsed = phonenumbers.parse(
            phone_str, None if phone_str.startswith("+") else derive_default_phone_region()
        )
    except NumberParseException:
        return None
    phone_region = phonenumbers.region_code_for_number(parsed)
    if not phone_region or phone_region == nat_region:
        return None
    nat_cc = calling_code_for_nationality(stored_nationality)
    return {
        "e164": phonenumbers.format_number(parsed, PhoneNumberFormat.E164),
        "phone_region": phone_region,
        "phone_country_code": f"+{parsed.country_code}",
        "nationality": stored_nationality,
        "nationality_region": nat_region,
        "nationality_country_code": f"+{nat_cc}" if nat_cc else None,
    }


def is_phone_region_confirmation(raw_input: object, pending: dict[str, Any] | None) -> bool:
    """Return True when raw_input confirms keeping a pending phone_region_mismatch number."""
    if not isinstance(pending, dict) or pending.get("reason") != "phone_region_mismatch":
        return False
    if is_pending_confirmation_declined(raw_input, pending):
        return False
    raw_str = str(raw_input or "").strip()
    if not raw_str:
        return False
    pending_e164 = str(pending.get("value", "")).strip()
    pending_digits = re.sub(r"\D", "", pending_e164)
    ext = extract_and_validate_intl_phone(raw_str, nationality=pending.get("nationality"))
    msg_digits = re.sub(r"\D", "", raw_str)
    if ext.e164 and ext.e164 != pending_e164:
        return False
    if len(msg_digits) >= 7 and msg_digits != pending_digits and not pending_digits.endswith(msg_digits):
        return False
    if ext.e164 and ext.e164 == pending_e164:
        return True
    if pending_digits and msg_digits == pending_digits:
        return True
    cleaned = re.sub(r"[.!?,~]+", " ", raw_str)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    if cleaned in _AFFIRMATIVE_CONFIRM_PHRASES:
        return True
    tokens = cleaned.split()
    if (
        tokens
        and tokens[0] in _AFFIRMATIVE_CONFIRM_WORDS
        and not (set(tokens[1:]) & _CONFIRM_TRAILING_NEGATION_TOKENS)
    ):
        return True
    if any(phrase in cleaned for phrase in _PHONE_REGION_CONFIRM_PHRASES) and not (
        set(tokens) & _PHONE_REGION_NEGATION_TOKENS
    ):
        return True
    return False


def check_phone_nationality_country_mismatch(
    normalized_phone: str | None, stored_nationality: str | None
) -> dict[str, str] | None:
    """Return mismatch details if phone calling code and nationality country differ, else None."""
    if not normalized_phone or not stored_nationality:
        return None
    nat_cc = calling_code_for_nationality(stored_nationality)
    if not nat_cc:
        return None
    phone_str = str(normalized_phone).strip()
    if phone_str.startswith("+"):
        try:
            parsed = phonenumbers.parse(phone_str, None)
            phone_cc = str(parsed.country_code) if parsed.country_code else None
        except NumberParseException:
            return None
    elif len(re.sub(r"\D", "", phone_str)) == 10:
        phone_cc = "91"
    else:
        return None
    if not phone_cc or phone_cc == nat_cc:
        return None
    return {
        "phone_country_code": f"+{phone_cc}",
        "nationality_country_code": f"+{nat_cc}",
        "nationality": stored_nationality,
    }


def _validate_strict_marks(text: str) -> FieldValidation:
    """Strict previous_marks check: reject negative marks and >100%, allow CGPA/letter grades."""
    if text.casefold() in {"none", "no"}:
        return FieldValidation(text)
    if re.search(r"(?<![A-Za-z0-9])-\s*\d+(?:\.\d+)?", text) or re.search(
        r"(?i)\b(?:minus|negative)\s+\d+(?:\.\d+)?", text
    ):
        return FieldValidation(None, "negative_marks")
    for match in re.finditer(
        r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(?:%|percent\b|per\s+cent\b)",
        text,
        re.IGNORECASE,
    ):
        try:
            if float(match.group(1)) > 100.0:
                return FieldValidation(None, "marks_out_of_range")
        except ValueError:
            continue
    return FieldValidation(text)


def is_pending_confirmation_declined(raw_input: object, pending: dict[str, Any] | None) -> bool:
    """Return True when the parent explicitly declines a pending confirmation prompt."""
    if not isinstance(pending, dict) or raw_input is None:
        return False
    if is_explicit_confirmation_cancel(raw_input):
        return True
    if pending.get("reason") == "single_word_name" and is_single_word_name_confirmation(
        raw_input, str(pending.get("value", ""))
    ):
        return False
    cleaned = re.sub(r"[.!?,~]+", " ", str(raw_input))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    if not cleaned:
        return False
    if cleaned in _DECLINE_CONFIRM_PHRASES:
        return True
    first = cleaned.split()[0]
    if first in {"no", "nope", "nah", "nahi", "nahin", "illa", "illai"}:
        if pending.get("reason") == "single_word_name" and any(
            kw in cleaned for kw in ("no surname", "no last name", "no middle name")
        ):
            return False
        return True
    return False


def resolve_typo_confirmation(raw_input: object, pending: dict[str, Any] | None) -> str | None:
    """Return the confirmed canonical value when raw_input confirms a pending possible_typo."""
    if not isinstance(pending, dict) or pending.get("reason") != "possible_typo":
        return None
    if is_pending_confirmation_declined(raw_input, pending):
        return None
    candidates = [str(c) for c in (pending.get("candidates") or []) if c]
    if not candidates and pending.get("value"):
        candidates = [str(pending["value"])]
    if not candidates:
        return None
    raw_str = str(raw_input or "").strip()
    if not raw_str:
        return None
    p_field = str(pending.get("field") or "nationality")
    if p_field == "date_of_birth":
        parsed_candidates: list[tuple[str, date]] = []
        for c in candidates:
            try:
                parsed_candidates.append((c, date.fromisoformat(c)))
            except ValueError:
                continue
        if not parsed_candidates:
            return None
        matched = [c for c, dt in parsed_candidates if _raw_input_mentions_date(raw_str, dt)]
        if len(matched) == 1:
            return matched[0]
        if len(parsed_candidates) == 1:
            cand_iso, cand_dt = parsed_candidates[0]
            cleaned = re.sub(r"[.!?,~]+", " ", raw_str)
            cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
            has_other_date = False
            for m in _STANDARD_DATE_SPAN_RE.finditer(raw_str):
                p, r = _parse_date(m.group(0).strip())
                if p is not None and r is None and p != cand_dt:
                    has_other_date = True
                    break
            if not has_other_date:
                if cleaned in _AFFIRMATIVE_CONFIRM_PHRASES:
                    return cand_iso
                tokens = cleaned.split()
                if (
                    tokens
                    and tokens[0] in _AFFIRMATIVE_CONFIRM_WORDS
                    and not (set(tokens[1:]) & _CONFIRM_TRAILING_NEGATION_TOKENS)
                ):
                    return cand_iso
        return None

    matched = [c for c in candidates if _raw_input_mentions_country(raw_str, c)]
    if len(matched) == 1:
        return matched[0]
    if len(candidates) == 1:
        cleaned = re.sub(r"[.!?,~]+", " ", raw_str)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
        if cleaned in _AFFIRMATIVE_CONFIRM_PHRASES:
            return candidates[0]
        tokens = cleaned.split()
        if (
            tokens
            and tokens[0] in _AFFIRMATIVE_CONFIRM_WORDS
            and not (set(tokens[1:]) & _CONFIRM_TRAILING_NEGATION_TOKENS)
        ):
            exact_map, _, _ = _country_index()
            other_countries = [
                tok for tok in tokens[1:]
                if tok in exact_map and exact_map[tok]["demonym"] != candidates[0]
            ]
            if not other_countries:
                return candidates[0]
    return None


def is_phone_country_confirmation(raw_input: object, pending: dict[str, Any] | None) -> bool:
    """Return True when raw_input confirms keeping a pending mismatched-country phone."""
    if not isinstance(pending, dict) or pending.get("reason") != "phone_country_differs_from_nationality":
        return False
    if is_pending_confirmation_declined(raw_input, pending):
        return False
    raw_str = str(raw_input or "").strip()
    if not raw_str:
        return False
    pending_digits = re.sub(r"\D", "", str(pending.get("value", "")))
    msg_digits = re.sub(r"\D", "", raw_str)
    if len(msg_digits) >= 7 and msg_digits != pending_digits and not pending_digits.endswith(msg_digits):
        return False
    cleaned = re.sub(r"[.!?,~]+", " ", raw_str)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    if cleaned in _AFFIRMATIVE_CONFIRM_PHRASES:
        return True
    tokens = cleaned.split()
    if (
        tokens
        and tokens[0] in _AFFIRMATIVE_CONFIRM_WORDS
        and not (set(tokens[1:]) & _CONFIRM_TRAILING_NEGATION_TOKENS)
    ):
        return True
    if pending_digits and msg_digits == pending_digits:
        return True
    return False


_FULL_MONTH_TO_NUM: dict[str, int] = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}
_MONTH_NAME_TO_NUM: dict[str, int] = {
    **_FULL_MONTH_TO_NUM,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
    "oct": 10, "nov": 11, "dec": 12,
}
_NON_MONTH_DATE_WORDS = frozenset({
    "year", "years", "yrs", "yr", "month", "months", "day", "days",
    "week", "weeks", "grade", "class", "std", "standard", "marks", "percent",
})
_DATE_FILLER_PREFIX_RE = re.compile(
    r"(?i)^\s*(?:(?:no|nope|nah|sorry|actually)[,\s]+)*"
    r"(?:(?:it['’]?s|its|it\s+is|that['’]?s|thats|born(?:\s+on)?|"
    r"date\s+of\s+birth\s+is|dob\s+is|dob\s*[:=]?)\s+)+"
)
_STRICT_DATE_TYPO_DAY_FIRST_RE = re.compile(
    r"(?i)^\s*(?P<day>\d{1,2})(?:st|nd|rd|th)?\s*(?P<month>[a-z]{3,12})[,\s]*(?P<year>\d{4})\s*$"
)
_STRICT_DATE_TYPO_MONTH_FIRST_RE = re.compile(
    r"(?i)^\s*(?P<month>[a-z]{3,12})\s*(?P<day>\d{1,2})(?:st|nd|rd|th)?[,\s]+(?P<year>\d{4})\s*$"
)
_STANDARD_DATE_SPAN_RE = re.compile(
    r"(?i)(?<!\d)\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)"
    r"|(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{4}(?!\d)"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+[a-z]{3,12}[,]?\s+\d{4}\b"
    r"|\b[a-z]{3,12}\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4}\b"
)
_STRICT_EMBEDDED_DATE_RE = re.compile(
    r"(?i)(?<!\d)\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?!\d)"
    r"|(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{4}(?!\d)"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s*(?P<month_d>[a-z]{3,12})[,]?\s+\d{4}\b"
    r"|\b(?P<month_m>[a-z]{3,12})\s*\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4}\b"
)
_LAYER1_DATE_REASONS = frozenset({
    "future_date", "today_date", "implausible_age_too_young", "implausible_age_too_old",
})


def _fuzzy_month_match(month_token: str) -> int | None:
    """Resolve exact or unambiguous close-typo month token to 1..12, else None."""
    tok = str(month_token or "").strip().casefold()
    if not tok or tok in _NON_MONTH_DATE_WORDS:
        return None
    if tok in _MONTH_NAME_TO_NUM:
        return _MONTH_NAME_TO_NUM[tok]
    matches: list[tuple[int, float, int]] = []
    for full_name, month_num in _FULL_MONTH_TO_NUM.items():
        if abs(len(tok) - len(full_name)) > 2:
            continue
        dist = _damerau_levenshtein(tok, full_name)
        ratio = difflib.SequenceMatcher(None, tok, full_name).ratio()
        if (dist <= 1 and len(tok) >= 4) or (dist <= 2 and len(tok) >= 5 and ratio >= 0.72):
            matches.append((dist, -ratio, month_num))
    if not matches:
        return None
    matches.sort()
    best_dist = matches[0][0]
    best = {m_num for d, _r, m_num in matches if d == best_dist}
    if len(best) != 1:
        return None
    return next(iter(best))


def _fuzzy_date_typo_candidate(text: str) -> tuple[str | None, str | None]:
    """Resolve missing-space or close month-typo date to ``(iso, None)`` or ``(None, reason)``."""
    raw = str(text or "").strip().rstrip(".!").strip()
    if not raw:
        return None, None
    stripped = _DATE_FILLER_PREFIX_RE.sub("", raw).strip() or raw
    m = _STRICT_DATE_TYPO_DAY_FIRST_RE.match(stripped) or _STRICT_DATE_TYPO_MONTH_FIRST_RE.match(stripped)
    if not m:
        return None, None
    month_num = _fuzzy_month_match(m.group("month"))
    if month_num is None:
        return None, None
    try:
        candidate = date(int(m.group("year")), month_num, int(m.group("day")))
    except ValueError:
        return None, None
    parsed, reason = _parse_date(candidate.isoformat())
    if parsed is not None and reason is None:
        return parsed.isoformat(), None
    if reason in _LAYER1_DATE_REASONS:
        return None, reason
    return None, None


def format_spelled_date(iso_date: str) -> str:
    """Return human-readable spelled date like '8 September 2006' for an ISO date string."""
    dt = date.fromisoformat(iso_date)
    return f"{dt.day} {dt.strftime('%B %Y')}"


def _raw_input_mentions_date(raw_input: str, target: date) -> bool:
    """Return True when raw_input contains a standard properly-spaced date equal to target."""
    if not raw_input:
        return False
    for match in _STANDARD_DATE_SPAN_RE.finditer(raw_input):
        parsed, reason = _parse_date(match.group(0).strip())
        if parsed is not None and reason is None and parsed == target:
            return True
    return False


def _extract_date_candidate_from_message(raw_input: str) -> str | None:
    """Extract the first explicit or typo/missing-space date span from raw_input."""
    if not raw_input:
        return None
    for match in _STRICT_EMBEDDED_DATE_RE.finditer(raw_input):
        maybe_m = match.group("month_d") or match.group("month_m")
        if maybe_m and maybe_m.casefold() in _NON_MONTH_DATE_WORDS:
            continue
        return match.group(0).strip()
    return None


def validate_field(
    key: str,
    value: object,
    *,
    raw_input: str = "",
    default_region: str | None = None,
    nationality: str | None = None,
) -> FieldValidation:
    """Return a normalized value only when it passes deterministic checks."""
    if key not in CHATBOT_FIELDS:
        return FieldValidation(None, "unknown_field")
    if value is None:
        return FieldValidation(None, "empty_value")
    text = str(value).strip()
    if not text:
        return FieldValidation(None, "empty_value")
    if key in APPLICATION_REQUIRED_FIELDS and is_decline_marker(text):
        if key == "gender" and _raw_input_explicit_prefer_not_to_say(raw_input):
            text = "Prefer not to say"
        else:
            return FieldValidation(None, "required_field_cannot_be_declined")

    if key == "gender":
        if has_negated_gender_mention(raw_input):
            return FieldValidation(None, "negated_gender_mention")
        cf = " ".join(text.split()).casefold()
        raw_cf = " ".join(raw_input.split()).casefold() if raw_input else ""
        normalized = (
            VALID_GENDERS.get(cf)
            or GENDER_ALIASES.get(cf)
            or _normalize_custom_other_gender(text)
        )
        if not normalized and raw_cf and (
            f"other: {cf}" in raw_cf or f"other ({cf})" in raw_cf
        ):
            normalized = _normalize_custom_other_gender(f"Other: {text}")
        if not normalized:
            return FieldValidation(None, "unsupported_gender")
        # Relationship words are not treated as an explicit gender answer.
        explicit = re.search(r"(?i)(?<![a-z])(male|female|other|boy|girl)(?![a-z])", raw_input)
        explicit_preset = bool(
            raw_cf and (cf in raw_cf or normalized.casefold() in raw_cf)
        )
        if raw_input and not explicit and not explicit_preset:
            return FieldValidation(None, "gender_inference_requires_confirmation")
        return FieldValidation(normalized)

    if key == "grade_applying_for":
        result = normalize_grade_value(text)
        return FieldValidation(result, None if result else "unsupported_grade")

    if key == "date_of_birth":
        parsed, reason = _parse_date(text)
        if _strict_validation_enabled():
            if parsed is not None:
                if raw_input and not _raw_input_mentions_date(raw_input, parsed):
                    raw_cand = _extract_date_candidate_from_message(raw_input)
                    if raw_cand:
                        typo_iso, typo_reason = _fuzzy_date_typo_candidate(raw_cand)
                        if typo_iso == parsed.isoformat():
                            return FieldValidation(
                                None, "possible_typo", details={"candidates": [typo_iso]}
                            )
                        if typo_reason in _LAYER1_DATE_REASONS:
                            return FieldValidation(None, typo_reason)
                return FieldValidation(parsed.isoformat(), None)
            if reason in {"incomplete_or_unrecognized_date", "not_a_date"}:
                stripped = _DATE_FILLER_PREFIX_RE.sub("", text).strip()
                if stripped and stripped != text:
                    p_stripped, r_stripped = _parse_date(stripped)
                    if p_stripped is not None:
                        if raw_input and not _raw_input_mentions_date(raw_input, p_stripped):
                            raw_cand = _extract_date_candidate_from_message(raw_input)
                            if raw_cand:
                                typo_iso, _ = _fuzzy_date_typo_candidate(raw_cand)
                                if typo_iso == p_stripped.isoformat():
                                    return FieldValidation(
                                        None, "possible_typo", details={"candidates": [typo_iso]}
                                    )
                        return FieldValidation(p_stripped.isoformat(), None)
                    if r_stripped in (
                        _LAYER1_DATE_REASONS
                        | {"invalid_calendar_date", "two_digit_year", "incomplete_year"}
                    ):
                        return FieldValidation(None, r_stripped)
                typo_iso, typo_reason = _fuzzy_date_typo_candidate(stripped or text)
                if typo_iso is not None:
                    return FieldValidation(
                        None, "possible_typo", details={"candidates": [typo_iso]}
                    )
                if typo_reason in _LAYER1_DATE_REASONS:
                    return FieldValidation(None, typo_reason)
            return FieldValidation(None, reason)
        return FieldValidation(parsed.isoformat() if parsed else None, reason)

    if key == "emergency_contact_name" and text.casefold() in {
        "mother", "mom", "father", "dad", "parent", "guardian", "uncle", "aunt", "grandparent",
    }:
        return FieldValidation(None, "contact_name_missing")

    if key == "emergency_contact_phone":
        if intl_phone_validation_enabled():
            source_text = raw_input if (raw_input and raw_input.strip()) else text
            res = extract_and_validate_intl_phone(
                source_text, default_region=default_region, nationality=nationality
            )
            if res.status in {"valid", "phone_region_mismatch"} and res.e164:
                return FieldValidation(res.e164, None, details=res.details)
            return FieldValidation(None, res.reason or "phone_unparseable", details=res.details)
        if _strict_validation_enabled():
            return _validate_strict_phone(text)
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
        if is_decline_marker(text) or text.casefold() == "no":
            return FieldValidation(text)
        if (
            is_bare_numeric_value(text)
            or len(text) > 80
            or not any(ch.isalpha() for ch in text)
            or re.search(r"\d", text)
            or _DISALLOWED_FIELD_SYMBOL_RE.search(text)
        ):
            return FieldValidation(None, "invalid_board")
        board = text.casefold().removesuffix(" board").strip()
        return FieldValidation(BOARD_ALIASES.get(board, text))
    if key == "nationality":
        if _strict_validation_enabled():
            return _validate_strict_nationality(text, raw_input=raw_input)
        if is_decline_marker(text) or text.casefold() == "no":
            return FieldValidation(text)
        if (
            re.search(r"\d", text)
            or len(text) > 60
            or not any(ch.isalpha() for ch in text)
            or not _NATIONALITY_LEGACY_ALLOWED_RE.fullmatch(text)
        ):
            return FieldValidation(None, "not_a_nationality")
        return FieldValidation(text.title())
    if key in {"student_full_name", "emergency_contact_name"}:
        return _validate_person_name(text)
    if key == "previous_marks":
        if is_decline_marker(text) or text.casefold() == "no":
            return FieldValidation(text)
        if (
            len(text) > 50
            or not any(ch.isalnum() for ch in text)
            or _MARKS_DISALLOWED_SYMBOL_RE.search(text)
            or (
                _MARKS_ID_CODE_TOKEN_RE.fullmatch(text)
                and re.sub(r"\d+", "", text).casefold() not in _ALLOWED_MARKS_UNIT_WORDS
            )
        ):
            return FieldValidation(None, "invalid_marks")
        if _strict_validation_enabled():
            return _validate_strict_marks(text)
        return FieldValidation(text)
    if key == "previous_school_name":
        if is_decline_marker(text) or text.casefold() == "no":
            return FieldValidation(text)
        if (
            is_bare_numeric_value(text)
            or len(text) > 120
            or not any(ch.isalpha() for ch in text)
            or _SCHOOL_DISALLOWED_SYMBOL_RE.search(text)
            or _ID_CODE_TOKEN_RE.fullmatch(text)
        ):
            return FieldValidation(None, "invalid_school_name")
        return FieldValidation(text)
    if key in {"medical_conditions", "special_needs"}:
        if is_decline_marker(text) or text.casefold() == "no":
            return FieldValidation(text)
        if (
            is_bare_numeric_value(text)
            or len(text) > 300
            or not any(ch.isalpha() for ch in text)
            or _FREE_TEXT_DISALLOWED_SYMBOL_RE.search(text)
            or _ID_CODE_TOKEN_RE.fullmatch(text)
        ):
            return FieldValidation(None, "invalid_value")
        return FieldValidation(text)
    # Fallback for any future allowlisted field: reject only empty values above.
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
        existing = (
            validate_field(
                key,
                updated[key],
                nationality=str(updated.get("nationality") or "") or None,
            )
            if key == "emergency_contact_phone"
            else validate_field(key, updated[key])
        )
        if existing.valid:
            updated[key] = existing.value
        else:
            updated.pop(key, None)
    rejected: dict[str, tuple[str, str]] = {}
    date_issue = date_of_birth_issue_from_message(raw_input)
    conflicting_dates = has_conflicting_date_mentions(raw_input)
    def _record_rejection(field_key: str, raw_val: object, reason: str) -> None:
        raw_str = str(raw_val)
        if _message_targets_field(field_key, raw_str, raw_input, reason):
            rejected[field_key] = (raw_str, reason)

    for key, value in candidates.items():
        if value is None or value == "":
            continue
        if key in APPLICATION_REQUIRED_FIELDS and is_decline_marker(value):
            if not (key == "gender" and _raw_input_explicit_prefer_not_to_say(raw_input)):
                _record_rejection(key, value, "required_field_cannot_be_declined")
                continue
        if key == "gender" and updated.get("gender") and raw_input and not message_has_gender_content(raw_input):
            # Drop empty/stale/unsupported gender candidates silently when a
            # valid gender is already stored and the message has no gender content.
            continue
        if re.search(r"(?i)\bsame as before\b", raw_input):
            _record_rejection(key, value, "ambiguous_referent")
            continue
        if key == "student_full_name":
            if re.search(r"(?i)\b(?:both need admission|and my (?:son|daughter|child))\b", raw_input):
                _record_rejection(key, value, "ambiguous_student_referent")
                continue
            existing_name = updated.get("student_full_name")
            if existing_name and _name_key(value) == _name_key(existing_name):
                # Redundant re-extraction of the already-stored name must not
                # trigger a name conflict or block other valid fields.
                continue
            has_parent_intro = bool(re.search(
                r"(?i)\b(?:my\s+name\s+is|i\s+am|i['’]?m|this\s+is)\b",
                raw_input,
            ))
            has_child_referent = bool(re.search(
                r"(?i)\b(?:my\s+(?:child|son|daughter|kid)|(?:the|this)\s+(?:child|student)|(?:child|student|son|daughter|his|her)(?:['’]s)?\s+name\s+is)\b",
                raw_input,
            ))
            if has_parent_intro and not has_child_referent:
                _record_rejection(key, value, "parent_name_not_student_name")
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
                _record_rejection(key, value, "ambiguous_student_name")
                continue
        if key == "grade_applying_for":
            grade_issue = grade_input_issue_from_message(raw_input)
            if grade_issue:
                _record_rejection(key, value, grade_issue)
                continue
        if key == "date_of_birth" and (date_issue or conflicting_dates):
            _record_rejection(
                key,
                value,
                "conflicting_date_mentions" if conflicting_dates else date_issue or "invalid_date",
            )
            continue
        result = (
            validate_field(
                key,
                value,
                raw_input=raw_input,
                nationality=str(updated.get("nationality") or "") or None,
            )
            if key == "emergency_contact_phone"
            else validate_field(key, value, raw_input=raw_input)
        )
        if result.valid:
            updated[key] = result.value
        else:
            _record_rejection(key, value, result.reason or "invalid_value")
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
        result = (
            validate_field(
                key,
                normalized[key],
                nationality=str(normalized.get("nationality") or "") or None,
            )
            if key == "emergency_contact_phone"
            else validate_field(key, normalized[key])
        )
        if result.valid:
            normalized[key] = result.value
        else:
            errors[key] = result.reason or "invalid_value"
    if require_required:
        for key in APPLICATION_REQUIRED_FIELDS:
            if not normalized.get(key):
                errors.setdefault(key, "required")
    return normalized, errors


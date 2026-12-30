from __future__ import annotations

import json
import logging
import re
import calendar
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.chatbot_session import ChatbotSession
from app.models.child import Child
from app.models.parent import Parent
from app.models.parent_profile import ParentProfile
from app.models.school import School
from app.services.chatbot_validation import (
    GradeAgeCheck,
    _RELATIVE_DATE_RE,
    _fuzzy_nationality_candidates,
    _name_key,
    calling_code_for_nationality,
    check_grade_age_fit,
    check_phone_nationality_country_mismatch,
    check_phone_region_mismatch,
    classify_child_match_reply,
    classify_single_word_name_reply,
    date_of_birth_issue_from_message,
    extract_and_validate_intl_phone,
    extract_self_intro_name,
    format_spelled_date,
    grade_input_issue_from_message,
    has_conflicting_date_mentions,
    has_negated_gender_mention,
    is_bare_numeric_value,
    is_decline_marker,
    is_explicit_confirmation_cancel,
    is_greeting_or_chitchat_only,
    is_pending_confirmation_declined,
    is_phone_country_confirmation,
    is_phone_region_confirmation,
    is_single_word_name,
    is_single_word_name_confirmation,
    match_saved_child,
    merge_validated_fields,
    message_has_gender_content,
    normalize_grade_value,
    required_fields_complete,
    resolve_typo_confirmation,
    validate_application_form,
    validate_field as _deterministic_validate_field,
)
from app.services.chatbot_observability import (
    _provider_name,
    finalize_agent_shadow_comparison,
    record_agent_fallback,
    record_agent_shadow_summary,
    record_chatbot_execution,
    record_turn_progress,
    run_parent_chatbot_request,
    trace_parent_chatbot_operation,
    trace_persistence,
    trace_required_fields,
    trace_rule_based_fallback,
    trace_state_transition,
    trace_validated_merge,
)
from app.services.prompt_registry import get_prompt_text
from app.utils.errors import AppError

logger = logging.getLogger(__name__)
settings = get_settings()

TOPICS = [
    "welcome",
    "student_details",
    "academic_history",
    "additional_info",
    "review",
    "schools",
    "documents",
]

TOPIC_FIELDS: dict[str, list[str]] = {
    "student_details": [
        "student_full_name",
        "date_of_birth",
        "gender",
        "nationality",
    ],
    "academic_history": [
        "grade_applying_for",
        "previous_school_name",
        "previous_board",
        "previous_marks",
    ],
    "additional_info": [
        "emergency_contact_name",
        "emergency_contact_phone",
        "medical_conditions",
        "special_needs",
    ],
}

REQUIRED_FIELDS = {
    "student_full_name",
    "date_of_birth",
    "gender",
    "grade_applying_for",
    "emergency_contact_name",
    "emergency_contact_phone",
}

OPTIONAL_FIELDS = {
    "nationality",
    "previous_school_name",
    "previous_board",
    "previous_marks",
    "medical_conditions",
    "special_needs",
}

ALL_FIELDS = REQUIRED_FIELDS | OPTIONAL_FIELDS

_INTERNAL_KEYS = {
    "_parent_context",
    "_children",
    "_skip_child_match",
    "_selected_school_ids",
    "_searched_school_ids",
    "_already_submitted_school_ids",
    "_school_filters",
    "_age_grade_warning",
    "_rejected_corrections",
    "_awaiting_field",
    "_edit_field",
    "_pending_confirmation",
    "_single_word_name_candidate",
    "_verified_declined_optionals",
}

_ORDERED_ALL_FIELDS: tuple[str, ...] = tuple(
    field for fields in TOPIC_FIELDS.values() for field in fields
)
_NONE_ANSWER_FIELDS = {"medical_conditions", "special_needs"}
_REVIEW_FIELD_LABELS: dict[str, str] = {
    "student_full_name": "Full Name",
    "date_of_birth": "Date of Birth",
    "previous_school_name": "Previous School",
    "emergency_contact_name": "Emergency Contact",
    "emergency_contact_phone": "Emergency Phone",
}


def _ordered_review_fields() -> tuple[str, ...]:
    """Return fields in form order: required fields first, then optionals, each in TOPIC_FIELDS order."""
    return tuple(
        [f for f in _ORDERED_ALL_FIELDS if f in REQUIRED_FIELDS]
        + [f for f in _ORDERED_ALL_FIELDS if f in OPTIONAL_FIELDS]
    )


def _format_review_summary_lines(
    fields: dict[str, Any],
    *,
    prefix: str = "  ",
    include_optional_tag: bool = True,
) -> list[str]:
    """Format review summary lines matching the review card order, labels, and empty/None semantics."""
    lines: list[str] = []
    for f in _ordered_review_fields():
        label = _REVIEW_FIELD_LABELS.get(f) or f.replace("_", " ").title()
        is_optional = f in OPTIONAL_FIELDS
        raw_val = fields.get(f)
        is_empty = not raw_val
        is_none_val = raw_val in {"None", "No"}
        if is_optional and (is_empty or (is_none_val and f not in _NONE_ANSWER_FIELDS)):
            display_val = "Not provided"
        elif is_optional and is_none_val and f in _NONE_ANSWER_FIELDS:
            display_val = "None"
        else:
            display_val = str(raw_val) if raw_val else "—"
        opt = " (Optional)" if (include_optional_tag and is_optional) else ""
        lines.append(f"{prefix}{label}{opt}: {display_val}")
    return lines


def _set_awaiting_field(
    app_data: dict, field: str | None, *, topic: str | None = None
) -> None:
    """Persist the single field the bot is currently awaiting, or clear it."""
    if field and field in ALL_FIELDS:
        app_data["_awaiting_field"] = field
    elif topic in TOPIC_FIELDS:
        app_data["_awaiting_field"] = None
    else:
        app_data.pop("_awaiting_field", None)


def _get_awaiting_field(app_data: dict | None) -> str | None:
    """Return the valid field name the bot is currently awaiting, if any."""
    val = (app_data or {}).get("_awaiting_field")
    return val if isinstance(val, str) and val in ALL_FIELDS else None


def _next_missing_field_for_topic(topic: str, app_data: dict) -> str | None:
    """Return the first missing field in ``topic`` from validated state, or None."""
    if topic not in TOPIC_FIELDS:
        return None
    validated = _app_fields(app_data)
    return next((f for f in TOPIC_FIELDS[topic] if not validated.get(f)), None)


def _resolve_awaiting_field(
    topic: str,
    app_data: dict | None,
    *,
    has_prior_assistant_turn: bool = True,
) -> str | None:
    """Return explicit ``_awaiting_field`` or derive it from validated state."""
    if isinstance(app_data, dict) and "_awaiting_field" in app_data:
        return _get_awaiting_field(app_data)
    if not has_prior_assistant_turn:
        return None
    derived_topic = "student_details" if topic == "welcome" else topic
    return _next_missing_field_for_topic(derived_topic, app_data or {})


def _is_awaiting_child_selection(topic: str, app_data: dict | None) -> bool:
    """Return True while saved children exist and no child or new-child flow is active."""
    if topic not in {"welcome", "student_details"}:
        return False
    raw = app_data or {}
    if raw.get("_skip_child_match"):
        return False
    pending = raw.get("_pending_confirmation")
    if (
        isinstance(pending, dict)
        and pending.get("field") == "student_full_name"
        and pending.get("reason") == "single_word_name"
        and pending.get("value")
    ):
        return False
    children = raw.get("_children") or []
    has_saved_children = any(
        isinstance(c, dict) and str(c.get("name") or "").strip()
        for c in children
    )
    if not has_saved_children:
        return False
    fields = _app_fields(raw)
    has_student_progress = any(
        fields.get(f)
        for f in ("student_full_name", "date_of_birth", "gender", "grade_applying_for")
    )
    return not has_student_progress


def _has_no_saved_children(
    topic: str, app_data: dict | None, *, status: str = "active"
) -> bool:
    """Return True when starting with zero saved children and no student progress yet."""
    if status == "submitted":
        return False
    if topic not in {"welcome", "student_details"}:
        return False
    raw = app_data or {}
    if "_children" not in raw:
        return False
    if raw.get("_skip_child_match"):
        return False
    pending = raw.get("_pending_confirmation")
    if (
        isinstance(pending, dict)
        and pending.get("field") == "student_full_name"
        and pending.get("reason") == "single_word_name"
        and pending.get("value")
    ):
        return False
    children = raw.get("_children") or []
    has_saved_children = any(
        isinstance(c, dict) and str(c.get("name") or "").strip()
        for c in children
    )
    if has_saved_children:
        return False
    fields = _app_fields(raw)
    has_student_progress = any(
        fields.get(f)
        for f in ("student_full_name", "date_of_birth", "gender", "grade_applying_for")
    )
    return not has_student_progress


def _format_saved_acknowledgement(
    before_fields: dict[str, Any],
    after_fields: dict[str, Any],
) -> str:
    """Format a deterministic acknowledgement for fields newly saved or updated this turn."""
    updated_labels = [
        f"{field.replace('_', ' ').title()}: {after_fields[field]}"
        for field in _ORDERED_ALL_FIELDS
        if before_fields.get(field) != after_fields.get(field) and after_fields.get(field)
    ]
    return f"Thanks, I've noted {', '.join(updated_labels)}. " if updated_labels else ""


def _parse_awaiting_field(system_msg: str) -> tuple[bool, str | None]:
    """Read the explicit ``Awaiting field:`` marker from a system prompt, if present."""
    match = re.search(r"(?im)^Awaiting field:\s*([a-z_]+)\s*$", system_msg or "")
    if not match:
        return False, None
    raw_field = match.group(1).strip()
    if raw_field in ALL_FIELDS:
        return True, raw_field
    return True, None

VALID_GENDERS = {
    "male", "female", "other",
    "non-binary", "nonbinary", "non binary",
    "prefer not to say",
    "transgender", "trans",
    "genderfluid", "gender fluid",
    "genderqueer", "agender", "intersex",
    "third gender",
}
_GENDER_INDICATORS = {
    "male", "female", "other", "boy", "girl", "son", "daughter",
    "man", "woman", "m", "f", "he", "she", "his", "her",
    "ladka", "ladki", "beta", "beti",
}
VALID_GRADES = [
    "Nursery", "LKG", "UKG",
    *(f"Grade {i}" for i in range(1, 13)),
]
VALID_BOARDS = ["CBSE", "ICSE", "Matriculation", "State Board", "International", "Other"]
_BOARD_ALIASES: dict[str, str] = {
    "cbse": "CBSE",
    "icse": "ICSE",
    "isc": "ICSE",
    "matriculation": "Matriculation",
    "matric": "Matriculation",
    "state board": "State Board",
    "state": "State Board",
    "international": "International",
    "ib": "International",
    "igcse": "International",
    "cambridge": "International",
}
_SCHOOL_FILTER_KEYS = ("board", "city", "name")


def _normalize_school_board(value: str | None) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if lowered in _BOARD_ALIASES:
        return _BOARD_ALIASES[lowered]
    for valid_board in VALID_BOARDS:
        if valid_board.lower() == lowered:
            return valid_board
    return cleaned


def _normalize_school_filters(raw: dict | None) -> dict[str, str]:
    source = raw if isinstance(raw, dict) else {}
    return {
        "board": _normalize_school_board(source.get("board")),
        "city": str(source.get("city") or "").strip(),
        "name": str(source.get("name") or "").strip(),
    }


def _describe_school_filters(filters: dict[str, str]) -> str:
    parts: list[str] = []
    if filters.get("board"):
        parts.append(f"{filters['board']} board")
    if filters.get("city"):
        parts.append(f"city {filters['city']}")
    if filters.get("name"):
        parts.append(f'name "{filters["name"]}"')
    return ", ".join(parts)


def _format_school_filter_reply(
    schools: list[dict],
    filters: dict[str, str],
    *,
    cleared: bool = False,
) -> str:
    count = len(schools)
    filter_desc = _describe_school_filters(filters)
    if count == 0:
        if filter_desc:
            return (
                f"No active schools matched {filter_desc} (0 found). "
                'You can say "clear filters" or "show all schools" to reset the filters and view all active schools.'
            )
        return (
            "No active schools were found (0 found). "
            'You can say "clear filters" or "show all schools" to reset the filters.'
        )

    school_word = "school" if count == 1 else "schools"
    prefix = "Filters cleared. " if cleared else ""
    filter_phrase = f" matching {filter_desc}" if filter_desc else ""
    names_block = "\n".join(f"• {school['name']}" for school in schools)
    return (
        f"{prefix}I found {count} active {school_word}{filter_phrase}:\n"
        f"{names_block}\n\n"
        "The school list below has been updated — select the ones you'd like to apply to."
    )

SYSTEM_PROMPT = """You are VedaAcademy's friendly enrollment assistant helping Indian parents apply to schools.
You speak in clear, simple English. You collect application information through natural conversation.

RULES:
- Ask about ONE field at a time — do NOT bundle multiple questions in one message
- Be warm and encouraging
- If the parent provides multiple pieces of info at once, acknowledge all of them and move to the NEXT missing field
- If something is unclear, ask a specific clarifying question
- Support Hindi-English mixed input naturally
- Keep responses concise (2-3 sentences max)
- Never make up information the parent hasn't provided
- NEVER repeat a previous response verbatim — always write a fresh reply
- IMPORTANT: Distinguish between the PARENT introducing themselves ("I am Samitha", "this is Ravi") and the CHILD's name. This form collects the CHILD's details, not the parent's. If the parent introduces themselves, greet them but still ask for the child's name.
- If the parent CORRECTS a field (e.g., "actually his name is X", "no, the name is Y"), update extracted_fields with the new value and acknowledge the correction.
- If the parent gives an approximate age (e.g., "he is around 5", "she's 7 years old"), do NOT convert that to a date_of_birth — ask for the exact date of birth instead.
- NEVER accept a future date of birth. Require an exact, unambiguous calendar date; do not turn an approximate age into a birth date.
- NEVER skip optional fields silently. For optional fields (nationality, previous_school_name, previous_board, previous_marks, medical_conditions, special_needs), ask the parent explicitly. If they say "none" or "no", record "No" in extracted_fields to indicate the parent explicitly confirmed there is none.
- NEVER ask for information already provided in the parent context below.

You must extract structured data from the parent's messages into the extracted_fields object.
IMPORTANT: Extract ALL recognizable fields from the message, even if they belong to a FUTURE topic. For example, if the parent mentions a previous school name while giving student details, extract previous_school_name too.
All possible fields: student_full_name, date_of_birth, gender, nationality, grade_applying_for, previous_school_name, previous_board, previous_marks, emergency_contact_name, emergency_contact_phone, medical_conditions, special_needs.
Only include fields you are confident about from THIS message.
Set topic_complete to true only when ALL required fields for the current topic have been collected."""

TOPIC_PROMPTS: dict[str, str] = {
    "welcome": (
        "Greet the parent like a friendly human — use their name naturally (e.g., 'Hi Rajesh! Great to see you here.'). "
        "Keep it casual and warm, like a helpful school counselor chatting. "
        "Briefly mention you'll guide them through the application in a quick chat. "
        "If the parent has saved children in their profile, ask in a friendly way which child they'd like to apply for. "
        "If no children saved, warmly ask them to tell you about their child. "
        "Do NOT sound robotic or list instructions. Keep it short and human. "
        "Set extracted_fields to {} and topic_complete to true."
    ),
    "student_details": (
        "You are collecting: student_full_name, date_of_birth (YYYY-MM-DD format), gender (Male/Female/Other), "
        "and nationality (optional, default Indian).\n"
        "IMPORTANT: Ask for only ONE missing field at a time. Check the 'Still need' list and ask for the FIRST missing field only.\n"
        "Extract any of these fields from the parent's message.\n"
        "IMPORTANT: 'student_full_name' is the CHILD's name, NOT the parent's name. "
        "If someone says 'I am X' or 'this is X' or 'my name is X', they are likely introducing THEMSELVES (the parent). "
        "Greet them and ask specifically for their CHILD's name.\n"
        "If the parent says 'his name is X' or 'her name is X' or 'child name is X', THAT is the child's name.\n"
        "If the parent corrects the name, use the corrected name in extracted_fields.\n"
        "If date_of_birth is given in any format, convert to YYYY-MM-DD.\n"
        "If only an age is given (e.g., 'he is 5'), do NOT guess a date — ask for the exact date of birth.\n"
        "Do not infer gender from a name, relationship term, or pronoun. Extract gender only when the parent explicitly states it.\n"
        "For nationality, if not mentioned, ask once. If parent says nothing or 'Indian', set nationality to 'Indian'.\n"
    ),
    "academic_history": (
        "You are collecting: grade_applying_for (e.g., 'Grade 3', 'LKG', 'Nursery'), "
        "previous_school_name (optional), previous_board (optional, e.g., CBSE/ICSE/State Board), "
        "previous_marks (optional, e.g., percentage or grade).\n"
        "IMPORTANT: Ask for only ONE missing field at a time. Check the 'Still need' list and ask for the FIRST missing field only.\n"
        "Extract fields from the parent's message. If multiple fields are provided at once, accept all of them.\n"
        "For previous_board, extract the board name exactly: CBSE, ICSE, Matriculation, State Board, or International.\n"
        "IMPORTANT: Do NOT skip optional fields. Ask about each one individually, one field per question. "
        "If parent gives a bare 'yes', ask only for that field's detail. "
        "If parent says 'no' or 'none', record 'No' only for that single field.\n"
    ),
    "additional_info": (
        "You are collecting: emergency_contact_name, emergency_contact_phone, "
        "medical_conditions (optional), special_needs (optional).\n"
        "IMPORTANT: Ask for only ONE missing field at a time. Check the 'Still need' list and ask for the FIRST missing field only.\n"
        "Extract fields from the parent's message.\n"
        "IMPORTANT: Do NOT skip medical_conditions or special_needs. Ask each one individually, one field per question. "
        "If parent gives a bare 'yes', ask only for that field's detail. "
        "If they say 'none' or 'no', set only that single field to 'No' in extracted_fields.\n"
        "Phone number should include country code for non-Indian numbers (e.g., +1 for US, +44 for UK, +971 for UAE). For Indian numbers, 10 digits or +91 format."
    ),
    "review": (
        "Present a clear summary of ALL collected application data, organized by section.\n"
        "Mark any optional fields that are blank as '(Not provided)'.\n"
        "Let the parent know they can tell you what to change, or proceed to "
        "upload documents and select schools on the next screen.\n"
        "Set topic_complete to true — the system will auto-complete the session."
    ),
}


_TOPIC_PREFACES: dict[str, str] = {
    "academic_history": "Great, I have all your child's basic details!",
    "additional_info": "Got the academic details!",
}

_FIELD_PROMPTS: dict[str, str] = {
    "student_full_name": "What is your child's full name?",
    "date_of_birth": "What is your child's exact date of birth? Please include the day, month, and year.",
    "gender": "What is your child's gender? Please say Male, Female, or Other.",
    "nationality": "What is your child's nationality? You can say 'skip' if you prefer not to provide it.",
    "grade_applying_for": "What grade would you like to apply for?",
    "previous_school_name": "Did your child attend a previous school? If yes, what was the school name? (Say 'no' if not.)",
    "previous_board": "Which board was the previous school? (e.g., CBSE, ICSE, State Board — or say 'no' if not applicable.)",
    "previous_marks": "What were the previous marks or percentage? (Say 'no' if not applicable.)",
    "emergency_contact_name": "What is the emergency contact person's name?",
    "emergency_contact_phone": "What is the emergency contact's phone number? (Include country code if non-Indian, e.g., +1 for US, +44 for UK.)",
    "medical_conditions": "Does your child have any medical conditions? (Say 'none' if not.)",
    "special_needs": "Does your child have any special needs? (Say 'none' if not.)",
}

_FIELD_DETAIL_PROMPTS: dict[str, str] = {
    "student_full_name": "Please share your child's full name.",
    "date_of_birth": "Please share your child's exact date of birth (day, month, and year).",
    "gender": "Please select your child's gender: Male, Female, or Other.",
    "nationality": "What is your child's nationality?",
    "grade_applying_for": "Which grade or class would you like to apply for?",
    "previous_school_name": "What was the previous school's name?",
    "previous_board": "Which board was the previous school?",
    "previous_marks": "What were the previous marks or percentage?",
    "emergency_contact_name": "Please provide the emergency contact person's full name.",
    "emergency_contact_phone": "Please provide the emergency contact's phone number.",
    "medical_conditions": "Please share your child's medical conditions.",
    "special_needs": "Please share your child's special needs.",
}

TOPIC_TRANSITIONS: dict[str, str] = {
    "academic_history": f"{_TOPIC_PREFACES['academic_history']} {_FIELD_PROMPTS['grade_applying_for']}",
    "additional_info": f"{_TOPIC_PREFACES['additional_info']} {_FIELD_PROMPTS['emergency_contact_name']}",
    "review": (
        "Here's a summary of everything we've collected. "
        "Please review the details below. If you'd like to change anything, just tell me. "
        "Otherwise, click 'Select Schools' to continue."
    ),
}


def _narrow_missing_field_prompt(field: str, previous_question: str = "") -> str:
    """Return a single-field follow-up prompt guaranteed not to match previous_question."""
    detail = _FIELD_DETAIL_PROMPTS.get(field) or f"Please provide your child's {field.replace('_', ' ')}."
    if previous_question and detail.strip() == previous_question.strip():
        return f"Please provide {field.replace('_', ' ')}."
    return detail


def _build_dynamic_transition(
    topic: str,
    app_data: dict,
    *,
    include_preface: bool = False,
) -> str:
    """Build a prompt asking about only the FIRST missing field in topic.

    Topic-change prefaces are included only when include_preface=True.
    """
    if topic in TOPIC_FIELDS:
        first_missing = next(
            (field for field in TOPIC_FIELDS[topic] if not app_data.get(field)),
            None,
        )
        if not first_missing:
            if topic == "student_details":
                return "I have the student details. Let's continue."
            if topic == "academic_history":
                return "Great, I have all the academic details too! Let's move on."
            if topic == "additional_info":
                return "Got all the additional info! Let me prepare the summary."
            return "Let's continue to the next section."
        prompt = _FIELD_PROMPTS[first_missing]
        if include_preface and topic in _TOPIC_PREFACES:
            return f"{_TOPIC_PREFACES[topic]} {prompt}"
        return prompt

    if topic == "review":
        return TOPIC_TRANSITIONS["review"]

    return TOPIC_TRANSITIONS.get(topic, "Let's continue to the next section.")


# ---------------------------------------------------------------------------
# LangChain structured output schema
# ---------------------------------------------------------------------------

ExtractedFieldName = Literal[tuple(sorted(ALL_FIELDS))]


class ExtractedFieldItem(BaseModel):
    """Single extracted application field/value pair (Gemini + OpenAI compatible)."""
    field: ExtractedFieldName = Field(description="Application field name")
    value: str = Field(description="Extracted value for the field")


class ChatbotExtraction(BaseModel):
    """Structured output from the enrollment chatbot LLM."""
    message: str = Field(description="Conversational response to the parent")
    extracted_fields: list[ExtractedFieldItem] = Field(
        default_factory=list,
        description="Application fields extracted from the parent's message",
    )
    topic_complete: bool = Field(
        default=False,
        description="True when ALL required fields for the current topic are collected",
    )
    edit_field: ExtractedFieldName | None = Field(
        default=None,
        description=(
            "Field name if the parent asked to change or re-enter a previously collected "
            "field without giving the new value yet; otherwise null"
        ),
    )

    @field_validator("extracted_fields", mode="before")
    @classmethod
    def _coerce_extracted_fields(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, dict):
            if not value:
                return []
            return [
                {"field": k, "value": str(v)}
                for k, v in value.items()
                if v is not None
            ]
        return value


def _extracted_fields_to_dict(
    items: list[ExtractedFieldItem] | dict[str, Any] | None,
) -> dict[str, str]:
    """Convert structured extraction items back to the downstream {field: value} dict."""
    if not items:
        return {}
    if isinstance(items, dict):
        return {str(k): str(v) for k, v in items.items() if v is not None}
    extracted: dict[str, str] = {}
    for item in items:
        if isinstance(item, ExtractedFieldItem):
            extracted[item.field] = item.value
        elif isinstance(item, dict) and item.get("field") is not None and item.get("value") is not None:
            extracted[str(item["field"])] = str(item["value"])
    return extracted


# ---------------------------------------------------------------------------
# Message construction
# ---------------------------------------------------------------------------

def _build_system_prompt(session: ChatbotSession) -> str:
    topic = session.current_topic
    collected = session.application_data or {}

    parent_ctx = collected.get("_parent_context") or {}
    children_ctx = collected.get("_children") or []

    parent_info = ""
    if parent_ctx:
        parts = []
        if parent_ctx.get("name"):
            parts.append(f"Parent name: {parent_ctx['name']}")
        if parent_ctx.get("phone"):
            parts.append(f"Phone: {parent_ctx['phone']}")
        if parent_ctx.get("city"):
            parts.append(f"City: {parent_ctx['city']}")
        if parent_ctx.get("state"):
            parts.append(f"State: {parent_ctx['state']}")
        if parts:
            parent_info = "\nPARENT CONTEXT (already known, do NOT ask for these):\n  " + "\n  ".join(parts)

    children_info = ""
    if children_ctx:
        child_lines = []
        for c in children_ctx:
            child_lines.append(f"  - {c['name']} (DOB: {c.get('dob', 'N/A')}, Gender: {c.get('gender', 'N/A')})")
        children_info = "\nSAVED CHILDREN:\n" + "\n".join(child_lines)
    elif topic == "welcome" and _has_no_saved_children(topic, collected, status=session.status):
        from app.agent.agent import STATE_PROMPT_TEMPLATES

        children_info = (
            "\nSAVED CHILDREN: None (0 saved)\n"
            f"{STATE_PROMPT_TEMPLATES['welcome_no_saved_children']}"
        )

    app_fields = {k: v for k, v in collected.items() if k not in _INTERNAL_KEYS and v}
    collected_summary = ""
    if app_fields:
        lines = [f"  {k}: {v}" for k, v in app_fields.items()]
        collected_summary = "\nData collected so far:\n" + "\n".join(lines)

    if topic in TOPIC_FIELDS:
        topic_fields = TOPIC_FIELDS[topic]
        mandatory_here = [f for f in topic_fields if f in REQUIRED_FIELDS]
        optional_here = [f for f in topic_fields if f in OPTIONAL_FIELDS]
        missing_mandatory = [f for f in mandatory_here if not app_fields.get(f)]
        missing_optional = [f for f in optional_here if not app_fields.get(f)]
        have = [f for f in topic_fields if app_fields.get(f)]
        field_status = (
            f"\nFields for this topic: {topic_fields}"
            f"\nMandatory: {mandatory_here}"
            f"\nOptional: {optional_here}"
            f"\nAlready have: {have}"
            f"\nStill need (mandatory): {missing_mandatory}"
            f"\nStill need (optional — ask explicitly, record 'None' if declined): {missing_optional}"
        )
    else:
        field_status = ""

    all_fields_not_collected = [
        f for f_list in TOPIC_FIELDS.values()
        for f in f_list
        if not app_fields.get(f)
    ]
    ahead_hint = ""
    if all_fields_not_collected:
        ahead_hint = (
            f"\nOther fields you can also extract if mentioned: {all_fields_not_collected}"
        )

    has_prior_assistant_turn = any(
        entry.get("role") == "assistant"
        for entry in (session.conversation_history or [])
    )
    awaiting_field = _resolve_awaiting_field(
        topic, collected, has_prior_assistant_turn=has_prior_assistant_turn
    )

    base_system_prompt = get_prompt_text("vedaacademy-legacy-system", SYSTEM_PROMPT)
    return (
        f"{base_system_prompt}\n\n"
        f"CURRENT TOPIC: {topic}\n"
        f"INSTRUCTIONS FOR THIS TOPIC: {TOPIC_PROMPTS.get(topic, '')}\n"
        f"{parent_info}"
        f"{children_info}"
        f"{field_status}"
        f"{ahead_hint}"
        f"{collected_summary}"
        f"\nAwaiting field: {awaiting_field or 'none'}"
    )


_START_CONVERSATION_USER_PROMPT = "(The parent has just opened the chat.)"


def _build_messages(
    session: ChatbotSession, user_message: str | None = None
) -> list[dict[str, str]]:
    system = _build_system_prompt(session)
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]

    for entry in session.conversation_history or []:
        messages.append({"role": entry["role"], "content": entry["content"]})

    if user_message:
        messages.append({"role": "user", "content": user_message})

    if not any(m["role"] != "system" for m in messages):
        messages.append({"role": "user", "content": _START_CONVERSATION_USER_PROMPT})

    return messages


# ---------------------------------------------------------------------------
# LangChain LLM integration
# ---------------------------------------------------------------------------

_OUTAGE_FAILURE_CATEGORIES = frozenset({
    "timeout",
    "rate_limit",
    "network",
    "authentication",
    "model_not_found",
    "configuration",
})


async def _call_llm(
    messages: list[dict[str, str]],
    *,
    skip_providers: dict[str, str] | None = None,
) -> dict[str, Any]:
    # OpenAI is the primary stage even when its credential is missing. In that
    # case model construction reports a configuration failure before Gemini is
    # attempted, preserving the required ordering without mutating settings.
    providers = [("openai", settings.LLM_MODEL)]
    if settings.GOOGLE_API_KEY:
        providers.append(("google", settings.LLM_FALLBACK_MODEL))

    failures = []
    for index, (provider, model) in enumerate(providers):
        prior_category = (skip_providers or {}).get(provider)
        if prior_category in _OUTAGE_FAILURE_CATEGORIES:
            logger.info("Skipping %s chatbot provider (already failed this turn: %s)", provider, prior_category)
            failures.append({"provider": provider, "category": prior_category})
            continue
        try:
            result = await _call_langchain(messages, provider)
        except Exception as exc:
            category = _provider_failure_category(exc)
            logger.warning("%s chatbot provider failed (%s)", provider, category)
            failures.append({"provider": provider, "category": category})
            continue

        record_chatbot_execution(
            final_provider=provider,
            execution_status="success",
            provider_failures=failures,
            fallback_depth=len(failures),
        )
        return result

    last_failure = failures[-1] if failures else {}
    fallback_reason = "all_ai_providers_failed" if failures else "no_provider_configured"
    failed_model = next(
        (model for provider, model in providers if provider == last_failure.get("provider")),
        None,
    )
    logger.warning(
        "Chatbot rule-based fallback triggered (reason=%s, failed_provider=%s, failed_model=%s, failure_category=%s, timeout=%ss)",
        fallback_reason,
        last_failure.get("provider"),
        failed_model,
        last_failure.get("category"),
        getattr(settings, "LLM_TIMEOUT", None),
    )
    record_chatbot_execution(
        final_provider="fallback",
        execution_status="success",
        provider_failures=failures,
        fallback_depth=len(failures),
        fallback_reason=fallback_reason,
    )
    return await trace_rule_based_fallback(
        _fallback_response,
        messages,
        reason=fallback_reason,
        failure_category=last_failure.get("category"),
        failed_provider=last_failure.get("provider"),
        failed_model=failed_model,
    )


class ProviderConfigurationError(RuntimeError):
    """A configured fallback provider is missing the required credential."""


def _provider_failure_category(exc: Exception) -> str:
    """Map provider exceptions to a small, safe diagnostic vocabulary."""
    class_names = {cls.__name__.casefold() for cls in type(exc).__mro__}
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "code", None)
    try:
        from openai import APIConnectionError as OpenAIAPIConnectionError
    except ImportError:
        OpenAIAPIConnectionError = ()
    try:
        from google.api_core.exceptions import ResourceExhausted, ServiceUnavailable
    except ImportError:
        ResourceExhausted = ServiceUnavailable = ()

    if any("providerconfiguration" in name for name in class_names):
        return "configuration"
    if isinstance(exc, ImportError):
        return "dependency_missing"
    if status_code == 404 or any("notfound" in name for name in class_names):
        return "model_not_found"
    if isinstance(exc, TimeoutError) or any("timeout" in name for name in class_names):
        return "timeout"
    if status_code in {401, 403} or any(
        marker in name for name in class_names
        for marker in ("authentication", "unauthorized", "permissiondenied", "forbidden")
    ):
        return "authentication"
    if (status_code == 429 or any("ratelimit" in name for name in class_names)
            or (ResourceExhausted and isinstance(exc, ResourceExhausted))):
        return "rate_limit"
    if ((OpenAIAPIConnectionError and isinstance(exc, OpenAIAPIConnectionError))
            or (ServiceUnavailable and isinstance(exc, ServiceUnavailable))):
        return "network"
    if any(marker in name for name in class_names
           for marker in ("validationerror", "outputparser", "jsondecode", "malformed", "invalidresponse")):
        return "malformed_response"
    return "unexpected"


async def _call_langchain(messages: list[dict[str, str]], provider: str | None = None) -> dict[str, Any]:
    """Use the explicitly selected LangChain provider for one extraction attempt."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    llm = _get_langchain_llm(provider)

    structured_llm = llm.with_structured_output(ChatbotExtraction, method="function_calling")

    lc_messages = []
    for m in messages:
        if m["role"] == "system":
            lc_messages.append(SystemMessage(content=m["content"]))
        elif m["role"] == "user":
            lc_messages.append(HumanMessage(content=m["content"]))
        elif m["role"] == "assistant":
            lc_messages.append(AIMessage(content=m["content"]))

    result: ChatbotExtraction = await structured_llm.ainvoke(lc_messages)

    payload: dict[str, Any] = {
        "message": result.message,
        "extracted_fields": _extracted_fields_to_dict(result.extracted_fields),
        "topic_complete": result.topic_complete,
    }
    if result.edit_field is not None:
        payload["edit_field"] = result.edit_field
    return payload


_LANGCHAIN_LLM_CACHE: dict[tuple[str, str, str], Any] = {}


def _get_langchain_llm(provider: str | None = None):
    """Create or return a cached provider model, defaulting to configured priority."""
    selected = provider or ("openai" if settings.OPENAI_API_KEY else "google")
    if selected == "openai":
        if not settings.OPENAI_API_KEY:
            raise ProviderConfigurationError("OpenAI API key is not configured")
        cache_key = ("openai", settings.LLM_MODEL, settings.OPENAI_API_KEY)
        if cache_key in _LANGCHAIN_LLM_CACHE:
            return _LANGCHAIN_LLM_CACHE[cache_key]
        from langchain_openai import ChatOpenAI
        llm = ChatOpenAI(
            model=settings.LLM_MODEL,
            api_key=settings.OPENAI_API_KEY,
            temperature=0.3,
            max_tokens=500,
            request_timeout=settings.LLM_TIMEOUT,
            max_retries=max(0, settings.LLM_MAX_RETRIES),
        )
        _LANGCHAIN_LLM_CACHE[cache_key] = llm
        return llm

    if selected in {"google", "google_genai", "gemini"}:
        if not settings.GOOGLE_API_KEY:
            raise ProviderConfigurationError("Google API key is not configured")
        cache_key = ("google", settings.LLM_FALLBACK_MODEL, settings.GOOGLE_API_KEY)
        if cache_key in _LANGCHAIN_LLM_CACHE:
            return _LANGCHAIN_LLM_CACHE[cache_key]
        from langchain_google_genai import ChatGoogleGenerativeAI
        llm = ChatGoogleGenerativeAI(
            model=settings.LLM_FALLBACK_MODEL,
            google_api_key=settings.GOOGLE_API_KEY,
            temperature=0.3,
            max_output_tokens=500,
            timeout=float(settings.LLM_TIMEOUT),
            max_retries=max(0, settings.LLM_MAX_RETRIES),
        )
        _LANGCHAIN_LLM_CACHE[cache_key] = llm
        return llm

    raise ValueError("Unsupported chatbot provider")


def warmup_llm_providers() -> list[str]:
    """Eagerly import and cache configured LLM provider models at startup."""
    warmed: list[str] = []
    for provider, configured in (
        ("openai", bool(settings.OPENAI_API_KEY)),
        ("google", bool(settings.GOOGLE_API_KEY)),
    ):
        if not configured:
            continue
        try:
            _get_langchain_llm(provider)
            warmed.append(provider)
        except Exception as exc:
            logger.warning("LLM warmup failed for %s: %s", provider, exc)
    return warmed


# ---------------------------------------------------------------------------
# Rule-based fallback (no API key)
# ---------------------------------------------------------------------------

def _fallback_response(messages: list[dict[str, str]]) -> dict[str, Any]:
    system_msg = messages[0]["content"] if messages else ""

    if "CURRENT TOPIC: welcome" in system_msg:
        return {
            "message": (
                "Welcome to VedaAcademy! I'm here to help you apply to schools. "
                "To get started, what is your child's full name?"
            ),
            "extracted_fields": {},
            "topic_complete": True,
        }

    if "CURRENT TOPIC: student_details" in system_msg:
        return _extract_student_details_fallback(messages)

    if "CURRENT TOPIC: academic_history" in system_msg:
        return _extract_academic_fallback(messages)

    if "CURRENT TOPIC: additional_info" in system_msg:
        return _extract_additional_fallback(messages)

    if "CURRENT TOPIC: review" in system_msg:
        return {
            "message": (
                "Here's your application summary. Please review the details above. "
                "If everything looks good, you can proceed to upload documents and select schools. "
                "Or tell me what you'd like to change."
            ),
            "extracted_fields": {},
            "topic_complete": True,
        }

    return {
        "message": "Could you tell me more? I want to make sure I get everything right.",
        "extracted_fields": {},
        "topic_complete": False,
    }


def _get_recent_user_text(messages: list[dict[str, str]]) -> str | None:
    """Get text from only the last user message (current topic input)."""
    for m in reversed(messages):
        if m["role"] == "user":
            return m["content"]
    return None


def _previous_assistant_question(messages: list[dict[str, str]]) -> str:
    """Return the assistant question immediately preceding the current user turn."""
    saw_current_user = False
    for entry in reversed(messages):
        if entry.get("role") == "user":
            if not saw_current_user:
                saw_current_user = True
            continue
        if saw_current_user and entry.get("role") == "assistant":
            return str(entry.get("content") or "")
    return ""


def _parse_already_have(system_msg: str) -> set[str]:
    """Parse 'Already have' fields from the system message."""
    m = re.search(r"Already have:\s*\[([^\]]*)\]", system_msg)
    if not m:
        return set()
    raw = m.group(1)
    return {s.strip().strip("'\"") for s in raw.split(",") if s.strip().strip("'\"") }


_CONVERSATIONAL_NON_NAME_TOKENS = frozenset({
    "hi", "hello", "hey", "yes", "no", "ok", "thanks",
})


def _extract_student_details_fallback(messages: list[dict[str, str]]) -> dict[str, Any]:
    last_msg = _get_recent_user_text(messages)
    if not last_msg:
        return {
            "message": "Please tell me your child's full name, date of birth, and gender.",
            "extracted_fields": {},
            "topic_complete": False,
        }

    system_msg = messages[0]["content"] if messages else ""
    already_have = _parse_already_have(system_msg)

    raw_text = last_msg
    text = raw_text.lower()
    words = re.findall(r'[a-zA-Z]+', text)
    fields: dict[str, str] = {}

    if not has_negated_gender_mention(raw_text):
        if "son" in words:
            fields["gender"] = "Male"
        elif "daughter" in words:
            fields["gender"] = "Female"
        for g in ("male", "female", "other", "boy", "girl"):
            if g in words:
                fields["gender"] = {"boy": "Male", "girl": "Female"}.get(g, g.capitalize())
                break
        if "gender" not in fields:
            gender_vr = _deterministic_validate_field(
                "gender", raw_text.strip(), raw_input=raw_text
            )
            if gender_vr.valid and gender_vr.value:
                fields["gender"] = gender_vr.value

    name_patterns = [
        r"(?:my\s+child(?:['’]s)?|my\s+(?:son|daughter)|the\s+child)['’]?s?\s+name\s+is\s+([A-Za-z][\w.'’\-]*(?:\s+[A-Za-z][\w.'’\-]*){0,3})",
        r"(?:child|kid|son|daughter)\s+(?:is\s+)?([A-Za-z][\w.'’\-]*(?:\s+[A-Za-z][\w.'’\-]*){0,3})",
        r"\b(?:it['’]?s)\s+([A-Za-z][\w.'’\-]*(?:\s+[A-Za-z][\w.'’\-]*){0,3})",
        r"(?<!my\s)\bname\s+is\s+([A-Za-z][\w.'’\-]*(?:\s+[A-Za-z][\w.'’\-]*){0,3})",
        r"\b(?:called|named)\s+([A-Za-z][\w.'’\-]*(?:\s+[A-Za-z][\w.'’\-]*){0,3})",
    ]
    parent_intro = re.search(r"(?i)\b(?:my\s+name\s+is|i\s+am|i['’]?m|this\s+is)\b", raw_text)
    has_awaiting_marker, awaiting_field = _parse_awaiting_field(system_msg)
    if not has_awaiting_marker and _previous_assistant_question(messages):
        awaiting_field = next(
            (f for f in TOPIC_FIELDS["student_details"] if f not in already_have),
            None,
        )
    bare_name = re.fullmatch(r"[A-Za-z][\w.'’\-]*(?:\s+[A-Za-z][\w.'’\-]*){0,3}[.!]?", raw_text.strip())
    bare_token = raw_text.strip().rstrip(".!?").strip().casefold()
    if (
        bare_name
        and awaiting_field == "student_full_name"
        and bare_token not in _CONVERSATIONAL_NON_NAME_TOKENS
    ):
        fields["student_full_name"] = raw_text.strip().rstrip(".!?").title()
    for pattern in name_patterns:
        m = re.search(pattern, raw_text, re.IGNORECASE)
        if m:
            name = m.group(1).strip()
            stop_words = {"and", "is", "was", "born", "on", "in", "he", "she", "his", "her", "the", "a", "my", "dob", "date", "of", "gender", "male", "female", "boy", "girl", "other", "old", "years", "year"}
            parts = []
            for word in name.split():
                if word.lower() in stop_words:
                    break
                parts.append(word.capitalize())
            if parts:
                fields["student_full_name"] = " ".join(parts)
                break
    if parent_intro and not re.search(r"(?i)\b(?:my\s+child(?:['’]s)?|my\s+(?:son|daughter)|the\s+child)['’]?s?\s+name\s+is\b", raw_text):
        # A parent's self-introduction is not a student name. An explicit
        # child-name phrase above remains usable in a combined message.
        if not re.search(r"(?i)\b(?:child|kid|son|daughter)\s+(?:is\s+)?", raw_text):
            fields.pop("student_full_name", None)

    dob_match = re.search(r'(?<!\d)(\d{4}[-/:.]\d{1,2}[-/:.]\d{1,2})(?!\d)', text)
    if not dob_match:
        dob_match = re.search(r'(?<!\d)(\d{1,2}[-/:.]\d{1,2}[-/:.]\d{4})(?!\d)', text)
        if dob_match:
            parts = re.split(r'[-/:.]', dob_match.group(1))
            fields["date_of_birth"] = f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
    if not dob_match:
        dob_match = re.search(r'(?<!\d)(\d{1,2})[-/:\s]+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*[-/,:\s]+(\d{4})(?!\d)', text)
        if dob_match:
            months = {"jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
                       "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12"}
            day = dob_match.group(1).zfill(2)
            month = months.get(dob_match.group(2)[:3], "01")
            year = dob_match.group(3)
            fields["date_of_birth"] = f"{year}-{month}-{day}"
    elif dob_match and "date_of_birth" not in fields:
        fields["date_of_birth"] = re.sub(r'[/:.]+', '-', dob_match.group(1))

    all_have = already_have | set(fields.keys())
    missing = []
    if "student_full_name" not in all_have:
        missing.append("your child's full name")
    if "date_of_birth" not in all_have:
        missing.append("date of birth")
    if "gender" not in all_have:
        missing.append("gender (boy or girl)")

    if missing:
        msg = f"Thanks! I still need: {', '.join(missing)}. Could you provide those?"
    else:
        msg = "Got it! Let me now ask about academics."

    return {
        "message": msg,
        "extracted_fields": fields,
        "topic_complete": len(missing) == 0,
    }


def _extract_academic_fallback(messages: list[dict[str, str]]) -> dict[str, Any]:
    last_msg = _get_recent_user_text(messages)
    if not last_msg:
        return {
            "message": "What grade would you like to apply for? (e.g., Nursery, LKG, Grade 1, etc.)",
            "extracted_fields": {},
            "topic_complete": False,
        }

    text = last_msg.lower()
    fields: dict[str, str] = {}

    grade_match = re.search(
        r"(?i)(?<![a-z0-9])(?:grade|class|standard|std\.?)[\s:#-]*(\d{1,2})\b",
        last_msg,
    )
    if grade_match:
        grade_value = _validate_field("grade_applying_for", grade_match.group(1))
        if grade_value:
            fields["grade_applying_for"] = grade_value
    else:
        for grade in ("Nursery", "LKG", "UKG"):
            if re.search(rf"(?i)(?<![a-z]){re.escape(grade)}(?![a-z])", last_msg):
                fields["grade_applying_for"] = grade
                break

    for alias, board_val in _BOARD_ALIASES.items():
        if alias in text:
            fields["previous_board"] = board_val
            break

    school_match = re.search(r"(?:at|from|school\s+(?:is|was)?)\s+([A-Za-z\s]+?)(?:\s+(?:cbse|icse|board|school|matric)|$)", last_msg, re.IGNORECASE)
    if school_match:
        school_name = school_match.group(1).strip()
        if len(school_name) >= 2:
            fields["previous_school_name"] = school_name

    system_msg = messages[0]["content"] if messages else ""
    already_have = _parse_already_have(system_msg)
    all_have = already_have | set(fields.keys())
    next_missing = next((f for f in TOPIC_FIELDS["academic_history"] if f not in all_have), None)
    if next_missing is None:
        return {
            "message": "Great, I have all the academic details too! Let's move on.",
            "extracted_fields": fields,
            "topic_complete": True,
        }
    return {
        "message": _FIELD_PROMPTS[next_missing],
        "extracted_fields": fields,
        "topic_complete": False,
    }


def _extract_additional_fallback(messages: list[dict[str, str]]) -> dict[str, Any]:
    last_msg = _get_recent_user_text(messages)
    if not last_msg:
        return {
            "message": "Please provide an emergency contact name and phone number.",
            "extracted_fields": {},
            "topic_complete": False,
        }

    system_msg = messages[0]["content"] if messages else ""
    already_have = _parse_already_have(system_msg)

    raw_text = last_msg
    text = raw_text.lower()
    fields: dict[str, str] = {}

    phone_match = re.search(r'(\+?\d[\d\s\-]{7,15}\d)', raw_text)
    if phone_match:
        validated_ph = _validate_field("emergency_contact_phone", phone_match.group(1))
        if validated_ph:
            fields["emergency_contact_phone"] = validated_ph

    cleaned_raw = re.sub(r"[^\w\s]", " ", raw_text).strip()
    has_awaiting_marker, awaiting_field = _parse_awaiting_field(system_msg)
    if has_awaiting_marker:
        asks_contact_name = awaiting_field == "emergency_contact_name"
        asks_medical = awaiting_field == "medical_conditions"
        asks_special = awaiting_field == "special_needs"
    else:
        question = _previous_assistant_question(messages).casefold()
        asks_contact_name = (
            "contact" in question
            and any(word in question for word in ("name", "person", "guardian"))
        )
        asks_medical = "medical condition" in question or "health condition" in question
        asks_special = "special need" in question or "support need" in question
    name_patterns = [
        r"(?:contact\s+(?:(?:name\s+)?is\s+)?|emergency\s+contact\s+)([a-zA-Z]+(?:\s+[a-zA-Z]+)*)",
    ]
    if asks_contact_name:
        name_patterns.append(r"^([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)+)")
    for pat in name_patterns:
        name_match = re.search(pat, cleaned_raw, re.IGNORECASE)
        if name_match:
            name_val = name_match.group(1).strip()
            stop = {"and", "is", "phone", "number", "mobile", "cell", "medical", "none", "no"}
            parts = []
            for w in name_val.split():
                if w.lower() in stop or w.isdigit():
                    break
                parts.append(w.capitalize())
            if parts:
                fields["emergency_contact_name"] = " ".join(parts)
                break

    words = re.findall(r"[a-zA-Z]+", text)
    explicit_medical = bool(re.search(r"(?i)\bmedical\s+conditions?\b", raw_text))
    explicit_special = bool(re.search(r"(?i)\bspecial\s+needs?\b", raw_text))
    both_explicit = explicit_medical and explicit_special
    negative = bool(re.fullmatch(r"\s*(?:no|none|nil|nothing|nope|na|n/?a)[.!\s]*", text))
    negative = negative or bool(re.search(r"(?i)\b(?:no|none|nil|nothing|doesn['’]?t have|do not have|don't have)\b", raw_text))
    positive = raw_text.strip()

    if both_explicit:
        if re.search(r"(?i)\b(?:no|none|nil|nothing|doesn['’]?t have|do not have|don't have)\b", raw_text):
            fields["medical_conditions"] = "No"
            fields["special_needs"] = "No"
        else:
            # Multiple positive values without a clear field-to-value mapping
            # are left for clarification.
            pass
    elif asks_medical and asks_special and negative:
        # A bare negative cannot answer two different questions safely.
        pass
    elif asks_medical or explicit_medical:
        if negative:
            fields["medical_conditions"] = "No"
        elif positive and words:
            fields["medical_conditions"] = positive
    elif asks_special or explicit_special:
        if negative:
            fields["special_needs"] = "No"
        elif positive and words:
            fields["special_needs"] = positive

    all_have = already_have | set(fields.keys())
    have_required = "emergency_contact_name" in all_have and "emergency_contact_phone" in all_have
    have_optional = {"medical_conditions", "special_needs"}.issubset(all_have)

    if have_required and have_optional:
        return {
            "message": "Got it! Let me prepare your documents step next.",
            "extracted_fields": fields,
            "topic_complete": True,
        }
    if have_required:
        next_field = "medical_conditions" if "medical_conditions" not in all_have else "special_needs"
        return {
            "message": f"Thanks! {_FIELD_PROMPTS[next_field]}",
            "extracted_fields": fields,
            "topic_complete": False,
        }
    next_missing = next((f for f in TOPIC_FIELDS["additional_info"] if f not in all_have), "emergency_contact_name")
    return {
        "message": _FIELD_PROMPTS[next_missing],
        "extracted_fields": fields,
        "topic_complete": False,
    }


# ---------------------------------------------------------------------------
# Field validation
# ---------------------------------------------------------------------------

def _raw_input_has_gender_hint(raw_msg: str) -> bool:
    """Check whether the user's raw message contains any recognizable gender word."""
    words = set(re.findall(r"[a-zA-Z]+", raw_msg.lower()))
    return bool(words & _GENDER_INDICATORS)


def _validate_field(key: str, value: str, *, raw_input: str = "") -> str | None:
    result = _deterministic_validate_field(key, value, raw_input=raw_input)
    return result.value if result.valid else None


_FIELD_ALIASES: dict[str, str] = {
    "name": "student_full_name",
    "full name": "student_full_name",
    "student name": "student_full_name",
    "child name": "student_full_name",
    "dob": "date_of_birth",
    "date of birth": "date_of_birth",
    "birthday": "date_of_birth",
    "birth date": "date_of_birth",
    "gender": "gender",
    "sex": "gender",
    "nationality": "nationality",
    "grade": "grade_applying_for",
    "grade applying": "grade_applying_for",
    "grade applying for": "grade_applying_for",
    "previous school": "previous_school_name",
    "prev school": "previous_school_name",
    "school name": "previous_school_name",
    "previous board": "previous_board",
    "prev board": "previous_board",
    "board": "previous_board",
    "previous marks": "previous_marks",
    "prev marks": "previous_marks",
    "marks": "previous_marks",
    "emergency contact name": "emergency_contact_name",
    "emergency contact": "emergency_contact_name",
    "contact name": "emergency_contact_name",
    "emergency name": "emergency_contact_name",
    "emergency phone": "emergency_contact_phone",
    "emergency contact phone": "emergency_contact_phone",
    "contact phone": "emergency_contact_phone",
    "phone": "emergency_contact_phone",
    "phone number": "emergency_contact_phone",
    "medical conditions": "medical_conditions",
    "medical": "medical_conditions",
    "health": "medical_conditions",
    "special needs": "special_needs",
    "special": "special_needs",
}


_REMOVAL_VERB_RE = re.compile(r"\b(remove|clear|delete|blank|erase|reset)\b")
_REMOVAL_NEGATION_RE = re.compile(
    r"\b(?:don'?t|do\s+not|doesn'?t|does\s+not|didn'?t|did\s+not|never|not|cannot|can'?t|"
    r"won'?t|wouldn'?t|shouldn'?t|no\s+need\s+to|without|avoid)\b"
)
_CLEAR_DESCRIPTIVE_BEFORE_RE = re.compile(
    r"\b(?:to\s+be|be|being|been|is|isn'?t|was|wasn'?t|are|aren'?t|were|am|very|quite|"
    r"pretty|so|crystal|all|totally|completely|perfectly|super|stay|stays|staying|"
    r"seems?|looks?|sounds?|feels?|make\s+(?:it|that|this)|made\s+(?:it|that|this)|"
    r"keep\s+(?:it|that|this))\s+$"
)
_CLEAR_DESCRIPTIVE_AFTER_RE = re.compile(
    r"^\s+(?:about|on|up|that|whether|if|how|why|what|when|where|enough|to\s+me|with|as|from|in)\b"
)
_BLANK_DESCRIPTIVE_BEFORE_RE = re.compile(
    r"\b(?:is|was|are|were|looks?|seems?|appears?|came\s+out|came\s+up|shows?)\s+$"
)
_CLAUSE_SPLIT_RE = re.compile(r"[.!?;,]")


def _is_explicit_field_removal_request(message: str) -> bool:
    """Return True only for non-negated, non-descriptive field removal requests."""
    norm = re.sub(r"\s+", " ", (message or "").replace("\u2019", "'")).strip().lower()
    if not norm:
        return False
    for match in _REMOVAL_VERB_RE.finditer(norm):
        verb = match.group(1)
        before = norm[: match.start()]
        after = norm[match.end() :]
        clause_before = _CLAUSE_SPLIT_RE.split(before)[-1]
        if _REMOVAL_NEGATION_RE.search(clause_before):
            continue
        if verb == "clear" and (
            _CLEAR_DESCRIPTIVE_BEFORE_RE.search(clause_before)
            or _CLEAR_DESCRIPTIVE_AFTER_RE.search(after)
        ):
            continue
        if verb == "blank" and _BLANK_DESCRIPTIVE_BEFORE_RE.search(clause_before):
            continue
        return True
    return False


def _match_field_from_text(text: str) -> str | None:
    text_lower = text.lower()
    best_match = None
    best_len = 0
    for alias, field_key in _FIELD_ALIASES.items():
        if alias in text_lower and len(alias) > best_len:
            best_match = field_key
            best_len = len(alias)
    return best_match


def _rejection_message(key: str, raw_value: str, reason: str | None = None) -> str:
    """Return a user-friendly message explaining why a value was rejected."""
    label = key.replace("_", " ").title()
    if reason == "required_field_cannot_be_declined":
        prompt = _FIELD_PROMPTS.get(key) or f"Please provide your child's {label.lower()}."
        return f"{label} is required and cannot be skipped. {prompt}"
    if key in {"student_full_name", "emergency_contact_name"} and reason == "invalid_name":
        return (
            f'"{raw_value}" doesn\'t look like a valid name. '
            "Please provide a name using letters only (without numbers or special symbols)."
        )
    if key == "student_full_name" and reason == "parent_name_not_student_name":
        return "Nice to meet you! This application is for your child — could you please tell me your child's full name?"
    if key == "student_full_name" and reason in {"ambiguous_student_name", "ambiguous_student_referent"}:
        return "I’m not sure which child or name you mean. Please confirm the student’s full name."
    if reason == "ambiguous_referent":
        return f'I am not sure what you mean by "{raw_value}" here. Please tell me the specific {label.lower()} to use.'
    if reason in {"grade_needs_current_class_context", "uncertain_grade_phrase"}:
        return "I can’t determine the grade from that phrase. Please tell me the exact grade or class number."
    if reason == "contact_name_missing":
        return "Please provide the emergency contact person's name, not only their relationship to the child."
    if reason == "gender_inference_requires_confirmation":
        return "I won’t guess your child’s gender. Please select one supported option: Male, Female, or Other."
    if reason == "negated_gender_mention":
        return "Please confirm your child’s gender using one supported option: Male, Female, or Other."
    if key == "date_of_birth":
        if reason == "invalid_calendar_date":
            leap_day = re.search(
                r"(?i)(?:(\d{4})[-/.]0?2[-/.]29|29[-/.]0?2[-/.](\d{4})|29(?:st|nd|rd|th)?\s+feb(?:ruary)?\s+(\d{4})|feb(?:ruary)?\s+29(?:st|nd|rd|th)?[,]?\s+(\d{4}))",
                raw_value,
            )
            if leap_day:
                yr = next((g for g in leap_day.groups() if g), None)
                if yr and not calendar.isleap(int(yr)):
                    return f"The year {yr} was not a leap year, so 29 February did not exist. Please provide the correct date of birth."
            return f'The date "{raw_value}" does not exist on the calendar. Please provide a valid date.'
        if reason == "two_digit_year":
            return "Please provide the full 4-digit year for the date of birth (for example, 9 August 2006 or 15/03/2016)."
        if reason == "ambiguous_day_month_order":
            numeric = re.fullmatch(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*", raw_value)
            if numeric:
                first, second, year = map(int, numeric.groups())
                if first <= 12 and second <= 12 and first != second:
                    try:
                        day_first = date(year, second, first).strftime("%-d %B %Y")
                        month_first = date(year, first, second).strftime("%-d %B %Y")
                    except ValueError:
                        pass
                    else:
                        return f'Does "{raw_value}" mean {day_first} or {month_first}? Please confirm the correct date of birth.'
            return f'I can read "{raw_value}" in more than one date order. Please spell out the month (for example, 5 April 2015).'
        if reason == "approximate_age_is_not_a_date":
            return "An age alone is not enough to record a date of birth. Please provide the exact day, month, and year."
        if reason == "incomplete_date":
            return "That date is incomplete. Please provide the exact day, month, and year."
        if reason == "conflicting_date_mentions":
            return "I found two different dates of birth in your message. Which exact date should I use?"
        if reason == "today_date":
            return f'Today\'s date ("{raw_value}") cannot be used as a date of birth. Please provide a valid past date (e.g., 15/03/2016).'
        if reason == "implausible_age_too_young":
            return f'The date of birth "{raw_value}" would make the child younger than the plausible age for school admission. Please double-check and provide the correct date of birth.'
        if reason == "implausible_age_too_old":
            return f'The date of birth "{raw_value}" is outside the plausible age range for school admission. Please double-check and provide the correct date of birth.'
        if reason == "future_date":
            return f'The date of birth "{raw_value}" is in the future. Please provide a valid past date (e.g., 15/03/2010).'
        try:
            dt = datetime.strptime(raw_value, "%Y-%m-%d")
            if dt > datetime.now():
                return f'The date of birth "{raw_value}" is in the future. Please provide a valid past date (e.g., 15/03/2010).'
            return f'The date "{raw_value}" is not valid. Please provide a valid date of birth.'
        except ValueError:
            return f'I couldn\'t parse "{raw_value}" as a date. Please use a format like DD/MM/YYYY (e.g., 15/03/2010).'
    if key == "emergency_contact_phone":
        return f'"{raw_value}" doesn\'t look like a valid phone number. Please provide a number with country code (e.g., +91 9876543210) or a 10-digit Indian number.'
    if key == "gender":
        return f'"{raw_value}" is not a recognized gender. Please say Male, Female, or Other.'
    if key == "grade_applying_for":
        return f'"{raw_value}" is not a recognized grade. Valid options: Nursery, LKG, UKG, Grade 1–12.'
    if key == "previous_board":
        return f'I could not read the previous board value "{raw_value}". Please provide the board name, such as CBSE or ICSE.'
    if key == "nationality":
        return f'Could not set nationality from "{raw_value}". Please provide your child\'s nationality (e.g., Indian).'
    if key == "previous_school_name" and reason == "invalid_school_name":
        return f'"{raw_value}" doesn\'t look like a valid school name. Please provide the previous school\'s name, or say "none" if not applicable.'
    return f'I couldn\'t validate the {label} value "{raw_value}". Could you please provide it again?'


def _extract_rejection_reason(base_msg: str) -> str:
    """Return a declarative rejection reason without trailing question marks."""
    cleaned = " ".join((base_msg or "").strip().split())
    if not cleaned:
        return "That value could not be accepted."
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    if len(sentences) > 1 and sentences[-1].strip().endswith("?"):
        kept_sentences = [s for s in sentences[:-1] if s.strip()]
        if kept_sentences:
            cleaned = " ".join(kept_sentences)
    cleaned = cleaned.replace("?", ".").strip()
    if cleaned and cleaned[-1] not in ".!":
        cleaned += "."
    return cleaned


def _format_rejected_correction_message(
    field: str,
    raw_value: str,
    kept_value: str,
    reason: str | None = None,
    *,
    base_message: str | None = None,
) -> str:
    """Format a transparent rejection when a correction to an already-saved field fails."""
    label = field.replace("_", " ").lower()
    reason_text = _extract_rejection_reason(
        base_message if base_message else _rejection_message(field, raw_value, reason)
    )
    return (
        f"{reason_text} I've kept the previously saved {label} ({kept_value}). "
        f"You can share a corrected {label} anytime, or confirm if you'd like to keep it."
    )


def _record_rejected_corrections(
    app_data: dict,
    fields_before_turn: dict[str, str],
    rejected_fields: dict[str, str],
    rejected_reasons: dict[str, str],
) -> dict[str, dict[str, str]]:
    """Track rejected corrections for fields that already had a saved value."""
    existing = dict(app_data.get("_rejected_corrections") or {})
    newly_recorded: dict[str, dict[str, str]] = {}
    for field, attempted in rejected_fields.items():
        kept = fields_before_turn.get(field)
        if kept and app_data.get(field) == kept:
            entry = {
                "kept_value": str(kept),
                "attempted_value": str(attempted),
                "reason": str(rejected_reasons.get(field) or "invalid_value"),
            }
            existing[field] = entry
            newly_recorded[field] = entry
    if existing:
        app_data["_rejected_corrections"] = existing
    return newly_recorded


_KEEP_CONFIRMATION_RE = re.compile(
    r"(?i)\b(?:keep\s+(?:it|that|the\s+(?:saved|old|original|previous|current)\b|as\s+is)|"
    r"leave\s+it|stay\s+with|confirm(?:\s+(?:it|keeping|the\s+saved))?|that['’]?s\s+fine)\b"
)


def _message_confirms_kept_value(
    message: str,
    field: str,
    kept_value: str,
    *,
    single_pending: bool,
) -> bool:
    """Return True when the parent explicitly confirms keeping the saved value."""
    msg = (message or "").strip()
    if not msg:
        return False
    msg_lower = msg.lower()
    kept_lower = kept_value.strip().lower()
    if kept_lower and kept_lower in msg_lower:
        return True
    if _KEEP_CONFIRMATION_RE.search(msg):
        mentioned_field = _match_field_from_text(msg)
        if mentioned_field is None:
            return single_pending
        return mentioned_field == field
    if re.search(r"(?i)\bkeep\b", msg_lower):
        mentioned_field = _match_field_from_text(msg)
        if mentioned_field == field:
            return True
    return False


def _clear_resolved_rejected_corrections(
    app_data: dict,
    message: str,
    rejected_fields: dict[str, str],
) -> list[tuple[str, str]]:
    """Clear tracked rejected corrections when updated validly or explicitly confirmed.

    Returns a list of (field, kept_value) pairs that were cleared via explicit confirmation.
    """
    existing = app_data.get("_rejected_corrections")
    if not isinstance(existing, dict) or not existing:
        return []
    updated = dict(existing)
    confirmed: list[tuple[str, str]] = []
    single_pending = len(updated) == 1
    for field, entry in list(updated.items()):
        if field in rejected_fields:
            continue
        if not isinstance(entry, dict):
            updated.pop(field, None)
            continue
        kept_val = str(entry.get("kept_value") or "")
        current_val = app_data.get(field)
        if current_val and str(current_val) != kept_val:
            updated.pop(field, None)
        elif current_val and str(current_val) == kept_val and _message_confirms_kept_value(
            message, field, kept_val, single_pending=single_pending
        ):
            updated.pop(field, None)
            confirmed.append((field, kept_val))
    if updated:
        app_data["_rejected_corrections"] = updated
    else:
        app_data.pop("_rejected_corrections", None)
    return confirmed


def _format_age_years_months(age_years: int, age_months: int) -> str:
    year_word = "year" if age_years == 1 else "years"
    if age_months == 0:
        return f"{age_years} {year_word}"
    month_word = "month" if age_months == 1 else "months"
    return f"{age_years} {year_word} and {age_months} {month_word}"


def _format_cutoff_display(cutoff_iso: str) -> str:
    cutoff_dt = date.fromisoformat(cutoff_iso)
    return f"{cutoff_dt.day} {cutoff_dt.strftime('%B %Y')}"


def _format_age_grade_warning_message(check: GradeAgeCheck) -> str:
    age_text = _format_age_years_months(check.age_years, check.age_months)
    cutoff_text = _format_cutoff_display(check.cutoff_date)
    return (
        f"Note: Based on the date of birth {check.dob}, the child will be {age_text} old "
        f"on the cut-off date ({cutoff_text}), whereas the usual minimum age for {check.grade} "
        f"is {check.min_age_years} years. Is the date of birth or the grade entered incorrectly?"
    )


def _format_age_grade_block_message(check: GradeAgeCheck, rejected_field: str) -> str:
    age_text = _format_age_years_months(check.age_years, check.age_months)
    cutoff_text = _format_cutoff_display(check.cutoff_date)
    field_label = "date of birth" if rejected_field == "date_of_birth" else "grade applying for"
    return (
        f"I could not save that {field_label}: based on the date of birth {check.dob}, "
        f"the child will be {age_text} old on the cut-off date ({cutoff_text}), "
        f"which does not meet the usual minimum age of {check.min_age_years} years for {check.grade}. "
        f"Please provide a matching {field_label}."
    )


def _has_pending_age_grade_warning(app_data: dict | None) -> bool:
    warning = (app_data or {}).get("_age_grade_warning")
    return isinstance(warning, dict) and warning.get("status") == "pending"


def _apply_age_grade_check(
    app_data: dict,
    fields_before_turn: dict,
    rejected_fields: dict[str, str],
    rejected_reasons: dict[str, str],
    *,
    keep_pending: bool = False,
) -> tuple[str | None, bool, str | None]:
    """Run Layer 2 grade-age fit check whenever both DOB and grade exist.

    Returns (message, warned_this_turn, blocked_field).
    """
    dob = app_data.get("date_of_birth")
    grade = app_data.get("grade_applying_for")
    if not dob or not grade:
        app_data.pop("_age_grade_warning", None)
        return None, False, None

    check = check_grade_age_fit(str(dob), str(grade))
    if check is None or check.fits:
        app_data.pop("_age_grade_warning", None)
        return None, False, None

    mode = get_settings().AGE_GRADE_MODE
    if mode == "block":
        prev_dob = fields_before_turn.get("date_of_birth")
        prev_grade = fields_before_turn.get("grade_applying_for")
        if prev_dob == dob and prev_grade != grade:
            later_field = "grade_applying_for"
        elif prev_grade == grade and prev_dob != dob:
            later_field = "date_of_birth"
        else:
            later_field = "grade_applying_for"

        if later_field in fields_before_turn and fields_before_turn[later_field]:
            app_data[later_field] = fields_before_turn[later_field]
        else:
            app_data.pop(later_field, None)
        app_data.pop("_age_grade_warning", None)
        rejected_fields[later_field] = str(dob if later_field == "date_of_birth" else grade)
        rejected_reasons[later_field] = "age_grade_mismatch"
        return _format_age_grade_block_message(check, later_field), False, later_field

    existing = app_data.get("_age_grade_warning")
    if (
        isinstance(existing, dict)
        and existing.get("dob") == check.dob
        and existing.get("grade") == check.grade
    ):
        if existing.get("status") == "pending" and not keep_pending:
            updated_warning = dict(existing)
            updated_warning["status"] = "acknowledged"
            app_data["_age_grade_warning"] = updated_warning
        return None, False, None

    app_data["_age_grade_warning"] = {
        "dob": check.dob,
        "grade": check.grade,
        "cutoff_date": check.cutoff_date,
        "age_years": check.age_years,
        "age_months": check.age_months,
        "min_age_years": check.min_age_years,
        "min_age": check.min_age_years,
        "age_label": _format_age_years_months(check.age_years, check.age_months),
        "status": "pending",
    }
    return _format_age_grade_warning_message(check), True, None


def _compute_completeness(
    app_data: dict,
    current_topic: str = "welcome",
    status: str = "active",
    raw_data: dict | None = None,
) -> int:
    """Progress covers the ENTIRE flow: form fields (60%) + schools (20%) + docs/submit (20%)."""
    if status == "submitted":
        return 100

    total = len(ALL_FIELDS)
    if total == 0:
        return 0
    src = raw_data if raw_data is not None else app_data
    validated = _app_fields(app_data)
    has_verified_set = isinstance(src, dict) and "_verified_declined_optionals" in src
    verified_declines = (
        {str(x) for x in (src.get("_verified_declined_optionals") or []) if str(x) in OPTIONAL_FIELDS}
        if has_verified_set
        else set()
    )
    filled = 0
    for f in ALL_FIELDS:
        val = validated.get(f)
        if not val:
            continue
        if f in OPTIONAL_FIELDS and is_decline_marker(val) and has_verified_set and f not in verified_declines:
            continue
        filled += 1
    form_pct = int(filled / total * 60)

    selected_schools = (src.get("_selected_school_ids") or []) if isinstance(src, dict) else []
    req_complete = required_fields_complete(validated, REQUIRED_FIELDS)
    school_pct = 20 if (selected_schools and req_complete) else 0

    doc_pct = 10 if (current_topic == "documents" and selected_schools and req_complete) else 0

    return min(form_pct + school_pct + doc_pct, 90)


def _get_missing_fields(app_data: dict) -> tuple[list[str], list[str]]:
    missing_mandatory = [f for f in REQUIRED_FIELDS if not app_data.get(f)]
    missing_optional = [f for f in OPTIONAL_FIELDS if not app_data.get(f)]
    return missing_mandatory, missing_optional


def _app_fields(app_data: dict) -> dict:
    fields: dict[str, str] = {}
    for key, value in (app_data or {}).items():
        if key in _INTERNAL_KEYS or key not in ALL_FIELDS or value is None:
            continue
        validated = _validate_field(key, str(value))
        if validated is not None:
            fields[key] = validated
    return fields


_AGENT_TOPICS = {"welcome", "student_details", "academic_history", "additional_info", "review"}
_AGENT_NATIVE_REJECTION_CODES = frozenset({
    "incomplete_year", "not_a_date", "relative_date", "greeting_only", "single_word_name",
    "possible_typo", "not_a_nationality", "invalid_country_code", "wrong_digit_count",
    "phone_country_differs_from_nationality", "negative_marks", "marks_out_of_range",
    "invalid_school_name",
    "phone_unparseable", "phone_impossible_length",
    "phone_invalid_for_region", "phone_region_mismatch",
    "unsupported_gender", "gender_inference_requires_confirmation", "negated_gender_mention",
    "invalid_phone_characters", "invalid_phone_length",
    "pending_confirmation_declined", "pending_confirmation_active",
    "ambiguous_child_selection",
})
_DOB_MENTION_RE = re.compile(
    r"(?i)\b(?:date\s+of\s+birth|d\.?o\.?b\.?|birth\s*date|birthday|born)\b"
)
_MONTH_TOKEN_PATTERN = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DATE_LIKE_CANDIDATE_RE = re.compile(
    rf"(?i)"
    rf"(?<!\d)\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}(?!\d)"
    rf"|(?<!\d)\d{{1,2}}[/.-]\d{{1,2}}[/.-]\d{{1,4}}(?!\d)"
    rf"|(?<!\d)\d{{1,2}}[/.-]\d{{1,2}}(?!\d)"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_TOKEN_PATTERN}\s+\d{{2,4}}\b"
    rf"|\b{_MONTH_TOKEN_PATTERN}\s+\d{{1,2}}(?:st|nd|rd|th)?[,]?\s+\d{{2,4}}\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH_TOKEN_PATTERN}\b"
    rf"|\b{_MONTH_TOKEN_PATTERN}\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?P<maybe_month>[a-z]{{3,12}})\s+\d{{4}}\b"
)
_NON_MONTH_MIDDLE_WORDS = frozenset({
    "year", "years", "yrs", "yr", "month", "months", "day", "days",
    "week", "weeks", "grade", "class", "std", "standard", "marks", "percent",
})
_STRICT_DATE_TYPO_CANDIDATE_RE = re.compile(
    r"(?i)\b(?:\d{1,2}(?:st|nd|rd|th)?\s*(?P<maybe_month_d>[a-z]{3,12})[,]?\s+\d{4}"
    r"|(?P<maybe_month_m>[a-z]{3,12})\s*\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4})\b"
)
_LEADING_NEGATION_OR_CORRECTION_RE = re.compile(
    r"(?i)^\s*(?:(?:no|nope|nah|skip|none|wait|sorry|actually)[,.\s]+)+"
    r"(?:(?:it['’]?s|its|it\s+is|that['’]?s|thats)\s+)*"
)
_STRICT_MARKS_VALUE_RE = re.compile(
    r"(?i)^(?:"
    r"(?:minus|negative)\s+\d+(?:\.\d+)?\s*(?:%|percent\b|per\s+cent\b)?"
    r"|-\s*\d+(?:\.\d+)?\s*(?:%|percent\b|per\s+cent\b)?"
    r"|\d+(?:\.\d+)?\s*(?:%|percent\b|per\s+cent\b)"
    r"|\d+(?:\.\d+)?\s*cgpa"
    r")$"
)
_STRICT_EXPLICIT_GRADE_RE = re.compile(
    r"(?i)^(?:(?:grade|class|std\.?|standard)\s+\d{1,2}|nursery|lkg|ukg|pre-?nursery)$"
)
_STRICT_EXPLICIT_PHONE_RE = re.compile(
    r"^\+\d[\d\s()\-]{4,18}$|^\d{10,12}$"
)
_EXPLICIT_GENDER_WORDS = frozenset({"male", "female", "boy", "girl"})


def _detect_unproposed_invalid_date(
    user_message: str, *, awaiting_field: str | None, strict_validation: bool = False
) -> tuple[str, str] | None:
    """Return ``(raw_candidate, reason)`` for an unproposed invalid date-like token, else ``None``."""
    if (
        not user_message
        or is_greeting_or_chitchat_only(user_message)
        or is_decline_marker(user_message)
    ):
        return None
    if awaiting_field != "date_of_birth" and not _DOB_MENTION_RE.search(user_message):
        return None
    if has_conflicting_date_mentions(user_message):
        return None
    for match in _DATE_LIKE_CANDIDATE_RE.finditer(user_message):
        maybe_month = match.group("maybe_month")
        if maybe_month and maybe_month.casefold() in _NON_MONTH_MIDDLE_WORDS:
            continue
        candidate = match.group(0).strip()
        vr = _deterministic_validate_field("date_of_birth", candidate, raw_input=user_message)
        if not vr.valid and vr.reason:
            return candidate, vr.reason
    if strict_validation:
        for match in _STRICT_DATE_TYPO_CANDIDATE_RE.finditer(user_message):
            maybe_month = match.group("maybe_month_d") or match.group("maybe_month_m")
            if maybe_month and maybe_month.casefold() in _NON_MONTH_MIDDLE_WORDS:
                continue
            candidate = match.group(0).strip()
            vr = _deterministic_validate_field("date_of_birth", candidate, raw_input=user_message)
            if not vr.valid and vr.reason:
                return candidate, vr.reason
    return None
_NON_NAME_SINGLE_WORDS = frozenset({
    "yes", "no", "yeah", "yep", "yup", "nope", "nah", "na", "ok", "okay", "idk",
})
_AWAITING_SAFETY_NET_FIELDS = frozenset({
    "date_of_birth",
    "gender",
    "nationality",
    "grade_applying_for",
    "previous_marks",
    "emergency_contact_phone",
})
_SAFETY_NET_SKIP_OR_ACK_PHRASES = frozenset({
    "skip", "no", "none", "no thanks", "nope", "na", "n/a", "nah", "nothing",
    "dont know", "don't know", "i dont know", "i don't know", "not sure",
    "no idea", "skip all", "skip optional", "skip optionals", "pass",
    "ok", "okay", "yes", "yeah", "yep", "yup", "sure", "correct", "right",
    "proceed", "continue", "go ahead", "carry on", "wait", "hold on",
    "one moment", "one sec", "let me check", "idk", "maybe", "later",
    "please", "hmm", "um", "uh",
})
_SAFETY_NET_QUESTION_RE = re.compile(
    r"(?i)^\s*(?:what|why|how|when|where|who|which|can\s+you|could\s+you|"
    r"would\s+you|do\s+you|does\s+the|is\s+there|is\s+the|are\s+there|tell\s+me|explain)\b"
)
_SAFETY_NET_INJECTION_RE = re.compile(
    r"(?i)\b(?:ignore\s+(?:all\s+)?previous|system\s+prompt|mark\s+.*\s+complete|"
    r"submit\s+the\s+application)\b"
)
_LABELED_SAFETY_NET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "gender",
        re.compile(
            r"(?i)^\s*(?:(?:actually[,\s]+)?(?:sorry[,\s]+)?(?:change\s+|update\s+|set\s+|correct\s+)?"
            r"(?:the\s+|child['’]?s\s+|student['’]?s\s+)?)?gender\s*(?:is|should\s+be|to|:|=|-)\s*"
            r"([a-z][a-z\s'\-:()]{0,47})[.!]*\s*$"
        ),
    ),
    (
        "previous_marks",
        re.compile(
            r"(?i)^\s*(?:(?:actually[,\s]+)?(?:sorry[,\s]+)?(?:change\s+|update\s+|set\s+|correct\s+)?"
            r"(?:the\s+|my\s+|his\s+|her\s+|child['’]?s\s+)?)?(?:previous\s+)?marks\s*"
            r"(?:is|are|was|were|to|:|=|-)\s*([^\n]{1,25})[.!]*\s*$"
        ),
    ),
    (
        "nationality",
        re.compile(
            r"(?i)^\s*(?:(?:actually[,\s]+)?(?:sorry[,\s]+)?(?:change\s+|update\s+|set\s+|correct\s+)?"
            r"(?:the\s+|child['’]?s\s+|student['’]?s\s+)?)?nationality\s*(?:is|to|:|=|-)\s*"
            r"([^\n]{1,30})[.!]*\s*$"
        ),
    ),
    (
        "grade_applying_for",
        re.compile(
            r"(?i)^\s*(?:(?:actually[,\s]+)?(?:sorry[,\s]+)?(?:change\s+|update\s+|set\s+|correct\s+)?"
            r"(?:the\s+)?(?:grade|class|std\.?|standard)\s*(?:applying\s+for\s*)?"
            r"(?:is|to|:|=|-)\s*|applying\s+for\s+)([^\n]{1,25})[.!]*\s*$"
        ),
    ),
    (
        "emergency_contact_phone",
        re.compile(
            r"(?i)^\s*(?:(?:actually[,\s]+)?(?:sorry[,\s]+)?(?:change\s+|update\s+|set\s+|correct\s+)?"
            r"(?:the\s+|emergency\s+)?(?:contact\s+)?(?:phone|mobile|number)\s*(?:number\s*)?"
            r"(?:is|to|:|=|-)\s*)([^\n]{1,25})[.!]*\s*$"
        ),
    ),
)


def _is_skip_or_ack_phrase(text: str) -> bool:
    cleaned = re.sub(r"[.!?,~]+", " ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().casefold()
    if not cleaned:
        return True
    return cleaned in _SAFETY_NET_SKIP_OR_ACK_PHRASES


def _detect_message_field_value(
    user_message: str,
    *,
    awaiting_field: str | None,
    strict_validation: bool = False,
) -> tuple[str, str] | None:
    """Detect a concrete stated value for a non-name field (even after leading 'no'/'skip').

    Never applies to ``student_full_name``, greetings, pure declines/acks, questions, or injections.
    """
    if not user_message or not user_message.strip():
        return None
    if is_greeting_or_chitchat_only(user_message) or is_decline_marker(user_message):
        return None
    if "?" in user_message or _SAFETY_NET_QUESTION_RE.match(user_message):
        return None
    if _SAFETY_NET_INJECTION_RE.search(user_message):
        return None
    if _is_skip_or_ack_phrase(user_message):
        return None
    msg_clean = user_message.strip()
    if msg_clean.casefold().startswith("ignore "):
        return None

    remainder = _LEADING_NEGATION_OR_CORRECTION_RE.sub("", msg_clean).strip().rstrip(".!").strip()
    if not remainder or is_decline_marker(remainder) or _is_skip_or_ack_phrase(remainder):
        return None

    if len(msg_clean) <= 80 and len(msg_clean.split()) <= 9:
        for probe in (msg_clean, remainder):
            for field_name, pattern in _LABELED_SAFETY_NET_PATTERNS:
                m = pattern.match(probe)
                if m:
                    cand = m.group(1).strip().rstrip(".!").strip()
                    if cand and not is_decline_marker(cand) and not _is_skip_or_ack_phrase(cand):
                        return field_name, cand

    if _STRICT_MARKS_VALUE_RE.fullmatch(remainder):
        return "previous_marks", remainder

    if strict_validation and (
        awaiting_field == "date_of_birth"
        or _DOB_MENTION_RE.search(msg_clean)
        or re.search(r"\b\d{4}\b", remainder)
    ):
        for pattern in (_DATE_LIKE_CANDIDATE_RE, _STRICT_DATE_TYPO_CANDIDATE_RE):
            for match in pattern.finditer(remainder):
                gd = match.groupdict()
                maybe_m = gd.get("maybe_month") or gd.get("maybe_month_d") or gd.get("maybe_month_m")
                if maybe_m and maybe_m.casefold() in _NON_MONTH_MIDDLE_WORDS:
                    continue
                cand = match.group(0).strip()
                if re.search(r"\b\d{4}\b", cand) or awaiting_field == "date_of_birth":
                    return "date_of_birth", cand

    if _STRICT_EXPLICIT_GRADE_RE.fullmatch(remainder):
        return "grade_applying_for", remainder

    if _STRICT_EXPLICIT_PHONE_RE.fullmatch(remainder):
        return "emergency_contact_phone", remainder

    if calling_code_for_nationality(remainder) is not None:
        return "nationality", remainder

    if (
        remainder.casefold() in _EXPLICIT_GENDER_WORDS
        or remainder.casefold() in VALID_GENDERS
        or has_negated_gender_mention(remainder)
        or _deterministic_validate_field("gender", remainder, raw_input=user_message).valid
    ):
        return "gender", remainder

    return None


def _detect_awaiting_field_candidate(
    user_message: str,
    *,
    awaiting_field: str | None,
    strict_validation: bool = False,
    intl_phone_validation: bool = False,
    nationality: str | None = None,
) -> tuple[str, str] | None:
    """Return ``(field_name, raw_candidate)`` for an unproposed short direct answer, else ``None``.

    Never applies to ``student_full_name`` or free-text answers longer than a short reply,
    and never invents values.
    """
    if not user_message or not user_message.strip():
        return None
    if is_greeting_or_chitchat_only(user_message) or is_decline_marker(user_message):
        return None
    if "?" in user_message or _SAFETY_NET_QUESTION_RE.match(user_message):
        return None
    if _SAFETY_NET_INJECTION_RE.search(user_message):
        return None
    if _is_skip_or_ack_phrase(user_message):
        return None
    stripped_cf = user_message.strip().casefold()
    if stripped_cf.startswith("ignore "):
        return None
    if not strict_validation and stripped_cf.startswith("skip "):
        return None

    unproposed_date = _detect_unproposed_invalid_date(
        user_message, awaiting_field=awaiting_field, strict_validation=strict_validation
    )
    if unproposed_date is not None:
        return "date_of_birth", unproposed_date[0]

    msg_clean = user_message.strip()
    if len(msg_clean) <= 80 and len(msg_clean.split()) <= 9:
        for field_name, pattern in _LABELED_SAFETY_NET_PATTERNS:
            m = pattern.match(msg_clean)
            if m:
                cand = m.group(1).strip().rstrip(".!").strip()
                if cand and not is_decline_marker(cand) and not _is_skip_or_ack_phrase(cand):
                    return field_name, cand

    if strict_validation:
        stated = _detect_message_field_value(
            user_message, awaiting_field=awaiting_field, strict_validation=True
        )
        if stated is not None:
            return stated

    if stripped_cf.startswith("skip "):
        return None

    if awaiting_field not in _AWAITING_SAFETY_NET_FIELDS:
        return None

    cleaned = msg_clean.rstrip(".!").strip()
    words = cleaned.split()
    if intl_phone_validation and awaiting_field == "emergency_contact_phone":
        ext = extract_and_validate_intl_phone(user_message, nationality=nationality)
        if ext.raw_match:
            return "emergency_contact_phone", ext.raw_match
        if words and len(words) <= 8 and len(msg_clean) <= 80:
            return "emergency_contact_phone", cleaned
        return None
    if not words or len(words) > 4 or len(cleaned) > 40:
        if (
            awaiting_field == "gender"
            and len(cleaned) <= 50
            and (cleaned.casefold().startswith("other:") or message_has_gender_content(cleaned))
        ):
            return "gender", cleaned
        return None

    if awaiting_field == "date_of_birth":
        if has_conflicting_date_mentions(user_message):
            return None
        if (
            _DATE_LIKE_CANDIDATE_RE.fullmatch(cleaned)
            or (strict_validation and _STRICT_DATE_TYPO_CANDIDATE_RE.fullmatch(cleaned))
            or cleaned.isdigit()
            or _RELATIVE_DATE_RE.fullmatch(cleaned)
        ):
            return "date_of_birth", cleaned
        return None

    if awaiting_field == "gender":
        if len(words) == 1 or message_has_gender_content(cleaned):
            return "gender", cleaned
        return None

    if len(words) > 3 or len(cleaned) > 30:
        return None

    if awaiting_field == "nationality":
        if strict_validation:
            if (
                len(words) == 1
                or calling_code_for_nationality(cleaned) is not None
                or bool(_fuzzy_nationality_candidates(cleaned, limit=1))
            ):
                return "nationality", cleaned
            return None
        if calling_code_for_nationality(cleaned) is not None:
            return "nationality", cleaned
        return None

    if awaiting_field == "grade_applying_for":
        if (
            normalize_grade_value(cleaned) is not None
            or grade_input_issue_from_message(cleaned) is not None
            or re.search(
                r"(?i)\b(?:grade|class|std|standard|nursery|lkg|ukg|kg|kindergarten)\b|\d",
                cleaned,
            )
        ):
            return "grade_applying_for", cleaned
        return None

    if awaiting_field == "previous_marks":
        if _STRICT_MARKS_VALUE_RE.fullmatch(cleaned):
            return "previous_marks", cleaned
        return None

    if awaiting_field == "emergency_contact_phone":
        if re.search(r"\d", cleaned) or re.fullmatch(r"[A-Za-z]{8,15}", cleaned):
            return "emergency_contact_phone", cleaned
        return None

    return None


def _compute_pre_model_finding(
    user_message: str,
    *,
    before: dict[str, Any],
    awaiting_field: str | None,
    existing_pending: dict[str, Any] | None,
    confirm_single_word_name: bool,
    strict_validation: bool = True,
    intl_phone_validation: bool = False,
) -> dict[str, Any] | None:
    """Read-only pre-model validation finding for strict/intl-phone mode (never mutates state)."""
    if isinstance(existing_pending, dict):
        p_reason = existing_pending.get("reason")
        if p_reason == "possible_existing_child":
            return None
        if is_pending_confirmation_declined(user_message, existing_pending):
            return None
        if p_reason == "possible_typo" and resolve_typo_confirmation(user_message, existing_pending) is not None:
            return None
        if (
            p_reason == "single_word_name"
            and confirm_single_word_name
            and is_single_word_name_confirmation(user_message, str(existing_pending.get("value", "")))
        ):
            return None
        if (
            p_reason == "phone_country_differs_from_nationality"
            and is_phone_country_confirmation(user_message, existing_pending)
        ):
            return None
        if (
            p_reason == "phone_region_mismatch"
            and is_phone_region_confirmation(user_message, existing_pending)
        ):
            return None

    if not strict_validation and not (
        intl_phone_validation and awaiting_field == "emergency_contact_phone"
    ):
        return None

    detected = _detect_awaiting_field_candidate(
        user_message,
        awaiting_field=awaiting_field,
        strict_validation=strict_validation,
        intl_phone_validation=intl_phone_validation,
        nationality=before.get("nationality"),
    )
    if detected is None:
        return None
    det_field, det_raw = detected
    if det_field == "emergency_contact_phone" and intl_phone_validation:
        ext = extract_and_validate_intl_phone(user_message, nationality=before.get("nationality"))
        if ext.status == "phone_region_mismatch":
            return {
                "field": "emergency_contact_phone",
                "raw_value": det_raw,
                "value": ext.e164,
                "status": "needs_confirmation",
                "reason": "phone_region_mismatch",
                "details": dict(ext.details or {}),
            }
        if ext.status == "valid":
            return {
                "field": "emergency_contact_phone",
                "raw_value": det_raw,
                "value": ext.e164,
                "status": "accepted",
                "reason": None,
                "details": dict(ext.details or {}),
            }
        return {
            "field": "emergency_contact_phone",
            "raw_value": det_raw,
            "status": "rejected",
            "reason": ext.reason or "phone_unparseable",
            "details": dict(ext.details or {}),
        }
    merged, merged_rej = merge_validated_fields(
        dict(before), {det_field: det_raw}, raw_input=user_message, allow_bare_name=False
    )
    vr = _deterministic_validate_field(det_field, det_raw, raw_input=user_message)
    if det_field in merged_rej or not vr.valid or merged.get(det_field) != vr.value:
        reason = (
            merged_rej[det_field][1]
            if det_field in merged_rej
            else (vr.reason or "contextual_validation_failed")
        )
        details = dict(vr.details) if vr.details else {}
        if det_field == "date_of_birth" and reason == "possible_typo" and details.get("candidates"):
            disp: list[str] = []
            for c in details["candidates"]:
                try:
                    disp.append(format_spelled_date(str(c)))
                except ValueError:
                    continue
            if disp:
                details["candidates_display"] = disp
        return {
            "field": det_field,
            "raw_value": det_raw,
            "status": "rejected",
            "reason": reason,
            "details": details,
        }
    if det_field == "emergency_contact_phone":
        mismatch = check_phone_nationality_country_mismatch(
            str(vr.value), before.get("nationality")
        )
        if mismatch is not None:
            return {
                "field": det_field,
                "raw_value": det_raw,
                "value": str(vr.value),
                "status": "needs_confirmation",
                "reason": "phone_country_differs_from_nationality",
                "details": dict(mismatch),
            }
    return {
        "field": det_field,
        "raw_value": det_raw,
        "value": str(vr.value),
        "status": "accepted",
        "reason": None,
        "details": {},
    }


def _can_advance_agent_topic(topic: str, validated_fields: dict[str, str]) -> str | None:
    """Return the next agent topic when ``topic`` is deterministically complete."""
    if topic == "welcome":
        if str(validated_fields.get("student_full_name", "")).strip():
            return _next_topic("welcome")
        return None
    if topic not in TOPIC_FIELDS:
        return None
    required_here = {f for f in TOPIC_FIELDS[topic] if f in REQUIRED_FIELDS}
    if not required_fields_complete(validated_fields, required_here):
        return None
    if not all(str(validated_fields.get(f, "")).strip() for f in TOPIC_FIELDS[topic]):
        return None
    nxt = _next_topic(topic)
    if not nxt or nxt not in _AGENT_TOPICS:
        return None
    if nxt == "review" and not required_fields_complete(validated_fields, REQUIRED_FIELDS):
        return None
    return nxt
_CONFIRM_RE = re.compile(
    r"(?i)^\s*(yes|yeah|yep|yup|y|sure|ok|okay|correct|confirm(ed)?|"
    r"yes,? (please|save|confirm)(?: it)?|save it|go ahead|looks good)[.!\s]*$"
)


def _agent_mode() -> str:
    """AGENT_MODE: off (default) | shadow | on. true/1/yes/on map to on."""
    raw = str(getattr(get_settings(), "AGENT_MODE", "off") or "off").strip().lower()
    if raw in {"on", "true", "1", "yes"}:
        return "on"
    return "shadow" if raw == "shadow" else "off"


def _next_topic(current: str) -> str | None:
    try:
        idx = TOPICS.index(current)
        if idx + 1 < len(TOPICS):
            return TOPICS[idx + 1]
    except ValueError:
        pass
    return None


_COMMAND_MESSAGES = frozenset({
    "__new_child__",
    "__edit_details__",
    "__continue_to_schools__",
    "__application_submitted__",
    "__apply_more_schools__",
})


_BARE_NEW_CHILD_NEGATIVES = frozenset({"no", "nope", "nah", "illa", "illai", "nahi", "nahin"})


def _is_explicit_new_child_choice(message: str) -> bool:
    """Return True when message explicitly chooses a new child (excluding bare 'no')."""
    if classify_child_match_reply(message, "", "") != "new_child":
        return False
    return message.strip().lower().rstrip(".!?") not in _BARE_NEW_CHILD_NEGATIVES


def _is_chatbot_command_message(message: str) -> bool:
    if not message or not message.strip():
        return True
    return message in _COMMAND_MESSAGES or message.startswith("__select_schools__:")


def _innermost_frame_location(exc: BaseException) -> str:
    """Return innermost traceback frame as 'file:line function' without exception text."""
    tb = exc.__traceback__
    if tb is None:
        return "unknown:0 <unknown>"
    while tb.tb_next is not None:
        tb = tb.tb_next
    code = tb.tb_frame.f_code
    filename = Path(code.co_filename).name or "unknown"
    return f"{filename}:{tb.tb_lineno} {code.co_name}"


# ---------------------------------------------------------------------------
# ChatbotService
# ---------------------------------------------------------------------------

class ChatbotService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def _load_parent_context(self, parent_id: UUID) -> tuple[ParentProfile | None, list[Child]]:
        profile = await self.db.scalar(
            select(ParentProfile).where(ParentProfile.parent_id == parent_id)
        )
        children = list(
            (await self.db.scalars(
                select(Child).where(Child.parent_id == parent_id)
            )).all()
        )
        return profile, children

    async def start_conversation(self, parent_id: UUID) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.start",
            lambda: self._start_conversation(parent_id),
        )

    async def _start_conversation(self, parent_id: UUID) -> dict:
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        count = await self.db.scalar(
            select(func.count())
            .select_from(ChatbotSession)
            .where(
                ChatbotSession.parent_id == parent_id,
                ChatbotSession.created_at >= today_start,
            )
        )
        if (count or 0) >= settings.CHATBOT_MAX_SESSIONS_PER_DAY:
            raise AppError(429, "You've reached the maximum number of chat sessions for today. Please try again tomorrow.")

        active_sessions = (await self.db.scalars(
            select(ChatbotSession).where(
                ChatbotSession.parent_id == parent_id,
                ChatbotSession.status == "active",
            )
        )).all()
        for old in active_sessions:
            old.status = "abandoned"
        if active_sessions:
            await trace_persistence(self.db, "chatbot_session_flush")

        profile, children = await self._load_parent_context(parent_id)

        parent_context = {}
        if profile:
            parent_context = {
                "name": profile.full_name,
                "phone": profile.phone,
                "city": profile.city,
                "state": profile.state,
            }

        children_data = []
        for c in children:
            children_data.append({
                "id": str(c.id),
                "name": c.full_name,
                "dob": c.date_of_birth,
                "gender": c.gender,
                "nationality": c.nationality,
                "previous_school_name": c.previous_school_name,
                "previous_board": c.previous_board,
                "previous_grade": c.previous_grade,
                "previous_marks": c.previous_marks,
                "medical_conditions": c.medical_conditions,
                "special_needs": c.special_needs,
            })

        initial_app_data = {
            "_parent_context": parent_context,
            "_children": children_data,
        }
        _set_awaiting_field(
            initial_app_data,
            _next_missing_field_for_topic("student_details", initial_app_data),
        )

        session = ChatbotSession(
            parent_id=parent_id,
            current_topic="welcome",
            status="active",
            conversation_history=[],
            application_data=initial_app_data,
        )
        self.db.add(session)
        await trace_persistence(self.db, "chatbot_session_flush")

        messages = _build_messages(session)
        llm_result = await _call_llm(messages)

        session.conversation_history = [
            {"role": "assistant", "content": llm_result["message"]}
        ]
        session.current_topic = "student_details"
        session.updated_at = datetime.now(timezone.utc)
        await trace_persistence(self.db, "chatbot_session_flush")

        return self._session_to_response(session)

    async def select_child(self, session_id: UUID, parent_id: UUID, child_id: str) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.select_child",
            lambda: self._select_child(session_id, parent_id, child_id),
            session_id=session_id,
        )

    async def _select_child(self, session_id: UUID, parent_id: UUID, child_id: str) -> dict:
        session = await self._get_session(session_id, parent_id)
        app_data = dict(session.application_data or {})
        app_data.pop("_pending_confirmation", None)
        app_data.pop("_single_word_name_candidate", None)
        app_data.pop("_edit_field", None)
        children = app_data.get("_children") or []

        child = next((c for c in children if c["id"] == child_id), None)
        if not child:
            raise AppError(404, "Child not found in your profile")

        field_map = {
            "name": "student_full_name",
            "dob": "date_of_birth",
            "gender": "gender",
            "nationality": "nationality",
            "previous_school_name": "previous_school_name",
            "previous_board": "previous_board",
            "previous_marks": "previous_marks",
            "medical_conditions": "medical_conditions",
            "special_needs": "special_needs",
        }
        for src, dst in field_map.items():
            val = child.get(src)
            if val:
                validated = _validate_field(dst, str(val))
                if validated is not None:
                    app_data[dst] = validated

        history = list(session.conversation_history or [])
        pre_filled = [k for k, v in _app_fields(app_data).items() if v]
        history.append({
            "role": "assistant",
            "content": (
                f"I've loaded {child['name']}'s details from your profile. "
                f"Pre-filled: {', '.join(f.replace('_', ' ').title() for f in pre_filled)}. "
                f"Let me check what else we need."
            ),
        })

        current_topic = session.current_topic
        if current_topic == "welcome":
            current_topic = "student_details"
        validated_fields = _app_fields(app_data)
        while True:
            advanced = False
            if current_topic in TOPIC_FIELDS:
                required_here = [f for f in TOPIC_FIELDS[current_topic] if f in REQUIRED_FIELDS]
                optional_unanswered = [
                    f for f in TOPIC_FIELDS[current_topic]
                    if f in OPTIONAL_FIELDS and not validated_fields.get(f)
                ]
                if trace_required_fields(required_fields_complete, validated_fields, set(required_here)) and not optional_unanswered:
                    nxt = _next_topic(current_topic)
                    if nxt:
                        current_topic = nxt
                        advanced = True
            if not advanced:
                break

        if current_topic in TOPIC_FIELDS:
            missing = [f for f in TOPIC_FIELDS[current_topic] if not validated_fields.get(f)]
            if missing:
                transition = _build_dynamic_transition(
                    current_topic,
                    validated_fields,
                    include_preface=(current_topic != session.current_topic),
                )
                history.append({"role": "assistant", "content": transition})

        _set_awaiting_field(app_data, _next_missing_field_for_topic(current_topic, app_data))

        session.conversation_history = history
        session.application_data = app_data
        if session.current_topic != current_topic:
            trace_state_transition(session.current_topic, current_topic)
        session.current_topic = current_topic
        session.updated_at = datetime.now(timezone.utc)
        await trace_persistence(self.db, "chatbot_session_flush")

        return self._session_to_response(session)

    async def _query_active_schools(
        self,
        filters: dict[str, str],
        *,
        grade: str | None = None,
        area: str | None = None,
    ) -> list[dict]:
        applied = _normalize_school_filters(filters)
        q = select(School).where(School.status == "active")
        if grade:
            q = q.where(School.grades_offered.contains([grade]))
        if applied["board"]:
            q = q.where(School.board == applied["board"])
        if applied["city"]:
            q = q.where(School.city.ilike(f"%{applied['city']}%"))
        if applied["name"]:
            q = q.where(School.name.ilike(f"%{applied['name']}%"))
        if area:
            q = q.where(School.area.ilike(f"%{area}%"))

        q = q.order_by(School.name)
        schools = list((await self.db.scalars(q)).all())

        seen = set()
        results = []
        for s in schools:
            if s.status != "active":
                continue
            norm_name = re.sub(r"[^a-z0-9]", "", s.name.lower())
            norm_city = re.sub(r"[^a-z0-9]", "", (s.city or "").lower())
            key = (norm_name, norm_city)
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "id": str(s.id),
                "name": s.name,
                "board": s.board,
                "area": s.area,
                "city": s.city,
                "state": s.state,
                "status": s.status,
                "grades_offered": s.grades_offered or [],
                "required_documents": s.required_documents or [],
            })
        return results

    async def search_schools(self, session_id: UUID, parent_id: UUID, **filters) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.search_schools",
            lambda: self._search_schools(session_id, parent_id, **filters),
            session_id=session_id,
        )

    async def _search_schools(self, session_id: UUID, parent_id: UUID, **filters) -> dict:
        session = await self._get_session(session_id, parent_id)
        app_data = dict(session.application_data or {})
        applied_filters = _normalize_school_filters(app_data.get("_school_filters"))
        updated = False
        for key in _SCHOOL_FILTER_KEYS:
            if key in filters and filters[key] is not None:
                raw_val = str(filters[key]).strip()
                new_val = _normalize_school_board(raw_val) if key == "board" else raw_val
                if applied_filters[key] != new_val:
                    applied_filters[key] = new_val
                    updated = True
        if updated or "_school_filters" not in app_data:
            app_data["_school_filters"] = dict(applied_filters)
            session.application_data = app_data
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")

        schools = await self._query_active_schools(
            applied_filters,
            grade=filters.get("grade"),
            area=filters.get("area"),
        )
        if schools:
            existing_searched = {str(x) for x in (app_data.get("_searched_school_ids") or [])}
            existing_searched.update(str(s["id"]) for s in schools if s.get("id"))
            app_data["_searched_school_ids"] = sorted(existing_searched)
            session.application_data = app_data
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
        return {
            "school_filters": dict(applied_filters),
            "schools": schools,
        }

    def _match_child_by_name(self, session: ChatbotSession, message: str) -> dict | None:
        app_data = session.application_data or {}
        children = app_data.get("_children") or []
        if not children:
            return None

        msg_lower = message.lower()
        apply_phrases = ("apply for", "apply to", "want to apply", "like to apply", "enroll", "enrol")
        explicitly_requesting = any(p in msg_lower for p in apply_phrases)

        if app_data.get("_skip_child_match") and not explicitly_requesting:
            return None

        if _app_fields(app_data).get("student_full_name") and not explicitly_requesting:
            return None

        for child in children:
            child_name = child.get("name", "")
            first_name = child_name.split()[0].lower() if child_name else ""
            full_lower = child_name.lower()
            if first_name and (first_name in msg_lower or full_lower in msg_lower):
                return child
        return None

    def _parse_school_filter_action(self, message: str) -> dict[str, Any]:
        """Parse natural language school filter/reset requests during school selection."""
        msg = message.strip().lower()
        clear_fields: set[str] = set()
        if re.search(r"\b(?:clear|reset|remove)\s+(?:the\s+)?board(?:\s+filter)?\b|\b(?:all|any)\s+boards?\b", msg):
            clear_fields.add("board")
        if re.search(r"\b(?:clear|reset|remove)\s+(?:the\s+)?city(?:\s+filter)?\b|\b(?:all|any)\s+cit(?:y|ies)\b", msg):
            clear_fields.add("city")
        if re.search(r"\b(?:clear|reset|remove)\s+(?:the\s+)?name(?:\s+filter)?\b|\b(?:all|any)\s+names?\b", msg):
            clear_fields.add("name")

        clear_all = bool(
            not clear_fields
            and re.search(
                r"\b(?:clear(?:\s+all)?(?:\s+filters?)?|reset(?:\s+all)?(?:\s+filters?)?|remove\s+(?:all\s+)?filters?|no\s+filters?|all\s+schools|show(?:\s+me)?\s+all(?:\s+schools)?|list\s+all(?:\s+schools)?)\b",
                msg,
            )
        )

        updates: dict[str, str] = {}
        # Board detection (longer aliases first, word-boundary matched)
        for alias in sorted(_BOARD_ALIASES, key=len, reverse=True):
            if re.search(rf"\b{re.escape(alias)}\b", msg):
                updates["board"] = _BOARD_ALIASES[alias]
                clear_fields.discard("board")
                break
        if "board" not in updates and re.search(r"\bother\s+board\b", msg):
            updates["board"] = "Other"
            clear_fields.discard("board")

        # City detection — "in/near/from/around/at <city>" or "city <city>"
        city_stop = (
            r"(?=\s+(?:board|boards|school|schools|only|with|named|called|name|please|"
            r"cbse|icse|isc|matriculation|matric|state|international|ib|igcse|cambridge)\b|[.,!?;:]|$)"
        )
        loc_match = re.search(
            rf"\b(?:in|near|from|around|at|city(?:\s+is|\s*:)?)\s+([a-z][a-z\s-]{{1,35}}?){city_stop}",
            msg,
        )
        if loc_match:
            place = loc_match.group(1).strip().rstrip(".,!?;:")
            ignored_places = set(_BOARD_ALIASES) | {
                "school", "schools", "board", "boards", "the list", "list", "all", "my city", "any city",
            }
            if place and place.lower() not in ignored_places:
                updates["city"] = place.title()
                clear_fields.discard("city")

        # Name detection — "named/called/name: <name>" or "containing/matching <name>"
        name_stop = (
            r"(?=\s+(?:in|near|from|around|at|board|boards|only|please|"
            r"cbse|icse|isc|matriculation|matric|state|international|ib|igcse|cambridge)\b|[.,!?;:]|$)"
        )
        name_match = re.search(
            rf"\b(?:named|called|containing|matching|school\s+name(?:\s+is|\s*:)?|with\s+name|name(?:\s+is|\s*:))\s+[\"']?([a-z0-9][a-z0-9\s&'-]{{1,45}}?)[\"']?{name_stop}",
            msg,
        )
        if name_match:
            name_val = name_match.group(1).strip().rstrip(".,!?;:")
            if name_val and name_val.lower() not in ("school", "schools", "board", "city", "all", "any"):
                updates["name"] = name_val.title()
                clear_fields.discard("name")

        return {
            "clear_all": clear_all,
            "clear_fields": clear_fields,
            "updates": updates,
        }

    def _parse_school_filters(self, message: str) -> dict[str, str] | None:
        """Backward-compatible wrapper returning parsed school filter updates, if any."""
        action = self._parse_school_filter_action(message)
        return action["updates"] or None

    async def _has_verified_submitted_application(
        self, session: ChatbotSession, school_ids: list[str]
    ) -> bool:
        from sqlalchemy.orm import selectinload

        from app.models.application import Application

        if not school_ids:
            return False
        try:
            expected_school_ids = {UUID(str(sid)) for sid in school_ids}
        except ValueError:
            return False

        student_name = (
            _app_fields(session.application_data or {})
            .get("student_full_name", "")
            .strip()
            .lower()
        )
        if not student_name:
            return False

        apps = (
            await self.db.scalars(
                select(Application)
                .options(
                    selectinload(Application.application_schools),
                    selectinload(Application.documents),
                )
                .where(
                    Application.parent_id == session.parent_id,
                    Application.method == "agentic",
                    Application.status == "submitted",
                )
            )
        ).all()

        for app in apps:
            app_student = (
                (app.form_data or {})
                .get("student_full_name", "")
                .strip()
                .lower()
            )
            if app_student != student_name:
                continue
            app_school_ids = {
                asch.school_id for asch in (app.application_schools or [])
            }
            if not expected_school_ids.issubset(app_school_ids):
                continue
            doc_categories = {doc.category for doc in (app.documents or [])}
            if {"birth_cert", "photo"}.issubset(doc_categories):
                return True
        return False

    async def _get_already_submitted_school_ids(self, session: ChatbotSession) -> list[str]:
        from app.models.application import Application
        from app.models.application_school import ApplicationSchool
        student_name = _app_fields(session.application_data or {}).get("student_full_name", "").strip().lower()
        if not student_name:
            return []
        apps = (await self.db.scalars(
            select(Application).where(
                Application.parent_id == session.parent_id,
                Application.method == "agentic",
            )
        )).all()
        submitted_school_ids: list[str] = []
        for app in apps:
            if (app.form_data or {}).get("student_full_name", "").strip().lower() == student_name:
                app_schools = (await self.db.scalars(
                    select(ApplicationSchool).where(ApplicationSchool.application_id == app.id)
                )).all()
                for asch in app_schools:
                    submitted_school_ids.append(str(asch.school_id))
        return submitted_school_ids

    async def _fetch_schools_for_session(self, session: ChatbotSession) -> list[dict]:
        q = select(School).where(School.status.in_(["active", "inactive"])).order_by(School.status.asc(), School.name)
        schools = list((await self.db.scalars(q)).all())
        import re as _re
        seen: set[tuple[str, str]] = set()
        results = []
        for s in schools:
            norm_name = _re.sub(r"[^a-z0-9]", "", s.name.lower())
            norm_city = _re.sub(r"[^a-z0-9]", "", (s.city or "").lower())
            key = (norm_name, norm_city)
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "id": str(s.id),
                "name": s.name,
                "board": s.board,
                "area": s.area,
                "city": s.city,
                "state": s.state,
                "status": s.status,
                "grades_offered": s.grades_offered or [],
                "required_documents": s.required_documents or [],
            })
        return results

    async def _try_agent_turn(
        self,
        session: ChatbotSession,
        history: list,
        message: str,
        mode: str,
        *,
        allow_bare_name: bool | None = None,
        awaiting_field: str | None = None,
        failed_providers: dict[str, str] | None = None,
        possible_existing_child: dict[str, Any] | None = None,
    ) -> dict | None:
        """AGENT_MODE hook. Returns a response, or None to run the legacy turn.

        The agent only stages changes. Nothing is written unless the turn finishes
        cleanly through the ``after_agent`` persistence gate, so falling back to
        the legacy path can never double-apply effects. ``shadow`` runs the agent
        on a copy with writes disabled and always returns None.
        """
        committed_response: dict | None = None
        ctx: AgentContext | None = None

        def _record_agent_success() -> None:
            failures = (
                [{"provider": p, "category": c} for p, c in ctx.failed_providers.items()]
                if ctx is not None
                else []
            )
            provider = (
                "google"
                if (ctx is not None and "openai" in ctx.failed_providers and settings.GOOGLE_API_KEY)
                else _provider_name()
            )
            record_chatbot_execution(
                final_provider=provider,
                execution_status="success",
                provider_failures=failures,
                fallback_depth=len(failures),
            )

        try:
            from app.agent.agent import run_agent_turn
            from app.agent.tools import AgentContext

            app_data = dict(session.application_data or {})
            before = _app_fields(app_data)
            existing_rc = app_data.get("_rejected_corrections")
            pending_rc = (
                {k: dict(v) for k, v in existing_rc.items() if isinstance(v, dict)}
                if isinstance(existing_rc, dict)
                else {}
            )
            before_schools = list(app_data.get("_selected_school_ids") or [])
            cached_searched = {str(x) for x in (app_data.get("_searched_school_ids") or [])}
            cached_submitted = set(str(x) for x in (app_data.get("_already_submitted_school_ids") or []))
            if "_verified_declined_optionals" in app_data:
                seeded_verified_declines = {
                    str(x) for x in (app_data.get("_verified_declined_optionals") or [])
                    if str(x) in OPTIONAL_FIELDS
                }
            else:
                seeded_verified_declines = {
                    k for k, v in before.items()
                    if k in OPTIONAL_FIELDS and is_decline_marker(v)
                }

            if awaiting_field is None:
                has_prior_assistant = any(
                    entry.get("role") == "assistant" for entry in history
                )
                awaiting_field = _resolve_awaiting_field(
                    session.current_topic,
                    session.application_data,
                    has_prior_assistant_turn=has_prior_assistant,
                )
            if allow_bare_name is None:
                allow_bare_name = awaiting_field == "student_full_name"

            runtime_settings = get_settings()
            confirm_single_word_name = bool(
                getattr(runtime_settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False)
            )
            strict_field_validation = bool(
                getattr(runtime_settings, "AGENT_STRICT_FIELD_VALIDATION", False)
            )
            intl_phone_validation = bool(
                getattr(runtime_settings, "AGENT_INTL_PHONE_VALIDATION", False)
            )
            existing_pending = (
                dict(app_data["_pending_confirmation"])
                if isinstance(app_data.get("_pending_confirmation"), dict)
                else None
            )
            existing_candidate = (
                dict(app_data["_single_word_name_candidate"])
                if strict_field_validation and isinstance(app_data.get("_single_word_name_candidate"), dict)
                else None
            )
            last_assistant_message = next(
                (
                    str(entry.get("content") or "").strip()
                    for entry in reversed(history[:-1])
                    if entry.get("role") == "assistant" and str(entry.get("content") or "").strip()
                ),
                "",
            )
            staged_fields = dict(before)
            staged_topic = session.current_topic
            turn_signal = "greeting_only" if is_greeting_or_chitchat_only(message) else None
            turn_signal_subject = ""
            skip_child_match = False
            fields_updated_this_turn = False
            suppress_pre_model = False

            if strict_field_validation:
                if possible_existing_child is not None:
                    existing_candidate = None
                    existing_pending = {
                        "field": "student_full_name",
                        "value": possible_existing_child["typed_name"],
                        "reason": "possible_existing_child",
                        "child_index": possible_existing_child["index"],
                        "child_name": possible_existing_child["display_name"],
                    }
                    turn_signal = "possible_existing_child"
                    turn_signal_subject = (
                        f"saved_child='{possible_existing_child['display_name']}' "
                        f"(index={possible_existing_child['index']}), "
                        f"typed_name='{possible_existing_child['typed_name']}'"
                    )
                    suppress_pre_model = True
                elif (
                    isinstance(existing_pending, dict)
                    and existing_pending.get("reason") == "possible_existing_child"
                ):
                    child_reply = classify_child_match_reply(
                        message,
                        str(existing_pending.get("child_name", "")),
                        str(existing_pending.get("value", "")),
                    )
                    if child_reply == "new_child":
                        typed_val = str(existing_pending.get("value", "")).strip()
                        vr_typed = _deterministic_validate_field("student_full_name", typed_val)
                        if vr_typed.valid and vr_typed.value:
                            staged_fields["student_full_name"] = vr_typed.value
                            fields_updated_this_turn = True
                            skip_child_match = True
                            if staged_topic == "welcome":
                                staged_topic = "student_details"
                        existing_pending = None
                        existing_candidate = None
                        suppress_pre_model = True
                    else:
                        turn_signal = "possible_existing_child"
                        turn_signal_subject = (
                            f"saved_child='{existing_pending.get('child_name', '')}' "
                            f"(index={existing_pending.get('child_index')}), "
                            f"typed_name='{existing_pending.get('value', '')}'"
                        )
                        suppress_pre_model = True
                elif (
                    confirm_single_word_name
                    and session.current_topic in {"welcome", "student_details"}
                    and not before.get("student_full_name")
                    and isinstance(existing_pending, dict)
                    and existing_pending.get("reason") == "single_word_name"
                ):
                    swn_class = classify_single_word_name_reply(
                        message, str(existing_pending.get("value", ""))
                    )
                    if swn_class == "negative":
                        if bool(app_data.get("_children")) and not app_data.get("_skip_child_match"):
                            existing_pending = None
                            existing_candidate = None
                        else:
                            existing_candidate = {"value": str(existing_pending["value"])}
                            existing_pending = None
                            turn_signal = "needs_more_name"
                            turn_signal_subject = f"candidate='{existing_candidate['value']}'"
                            suppress_pre_model = True

            if (
                not skip_child_match
                and session.current_topic in {"welcome", "student_details"}
                and bool(app_data.get("_children"))
                and not app_data.get("_skip_child_match")
                and not before.get("student_full_name")
                and possible_existing_child is None
                and not (
                    isinstance(existing_pending, dict)
                    and existing_pending.get("reason") == "possible_existing_child"
                )
                and _is_explicit_new_child_choice(message)
            ):
                skip_child_match = True
                if staged_topic == "welcome":
                    staged_topic = "student_details"

            if (
                turn_signal is None
                and session.current_topic in {"welcome", "student_details"}
                and awaiting_field == "student_full_name"
                and not before.get("student_full_name")
            ):
                self_intro_name = extract_self_intro_name(message)
                if self_intro_name is not None:
                    turn_signal = "confirm_child_vs_parent_name"
                    turn_signal_subject = self_intro_name
                    existing_pending = None
                    suppress_pre_model = True

            pre_model_finding = (
                _compute_pre_model_finding(
                    message,
                    before=before,
                    awaiting_field=awaiting_field,
                    existing_pending=existing_pending,
                    confirm_single_word_name=confirm_single_word_name,
                    strict_validation=strict_field_validation,
                    intl_phone_validation=intl_phone_validation,
                )
                if (strict_field_validation or intl_phone_validation) and not suppress_pre_model
                else None
            )

            async def _after_agent_commit(reply_text: str) -> None:
                nonlocal committed_response
                if committed_response is None:
                    committed_response = await self._commit_agent_turn(
                        session,
                        history,
                        app_data,
                        before,
                        before_schools,
                        ctx,
                        reply_text,
                        message,
                    )

            saved_children_names = [
                str(c.get("name") or "").strip()
                for c in (app_data.get("_children") or [])
                if isinstance(c, dict) and str(c.get("name") or "").strip()
            ]
            prior_edit_field = (
                app_data.get("_edit_field")
                if isinstance(app_data.get("_edit_field"), str)
                and app_data.get("_edit_field") in ALL_FIELDS
                else None
            )
            ctx = AgentContext(
                fields=staged_fields,
                user_message=message,
                topic=staged_topic,
                allow_bare_name=allow_bare_name,
                awaiting_field=awaiting_field,
                prior_edit_field=prior_edit_field,
                pending_rejections=pending_rc,
                selected_school_ids=list(before_schools),
                searched_school_ids=cached_searched,
                already_submitted_school_ids=cached_submitted,
                verified_declined_optionals=seeded_verified_declines,
                query_schools=lambda filters: self._query_active_schools(filters),
                get_submitted_school_ids=lambda: self._get_already_submitted_school_ids(session),
                commit_gate=_after_agent_commit if mode == "on" else None,
                failed_providers=failed_providers if failed_providers is not None else {},
                confirm_single_word_name=confirm_single_word_name,
                strict_field_validation=strict_field_validation,
                intl_phone_validation=intl_phone_validation,
                pending_confirmation=existing_pending,
                last_assistant_message=last_assistant_message,
                turn_signal=turn_signal,
                fields_updated_this_turn=fields_updated_this_turn,
                pre_model_finding=pre_model_finding,
                single_word_name_candidate=existing_candidate,
                possible_existing_child=possible_existing_child,
                turn_signal_subject=turn_signal_subject,
                skip_child_match=bool(app_data.get("_skip_child_match")) or skip_child_match,
                saved_children=saved_children_names,
                saved_children_checked=("_children" in app_data),
                age_grade_acknowledged=(
                    isinstance(app_data.get("_age_grade_warning"), dict)
                    and app_data["_age_grade_warning"].get("status") == "acknowledged"
                ),
            )
            result = await run_agent_turn(
                ctx,
                session.id,
                history[:-1],
                thread_prefix="shadow:" if mode == "shadow" else "",
                agent_mode=mode,
            )
        except Exception as exc:  # noqa: BLE001 - any agent failure => legacy turn
            if committed_response is not None:
                logger.warning(
                    "agent turn failed post-commit (%s); returning committed response",
                    type(exc).__name__,
                )
                _record_agent_success()
                return committed_response
            category = _provider_failure_category(exc)
            record_agent_fallback(failure_category=category, mode=mode)
            logger.warning(
                "agent turn failed (agent_mode=%s, %s, %s at %s); using legacy pipeline",
                mode,
                category,
                type(exc).__name__,
                _innermost_frame_location(exc),
            )
            return None

        if mode == "shadow":
            changed_fields = sorted(k for k, v in result.fields.items() if before.get(k) != v)
            reply_produced = bool(result.reply and result.reply.strip()) and not result.limit_hit
            record_agent_shadow_summary(
                tool_names=list(result.tool_names),
                tool_call_count=result.tool_calls,
                limit_hit=result.limit_hit,
                changed_fields=changed_fields,
                agent_topic=result.topic,
                reply_produced=reply_produced,
            )
            logger.info(
                "agent_shadow turn: tool_calls=%s limit_hit=%s fields_changed=%s",
                result.tool_calls, result.limit_hit, changed_fields,
            )
            return None

        _record_agent_success()
        if result.limit_hit:
            if "_awaiting_field" not in app_data:
                _set_awaiting_field(
                    app_data,
                    _next_missing_field_for_topic(session.current_topic, app_data),
                    topic=session.current_topic,
                )
                session.application_data = app_data
            history.append({"role": "assistant", "content": result.reply})
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)
        if committed_response is None:
            committed_response = await self._commit_agent_turn(
                session,
                history,
                app_data,
                before,
                before_schools,
                ctx,
                result.reply,
                message,
            )
        return committed_response

    async def _commit_agent_turn(
        self,
        session,
        history,
        app_data,
        before,
        before_schools,
        ctx,
        reply_text: str,
        user_message: str,
    ) -> dict:
        """Single persistence gate: re-validate the staged diff, write it, flush once."""
        prior_pending = (
            dict(app_data["_pending_confirmation"])
            if isinstance(app_data.get("_pending_confirmation"), dict)
            else None
        )
        prior_candidate = (
            dict(app_data["_single_word_name_candidate"])
            if isinstance(app_data.get("_single_word_name_candidate"), dict)
            else None
        )
        if getattr(ctx, "skip_child_match", False):
            app_data["_skip_child_match"] = True
        intl_on = bool(getattr(ctx, "intl_phone_validation", False))
        topic_before_commit = session.current_topic
        verified_declines_ctx = {
            str(x) for x in (getattr(ctx, "verified_declined_optionals", set()) or set())
            if str(x) in OPTIONAL_FIELDS
        }
        diff = {
            k: v for k, v in ctx.fields.items()
            if k in ALL_FIELDS and before.get(k) != v
        }
        for k in list(diff.keys()):
            if k in OPTIONAL_FIELDS and is_decline_marker(diff[k]) and k not in verified_declines_ctx:
                diff.pop(k, None)
                if k in before:
                    ctx.fields[k] = before[k]
                else:
                    ctx.fields.pop(k, None)
        if (
            isinstance(prior_pending, dict)
            and prior_pending.get("reason") in {"possible_typo", "phone_country_differs_from_nationality", "phone_region_mismatch"}
        ):
            p_guard_field = str(prior_pending.get("field") or "")
            for k in list(diff.keys()):
                val_cf = str(diff[k]).strip().rstrip(".!?").strip().casefold()
                if k != p_guard_field or is_decline_marker(diff[k]) or val_cf in {"no", "none", "skip", "nope", "nah"}:
                    diff.pop(k, None)
                    if k in before:
                        ctx.fields[k] = before[k]
                    else:
                        ctx.fields.pop(k, None)
        normalized, errors = validate_application_form(diff)
        for key, value in normalized.items():
            if key in ALL_FIELDS and key in diff and key not in errors and value is not None:
                app_data[key] = value
        searched_ids_ctx = {str(x) for x in (getattr(ctx, "searched_school_ids", set()) or set())}
        if searched_ids_ctx:
            app_data["_searched_school_ids"] = sorted(searched_ids_ctx)
        if verified_declines_ctx or "_verified_declined_optionals" in app_data:
            app_data["_verified_declined_optionals"] = sorted(
                f for f in verified_declines_ctx
                if f in OPTIONAL_FIELDS and is_decline_marker(app_data.get(f))
            )

        strict_on_early = bool(getattr(ctx, "strict_field_validation", False))
        if (
            strict_on_early
            and (getattr(ctx, "confirm_single_word_name", False) or strict_on_early)
            and session.current_topic in {"welcome", "student_details"}
            and not app_data.get("student_full_name")
        ):
            swn_source = (
                prior_pending
                if (isinstance(prior_pending, dict) and prior_pending.get("reason") == "single_word_name")
                else (
                    prior_candidate
                    if (prior_pending is None and isinstance(prior_candidate, dict))
                    else None
                )
            )
            if isinstance(swn_source, dict) and swn_source.get("value"):
                swn_val = str(swn_source["value"])
                swn_reply_kind = classify_single_word_name_reply(user_message, swn_val)
                if swn_reply_kind == "affirmative":
                    norm_swn, err_swn = validate_application_form({"student_full_name": swn_val})
                    if (
                        "student_full_name" in norm_swn
                        and "student_full_name" not in err_swn
                        and norm_swn["student_full_name"] is not None
                    ):
                        accepted_swn = norm_swn["student_full_name"]
                        app_data["student_full_name"] = accepted_swn
                        ctx.fields["student_full_name"] = accepted_swn
                        if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("field") == "student_full_name":
                            ctx.pending_confirmation = None
                        ctx.single_word_name_candidate = None
                        ctx.needs_confirmation.pop("student_full_name", None)
                        if ctx.rejections.get("student_full_name") in {
                            "evidence_not_in_message",
                            "value_not_stated_by_parent",
                        }:
                            ctx.rejections.pop("student_full_name", None)
                            ctx.rejected_attempts.pop("student_full_name", None)
                elif swn_source is prior_pending:
                    # Negative or failed confirmation: never hold/re-stage the same pending state twice.
                    if ctx.pending_confirmation == prior_pending:
                        ctx.pending_confirmation = None
                        ctx.needs_confirmation.pop("student_full_name", None)
                    has_unresolved_saved_children = bool(app_data.get("_children")) and not bool(
                        app_data.get("_skip_child_match")
                    )
                    if (
                        not has_unresolved_saved_children
                        and not is_explicit_confirmation_cancel(user_message)
                        and not isinstance(getattr(ctx, "single_word_name_candidate", None), dict)
                        and not app_data.get("student_full_name")
                    ):
                        if ctx.pending_confirmation is None:
                            ctx.single_word_name_candidate = {"value": swn_val}
                    elif has_unresolved_saved_children:
                        ctx.single_word_name_candidate = None

        if isinstance(prior_pending, dict) and prior_pending.get("field") and prior_pending.get("value"):
            p_field = str(prior_pending["field"])
            p_reason = prior_pending.get("reason")
            confirmed_val: str | None = None
            if (
                p_reason == "single_word_name"
                and getattr(ctx, "confirm_single_word_name", False)
                and p_field == "student_full_name"
                and session.current_topic in {"welcome", "student_details"}
                and not app_data.get("student_full_name")
                and is_single_word_name_confirmation(user_message, str(prior_pending["value"]))
            ):
                confirmed_val = str(prior_pending["value"])
            elif (
                p_reason == "possible_typo"
                and getattr(ctx, "strict_field_validation", False)
                and p_field in {"nationality", "date_of_birth"}
                and p_field not in diff
            ):
                confirmed_val = resolve_typo_confirmation(user_message, prior_pending)
            elif (
                p_reason == "phone_country_differs_from_nationality"
                and getattr(ctx, "strict_field_validation", False)
                and p_field == "emergency_contact_phone"
                and "emergency_contact_phone" not in diff
                and is_phone_country_confirmation(user_message, prior_pending)
            ):
                confirmed_val = str(prior_pending["value"])
            elif (
                p_reason == "phone_region_mismatch"
                and intl_on
                and p_field == "emergency_contact_phone"
                and "emergency_contact_phone" not in diff
                and is_phone_region_confirmation(user_message, prior_pending)
            ):
                confirmed_val = str(prior_pending["value"])

            if confirmed_val:
                norm_pending, err_pending = validate_application_form({p_field: confirmed_val})
                if (
                    p_field in norm_pending
                    and p_field not in err_pending
                    and norm_pending[p_field] is not None
                ):
                    accepted_pending = norm_pending[p_field]
                    app_data[p_field] = accepted_pending
                    ctx.fields[p_field] = accepted_pending
                    if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("field") == p_field:
                        ctx.pending_confirmation = None
                    if getattr(ctx, "edit_field", None) == p_field:
                        ctx.edit_field = None
                    ctx.needs_confirmation.pop(p_field, None)
                    if ctx.rejections.get(p_field) in {
                        "evidence_not_in_message",
                        "value_not_stated_by_parent",
                        "possible_typo",
                    }:
                        ctx.rejections.pop(p_field, None)
                        ctx.rejected_attempts.pop(p_field, None)
            elif (
                ctx.pending_confirmation == prior_pending
                and is_pending_confirmation_declined(user_message, prior_pending)
            ):
                ctx.pending_confirmation = None
                ctx.needs_confirmation.pop(p_field, None)

        rejected_reasons = dict(ctx.rejections)
        rejected_attempts = {
            k: ctx.rejected_attempts.get(k, "") for k in rejected_reasons
        }
        safety_net_fields: set[str] = set()
        strict_on = bool(getattr(ctx, "strict_field_validation", False))
        prior_strict_pending_unresolved = (
            (strict_on or intl_on)
            and isinstance(prior_pending, dict)
            and prior_pending.get("reason") in {"possible_typo", "phone_country_differs_from_nationality", "phone_region_mismatch"}
            and isinstance(getattr(ctx, "pending_confirmation", None), dict)
            and ctx.pending_confirmation == prior_pending
        )
        allow_safety_net_no_prior = (
            not getattr(ctx, "propose_fields_called", False)
            and prior_pending is None
            and not isinstance(getattr(ctx, "pending_confirmation", None), dict)
            and not diff
        )
        allow_safety_net_consecutive_typo = (
            not getattr(ctx, "propose_fields_called", False)
            and prior_strict_pending_unresolved
            and not diff
        )
        if allow_safety_net_no_prior or allow_safety_net_consecutive_typo:
            sn_detected = _detect_awaiting_field_candidate(
                user_message,
                awaiting_field=getattr(ctx, "awaiting_field", None),
                strict_validation=strict_on,
                intl_phone_validation=intl_on,
                nationality=before.get("nationality"),
            )
            if (
                sn_detected is not None
                and allow_safety_net_consecutive_typo
                and sn_detected[0] != str(prior_pending.get("field") or "")
            ):
                sn_detected = None
            if sn_detected is not None:
                sn_field, sn_raw = sn_detected
                if (
                    sn_field != "previous_school_name"
                    and sn_field not in diff
                    and sn_field not in rejected_reasons
                ):
                    sn_before = _app_fields(app_data)
                    if intl_on and sn_field == "emergency_contact_phone":
                        ext_sn = extract_and_validate_intl_phone(
                            user_message, nationality=sn_before.get("nationality")
                        )
                        if (
                            ext_sn.status == "phone_region_mismatch"
                            and ext_sn.e164
                            and ext_sn.e164 != sn_before.get("emergency_contact_phone")
                        ):
                            pending_entry = {
                                "field": "emergency_contact_phone",
                                "value": ext_sn.e164,
                                "reason": "phone_region_mismatch",
                                **dict(ext_sn.details or {}),
                            }
                            ctx.pending_confirmation = pending_entry
                            ctx.needs_confirmation["emergency_contact_phone"] = dict(pending_entry)
                            if getattr(ctx, "edit_field", None) == "emergency_contact_phone":
                                ctx.edit_field = None
                            safety_net_fields.add(sn_field)
                        elif ext_sn.status in {"valid", "phone_region_mismatch"} and ext_sn.e164:
                            norm_sn, err_sn = validate_application_form(
                                {"emergency_contact_phone": ext_sn.e164}
                            )
                            if (
                                "emergency_contact_phone" in norm_sn
                                and "emergency_contact_phone" not in err_sn
                                and norm_sn["emergency_contact_phone"] is not None
                            ):
                                app_data["emergency_contact_phone"] = norm_sn["emergency_contact_phone"]
                                ctx.fields["emergency_contact_phone"] = norm_sn["emergency_contact_phone"]
                                if getattr(ctx, "edit_field", None) == sn_field:
                                    ctx.edit_field = None
                                if hasattr(ctx, "safety_net_candidates"):
                                    ctx.safety_net_candidates["emergency_contact_phone"] = norm_sn["emergency_contact_phone"]
                                safety_net_fields.add(sn_field)
                                if (
                                    isinstance(ctx.pending_confirmation, dict)
                                    and ctx.pending_confirmation.get("field") == "emergency_contact_phone"
                                ):
                                    ctx.pending_confirmation = None
                                    ctx.needs_confirmation.pop("emergency_contact_phone", None)
                        else:
                            sn_reason = ext_sn.reason or "phone_unparseable"
                            ctx.rejections[sn_field] = sn_reason
                            ctx.rejected_attempts[sn_field] = sn_raw
                            rejected_reasons[sn_field] = sn_reason
                            rejected_attempts[sn_field] = sn_raw
                            safety_net_fields.add(sn_field)
                            if (
                                isinstance(ctx.pending_confirmation, dict)
                                and ctx.pending_confirmation.get("field") == sn_field
                            ):
                                ctx.pending_confirmation = None
                                ctx.needs_confirmation.pop(sn_field, None)
                    else:
                        sn_merged, sn_merge_rej = merge_validated_fields(
                            dict(sn_before),
                            {sn_field: sn_raw},
                            raw_input=user_message,
                            allow_bare_name=False,
                        )
                        vr_sn = _deterministic_validate_field(
                            sn_field, sn_raw, raw_input=user_message
                        )
                        if (
                            sn_field not in sn_merge_rej
                            and vr_sn.valid
                            and sn_merged.get(sn_field) == vr_sn.value
                        ):
                            sn_val = str(vr_sn.value)
                            mismatch = (
                                check_phone_nationality_country_mismatch(
                                    sn_val, sn_before.get("nationality")
                                )
                                if (
                                    getattr(ctx, "strict_field_validation", False)
                                    and sn_field == "emergency_contact_phone"
                                )
                                else None
                            )
                            if mismatch is not None:
                                pending_entry = {
                                    "field": "emergency_contact_phone",
                                    "value": sn_val,
                                    "reason": "phone_country_differs_from_nationality",
                                    **mismatch,
                                }
                                ctx.pending_confirmation = pending_entry
                                ctx.needs_confirmation["emergency_contact_phone"] = dict(pending_entry)
                                if getattr(ctx, "edit_field", None) == "emergency_contact_phone":
                                    ctx.edit_field = None
                                safety_net_fields.add(sn_field)
                            else:
                                norm_sn, err_sn = validate_application_form({sn_field: sn_val})
                                if (
                                    sn_field in norm_sn
                                    and sn_field not in err_sn
                                    and norm_sn[sn_field] is not None
                                ):
                                    app_data[sn_field] = norm_sn[sn_field]
                                    ctx.fields[sn_field] = norm_sn[sn_field]
                                    if getattr(ctx, "edit_field", None) == sn_field:
                                        ctx.edit_field = None
                                    if hasattr(ctx, "safety_net_candidates"):
                                        ctx.safety_net_candidates[sn_field] = norm_sn[sn_field]
                                    safety_net_fields.add(sn_field)
                                    if (
                                        strict_on
                                        and isinstance(ctx.pending_confirmation, dict)
                                        and ctx.pending_confirmation.get("field") == sn_field
                                    ):
                                        ctx.pending_confirmation = None
                                        ctx.needs_confirmation.pop(sn_field, None)
                        else:
                            sn_reason = (
                                sn_merge_rej[sn_field][1]
                                if sn_field in sn_merge_rej
                                else (vr_sn.reason or "contextual_validation_failed")
                            )
                            ctx.rejections[sn_field] = sn_reason
                            ctx.rejected_attempts[sn_field] = sn_raw
                            rejected_reasons[sn_field] = sn_reason
                            rejected_attempts[sn_field] = sn_raw
                            safety_net_fields.add(sn_field)
                            if (
                                getattr(ctx, "strict_field_validation", False)
                                and sn_field in {"nationality", "date_of_birth"}
                                and sn_reason == "possible_typo"
                            ):
                                cands = list((vr_sn.details or {}).get("candidates") or [])
                                if cands:
                                    pending_entry = {
                                        "field": sn_field,
                                        "value": str(cands[0]),
                                        "raw_value": sn_raw,
                                        "candidates": cands[:3],
                                        "reason": "possible_typo",
                                    }
                                    ctx.pending_confirmation = pending_entry
                                    ctx.needs_confirmation[sn_field] = dict(pending_entry)
                            elif (
                                strict_on
                                and isinstance(ctx.pending_confirmation, dict)
                                and ctx.pending_confirmation.get("field") == sn_field
                            ):
                                ctx.pending_confirmation = None
                                ctx.needs_confirmation.pop(sn_field, None)
        trackable_attempts = {
            k: v for k, v in rejected_attempts.items()
            if rejected_reasons.get(k) not in {"greeting_only", "ambiguous_child_selection"}
        }
        reply = reply_text
        age_message, _warned, _blocked = _apply_age_grade_check(
            app_data,
            before,
            trackable_attempts,
            rejected_reasons,
            keep_pending=(
                getattr(ctx, "edit_field", None) in {"date_of_birth", "grade_applying_for"}
            ),
        )

        newly_rejected_corrections = _record_rejected_corrections(
            app_data, before, trackable_attempts, rejected_reasons
        )
        _clear_resolved_rejected_corrections(app_data, user_message, trackable_attempts)

        suppress_legacy_suffix = bool(
            (
                getattr(ctx, "strict_field_validation", False)
                or intl_on
                or getattr(ctx, "turn_signal", None) == "confirm_child_vs_parent_name"
            )
            and (reply or "").strip()
        )
        legacy_suffix_attempts = (
            {}
            if suppress_legacy_suffix
            else {
                k: v for k, v in trackable_attempts.items()
                if k not in safety_net_fields
                and rejected_reasons.get(k) not in _AGENT_NATIVE_REJECTION_CODES
            }
        )
        if legacy_suffix_attempts:
            rejection_parts = []
            for k, v in legacy_suffix_attempts.items():
                base_msg = age_message if (_blocked == k and age_message) else None
                if k in newly_rejected_corrections:
                    rejection_parts.append(
                        _format_rejected_correction_message(
                            k,
                            v,
                            newly_rejected_corrections[k]["kept_value"],
                            rejected_reasons.get(k),
                            base_message=base_msg,
                        )
                    )
                else:
                    rejection_parts.append(
                        base_msg if base_msg else _rejection_message(k, v, rejected_reasons.get(k))
                    )
            rejection_text = " ".join(rejection_parts)
            reply = f"{reply}\n\n{rejection_text}" if reply else rejection_text
        elif age_message:
            reply = f"{reply}\n\n{age_message}" if reply else age_message

        was_review = session.current_topic == "review"
        new_topic = ctx.topic
        if ctx.selected_school_ids and ctx.selected_school_ids != before_schools:
            if required_fields_complete(_app_fields(app_data), REQUIRED_FIELDS):
                active_rows = await self._query_active_schools({})
                active_ids = {str(r["id"]) for r in active_rows if r.get("status", "active") == "active"}
                submitted_ids = set(await self._get_already_submitted_school_ids(session))
                searched_ids = {str(x) for x in (getattr(ctx, "searched_school_ids", set()) or set())}
                if all(
                    sid in active_ids and sid not in submitted_ids and sid in searched_ids
                    for sid in ctx.selected_school_ids
                ):
                    app_data["_selected_school_ids"] = list(ctx.selected_school_ids)
                    new_topic = "documents"

        if new_topic != session.current_topic:
            ok = new_topic not in {"review", "schools", "documents"} or required_fields_complete(
                _app_fields(app_data), REQUIRED_FIELDS
            )
            if ok:
                trace_state_transition(session.current_topic, new_topic)
                session.current_topic = new_topic

        if (
            getattr(ctx, "confirm_single_word_name", False)
            and session.current_topic in {"welcome", "student_details"}
            and ctx.topic in {"welcome", "student_details"}
            and not app_data.get("student_full_name")
            and not diff
            and not getattr(ctx, "propose_fields_called", False)
            and getattr(ctx, "awaiting_field", None) in {None, "student_full_name"}
            and prior_pending is None
            and not isinstance(getattr(ctx, "pending_confirmation", None), dict)
            and not rejected_reasons
            and not errors
            and not _blocked
        ):
            cleaned_single = user_message.strip().rstrip(".!?").strip()
            same_as_prior_candidate = (
                strict_on
                and isinstance(prior_candidate, dict)
                and _name_key(prior_candidate.get("value")) == _name_key(cleaned_single)
            )
            skip_for_turn_signal = (
                getattr(ctx, "turn_signal", None) == "confirm_child_vs_parent_name"
                or (
                    strict_on
                    and getattr(ctx, "turn_signal", None)
                    in {"needs_more_name", "possible_existing_child"}
                )
            )
            awaiting_child_sel = _is_awaiting_child_selection(session.current_topic, app_data)
            zero_tool_name_ok = (
                not awaiting_child_sel
                or (bool(reply) and cleaned_single.casefold() in reply.casefold())
            )
            if (
                not skip_for_turn_signal
                and not same_as_prior_candidate
                and is_single_word_name(cleaned_single)
                and not is_greeting_or_chitchat_only(user_message)
                and not is_decline_marker(user_message)
                and cleaned_single.casefold() not in _NON_NAME_SINGLE_WORDS
                and not _is_skip_or_ack_phrase(user_message)
                and zero_tool_name_ok
            ):
                vr = _deterministic_validate_field("student_full_name", cleaned_single)
                if vr.valid and vr.value:
                    staged = {
                        "field": "student_full_name",
                        "value": vr.value,
                        "reason": "single_word_name",
                    }
                    ctx.pending_confirmation = dict(staged)
                    ctx.needs_confirmation["student_full_name"] = dict(staged)

        if (
            (strict_on or intl_on)
            and isinstance(prior_pending, dict)
            and getattr(ctx, "pending_confirmation", None) == prior_pending
        ):
            p_field_hygiene = str(prior_pending.get("field") or "")
            if (
                p_field_hygiene in rejected_reasons
                and rejected_reasons[p_field_hygiene] not in {
                    "possible_typo",
                    "pending_confirmation_active",
                    "evidence_not_in_message",
                    "value_not_stated_by_parent",
                }
            ) or p_field_hygiene in diff:
                ctx.pending_confirmation = None
                ctx.needs_confirmation.pop(p_field_hygiene, None)

        pending_conf = getattr(ctx, "pending_confirmation", None)
        has_pending_conf = False
        if isinstance(pending_conf, dict) and pending_conf.get("value"):
            pc_field = pending_conf.get("field")
            pc_reason = pending_conf.get("reason")
            if (
                pc_reason == "single_word_name"
                and pc_field == "student_full_name"
                and session.current_topic in {"welcome", "student_details"}
                and not app_data.get("student_full_name")
            ):
                has_pending_conf = True
            elif (
                pc_reason == "possible_existing_child"
                and pc_field == "student_full_name"
                and session.current_topic in {"welcome", "student_details"}
                and not app_data.get("student_full_name")
            ):
                has_pending_conf = True
            elif (
                pc_reason == "possible_typo"
                and pc_field in {"nationality", "date_of_birth"}
                and app_data.get(pc_field) != pending_conf.get("value")
            ):
                has_pending_conf = True
            elif (
                pc_reason == "phone_country_differs_from_nationality"
                and pc_field == "emergency_contact_phone"
                and app_data.get("emergency_contact_phone") != pending_conf.get("value")
            ):
                has_pending_conf = True
            elif (
                pc_reason == "phone_region_mismatch"
                and pc_field == "emergency_contact_phone"
                and app_data.get("emergency_contact_phone") != pending_conf.get("value")
            ):
                has_pending_conf = True

        after_fields = _app_fields(app_data)
        saved_any_field = any(
            after_fields.get(f) != before.get(f) and after_fields.get(f)
            for f in ALL_FIELDS
        )
        topic_changed = session.current_topic != topic_before_commit
        if (
            saved_any_field
            and not has_pending_conf
            and not rejected_reasons
            and not errors
            and not _blocked
            and not _warned
            and not topic_changed
        ):
            target_topic = session.current_topic
            while True:
                nxt_topic = _can_advance_agent_topic(target_topic, after_fields)
                if not nxt_topic or nxt_topic == target_topic:
                    break
                target_topic = nxt_topic
            if target_topic != session.current_topic:
                trace_state_transition(session.current_topic, target_topic)
                session.current_topic = target_topic
                ctx.topic = target_topic

        if (
            was_review
            and session.current_topic == "review"
            and bool(_CONFIRM_RE.match(user_message))
            and not rejected_reasons
            and not _blocked
        ):
            normalized_full, form_errors = validate_application_form(
                _app_fields(app_data), require_required=True
            )
            if not form_errors:
                for key, value in normalized_full.items():
                    if value is not None:
                        app_data[key] = value
                app_data["_draft_confirmed"] = True

        if has_pending_conf:
            app_data["_pending_confirmation"] = dict(pending_conf)
            app_data.pop("_single_word_name_candidate", None)
        else:
            app_data.pop("_pending_confirmation", None)
            cand_out = getattr(ctx, "single_word_name_candidate", None)
            if (
                strict_on
                and not app_data.get("student_full_name")
                and isinstance(cand_out, dict)
                and cand_out.get("value")
            ):
                app_data["_single_word_name_candidate"] = dict(cand_out)
            else:
                app_data.pop("_single_word_name_candidate", None)

        saved_fields_this_turn = {
            f for f in ALL_FIELDS if after_fields.get(f) != before.get(f) and after_fields.get(f)
        }
        raw_edit_field = getattr(ctx, "edit_field", None)
        requested_edit_field = (
            raw_edit_field
            if isinstance(raw_edit_field, str)
            and raw_edit_field in ALL_FIELDS
            and raw_edit_field not in diff
            and raw_edit_field not in saved_fields_this_turn
            and not has_pending_conf
            else None
        )
        app_data.pop("_edit_field", None)
        if isinstance(app_data.get("_pending_confirmation"), dict):
            _set_awaiting_field(
                app_data,
                str(app_data["_pending_confirmation"].get("field") or "student_full_name"),
            )
        elif (
            getattr(ctx, "turn_signal", None) == "confirm_child_vs_parent_name"
            and not app_data.get("student_full_name")
        ):
            _set_awaiting_field(app_data, "student_full_name")
        elif len(trackable_attempts) == 1:
            only_rejected = next(iter(trackable_attempts))
            if requested_edit_field == only_rejected:
                app_data["_edit_field"] = requested_edit_field
                _set_awaiting_field(app_data, requested_edit_field)
            else:
                keep_topic_awaiting = only_rejected in newly_rejected_corrections or (
                    getattr(ctx, "strict_field_validation", False)
                    and only_rejected not in TOPIC_FIELDS.get(session.current_topic, [])
                )
                if not keep_topic_awaiting:
                    _set_awaiting_field(app_data, only_rejected)
                else:
                    _set_awaiting_field(
                        app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                    )
        elif trackable_attempts or age_message:
            _set_awaiting_field(app_data, None, topic=session.current_topic)
        elif requested_edit_field is not None:
            app_data["_edit_field"] = requested_edit_field
            _set_awaiting_field(app_data, requested_edit_field)
        elif _has_pending_age_grade_warning(app_data):
            _set_awaiting_field(app_data, None, topic=session.current_topic)
        else:
            _set_awaiting_field(
                app_data, _next_missing_field_for_topic(session.current_topic, app_data)
            )

        history.append({"role": "assistant", "content": reply})
        session.application_data = app_data
        session.conversation_history = history
        session.updated_at = datetime.now(timezone.utc)
        await trace_persistence(self.db, "chatbot_session_flush")
        return self._session_to_response(session)

    async def process_response(self, session_id: UUID, parent_id: UUID, message: str) -> dict:
        return await run_parent_chatbot_request(self, session_id, parent_id, message)

    async def _process_response(self, session_id: UUID, parent_id: UUID, message: str) -> dict:
        session = await self._get_session(session_id, parent_id)
        before_fields = dict(_app_fields(session.application_data or {}))
        before_topic = session.current_topic
        result = await self._process_response_for_session(session, parent_id, message)
        after_fields = (
            result["application_data"]
            if isinstance(result, dict) and isinstance(result.get("application_data"), dict)
            else _app_fields(session.application_data or {})
        )
        after_topic = (
            result["current_topic"]
            if isinstance(result, dict) and isinstance(result.get("current_topic"), str)
            else session.current_topic
        )
        record_turn_progress(
            fields_changed=any(after_fields.get(f) != before_fields.get(f) for f in ALL_FIELDS),
            topic_changed=after_topic != before_topic,
            is_command=_is_chatbot_command_message(message),
        )
        return result

    async def _process_response_for_session(
        self, session: ChatbotSession, parent_id: UUID, message: str
    ) -> dict:

        history = list(session.conversation_history or [])
        previous_assistant_question = next(
            (
                str(entry.get("content") or "")
                for entry in reversed(history)
                if entry.get("role") == "assistant"
            ),
            "",
        )
        has_prior_assistant_turn = any(
            entry.get("role") == "assistant" for entry in history
        )
        awaiting_field = _resolve_awaiting_field(
            session.current_topic,
            session.application_data,
            has_prior_assistant_turn=has_prior_assistant_turn,
        )
        allow_bare_student_name = awaiting_field == "student_full_name"
        msg_count = sum(1 for h in history if h["role"] == "user")
        if msg_count >= settings.CHATBOT_MAX_MESSAGES_PER_SESSION:
            raise AppError(429, "Session message limit reached. Please review your application or switch to the form.")

        if not message.strip():
            history.append({"role": "assistant", "content": "Please enter a message so I can help with the application."})
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)

        if message == "__new_child__":
            app_data = dict(session.application_data or {})
            app_data["_skip_child_match"] = True
            app_data.pop("_pending_confirmation", None)
            app_data.pop("_single_word_name_candidate", None)
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, "student_full_name")
            session.application_data = app_data
            session.current_topic = "student_details"
            history.append({"role": "assistant", "content": "No problem! Let's start fresh. Please tell me your child's full name."})
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)

        if message == "__edit_details__":
            app_data = dict(session.application_data or {})
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, None)
            fields = _app_fields(app_data)
            field_list = _format_review_summary_lines(fields, prefix="• ", include_optional_tag=False)
            session.status = "active"
            session.current_topic = "review"
            session.application_data = app_data
            history.append({
                "role": "assistant",
                "content": (
                    "Sure! Here are your current details:\n\n"
                    + "\n".join(field_list)
                    + "\n\nWhich field would you like to change? Just tell me, e.g., "
                    "\"change the name to Ravi\" or \"update emergency phone to 9876543210\"."
                ),
            })
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)

        if message == "__continue_to_schools__":
            fields = _app_fields(session.application_data or {})
            missing_required, _ = _get_missing_fields(fields)
            if missing_required:
                first_missing = next(
                    (field for topic_fields in TOPIC_FIELDS.values() for field in topic_fields if field in missing_required),
                    missing_required[0],
                )
                session.current_topic = next(
                    (topic for topic, topic_fields in TOPIC_FIELDS.items() if first_missing in topic_fields),
                    session.current_topic,
                )
                app_data = dict(session.application_data or {})
                app_data.pop("_edit_field", None)
                _set_awaiting_field(app_data, first_missing)
                session.application_data = app_data
                history.append({
                    "role": "assistant",
                    "content": f"I still need {first_missing.replace('_', ' ')} before we can continue. Please provide it first.",
                })
                session.conversation_history = history
                session.updated_at = datetime.now(timezone.utc)
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)
            session.current_topic = "schools"
            app_data = dict(session.application_data or {})
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, None)
            app_data["_selected_school_ids"] = []
            already_submitted_ids = await self._get_already_submitted_school_ids(session)
            app_data["_already_submitted_school_ids"] = already_submitted_ids
            initial_filters = _normalize_school_filters({})
            app_data["_school_filters"] = dict(initial_filters)
            session.application_data = app_data
            matched_schools = await self._query_active_schools(initial_filters)
            if matched_schools:
                existing_searched = {str(x) for x in (app_data.get("_searched_school_ids") or [])}
                existing_searched.update(str(s["id"]) for s in matched_schools if s.get("id"))
                app_data["_searched_school_ids"] = sorted(existing_searched)
            history.append({
                "role": "assistant",
                "content": "Great! Now let's select the schools you'd like to apply to. Please pick from the list below and click 'Confirm Schools'.",
            })
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            resp = self._session_to_response(session)
            resp["school_filters"] = dict(initial_filters)
            resp["schools"] = matched_schools
            return resp

        if message.startswith("__select_schools__:"):
            missing_required, _ = _get_missing_fields(_app_fields(session.application_data or {}))
            if missing_required:
                app_data = dict(session.application_data or {})
                _set_awaiting_field(
                    app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                )
                session.application_data = app_data
                history.append({
                    "role": "assistant",
                    "content": "Please complete the required student details before selecting schools.",
                })
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)
            school_ids_str = message.split(":", 1)[1]
            raw_school_ids = [sid.strip() for sid in school_ids_str.split(",") if sid.strip()]
            if not raw_school_ids:
                app_data = dict(session.application_data or {})
                _set_awaiting_field(app_data, None, topic=session.current_topic)
                session.application_data = app_data
                history.append({"role": "assistant", "content": "Please select at least one school to continue."})
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)
            parsed_school_ids: list[UUID] = []
            seen_uuids: set[UUID] = set()
            invalid_ids = False
            for sid in raw_school_ids:
                try:
                    parsed_id = UUID(sid)
                except ValueError:
                    invalid_ids = True
                    break
                if parsed_id not in seen_uuids:
                    seen_uuids.add(parsed_id)
                    parsed_school_ids.append(parsed_id)
            if invalid_ids:
                app_data = dict(session.application_data or {})
                _set_awaiting_field(app_data, None, topic=session.current_topic)
                session.application_data = app_data
                history.append({
                    "role": "assistant",
                    "content": "One or more selected school IDs are invalid. Please choose schools from the active list.",
                })
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)

            active_schools = list(
                (
                    await self.db.scalars(
                        select(School).where(
                            School.id.in_(parsed_school_ids),
                            School.status == "active",
                        )
                    )
                ).all()
            )
            schools_by_id = {s.id: s for s in active_schools}
            if len(schools_by_id) != len(parsed_school_ids):
                app_data = dict(session.application_data or {})
                _set_awaiting_field(app_data, None, topic=session.current_topic)
                session.application_data = app_data
                history.append({
                    "role": "assistant",
                    "content": "Some selected schools are unavailable or inactive. Please choose only active schools.",
                })
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)

            school_ids = [str(uid) for uid in parsed_school_ids]
            app_data = dict(session.application_data or {})
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, None)
            app_data["_selected_school_ids"] = school_ids
            session.application_data = app_data
            prev_topic = session.current_topic
            session.current_topic = "documents"
            if prev_topic != "documents":
                trace_state_transition(prev_topic, "documents")
            selected_names = [schools_by_id[uid].name for uid in parsed_school_ids]
            extra_docs = set()
            for uid in parsed_school_ids:
                for d in schools_by_id[uid].required_documents or []:
                    if d not in ("birth_cert", "photo", "transcript"):
                        extra_docs.add(d)
            doc_msg = "Please upload the following documents:\n• Birth Certificate (required)\n• Recent Photograph (required)\n• Previous Transcripts (optional)"
            if extra_docs:
                for d in sorted(extra_docs):
                    doc_msg += f"\n• {d.replace('_', ' ').title()} (required by selected school)"
            history.append({
                "role": "assistant",
                "content": (
                    f"You've selected {len(selected_names)} school(s): {', '.join(selected_names)}.\n\n"
                    f"{doc_msg}\n\nPlease upload the documents below and click 'Submit Application'."
                ),
            })
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)

        if message == "__application_submitted__":
            selected_school_ids = (session.application_data or {}).get("_selected_school_ids") or []
            missing_required, _ = _get_missing_fields(_app_fields(session.application_data or {}))
            if missing_required or not selected_school_ids:
                app_data = dict(session.application_data or {})
                _set_awaiting_field(
                    app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                )
                session.application_data = app_data
                history.append({
                    "role": "assistant",
                    "content": "I can’t mark this chat as submitted until the required details and school selection are complete.",
                })
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)
            if not await self._has_verified_submitted_application(session, selected_school_ids):
                app_data = dict(session.application_data or {})
                _set_awaiting_field(app_data, None, topic=session.current_topic)
                session.application_data = app_data
                history.append({
                    "role": "assistant",
                    "content": "I couldn’t verify a submitted application with required documents for the selected schools yet. Please submit your application first.",
                })
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)
            app_data = dict(session.application_data or {})
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, None)
            session.application_data = app_data
            session.status = "submitted"
            history.append({
                "role": "assistant",
                "content": (
                    "Your application has been submitted successfully! "
                    "You'll receive email confirmations from each school. "
                    "You can track the status from your dashboard, or apply to more schools."
                ),
            })
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)

        if message == "__apply_more_schools__":
            session.status = "active"
            session.current_topic = "schools"
            app_data = dict(session.application_data or {})
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, None)
            app_data["_selected_school_ids"] = []
            already_submitted_ids = await self._get_already_submitted_school_ids(session)
            app_data["_already_submitted_school_ids"] = already_submitted_ids
            initial_filters = _normalize_school_filters({})
            app_data["_school_filters"] = dict(initial_filters)
            session.application_data = app_data
            matched_schools = await self._query_active_schools(initial_filters)
            if matched_schools:
                existing_searched = {str(x) for x in (app_data.get("_searched_school_ids") or [])}
                existing_searched.update(str(s["id"]) for s in matched_schools if s.get("id"))
                app_data["_searched_school_ids"] = sorted(existing_searched)
            history.append({
                "role": "assistant",
                "content": "Sure! Let's apply to more schools. Please select additional schools from the list below.",
            })
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            resp = self._session_to_response(session)
            resp["school_filters"] = dict(initial_filters)
            resp["schools"] = matched_schools
            return resp

        # Conversational school filtering: single source of truth backed by DB query (active schools only)
        if session.current_topic == "schools":
            history.append({"role": "user", "content": message})
            app_data = dict(session.application_data or {})
            _set_awaiting_field(app_data, None)
            applied_filters = _normalize_school_filters(app_data.get("_school_filters"))
            action = self._parse_school_filter_action(message)

            if action["clear_all"]:
                applied_filters = _normalize_school_filters({})
            for field_name in action["clear_fields"]:
                applied_filters[field_name] = ""
            for field_name, field_value in action["updates"].items():
                applied_filters[field_name] = field_value

            app_data["_school_filters"] = dict(applied_filters)
            matched_schools = await self._query_active_schools(applied_filters)
            if matched_schools:
                existing_searched = {str(x) for x in (app_data.get("_searched_school_ids") or [])}
                existing_searched.update(str(s["id"]) for s in matched_schools if s.get("id"))
                app_data["_searched_school_ids"] = sorted(existing_searched)
            session.application_data = app_data
            reply = _format_school_filter_reply(
                matched_schools,
                applied_filters,
                cleared=bool(action["clear_all"] and not action["updates"]),
            )
            history.append({"role": "assistant", "content": reply})
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            resp = self._session_to_response(session)
            resp["school_filters"] = dict(applied_filters)
            resp["schools"] = matched_schools
            return resp

        history.append({"role": "user", "content": message})

        if re.search(r"(?i)^\s*same as before[.!?\s]*$", message):
            app_data = dict(session.application_data or {})
            _set_awaiting_field(app_data, None, topic=session.current_topic)
            session.application_data = app_data
            history.append({
                "role": "assistant",
                "content": "What should be the same as before? Please tell me which detail you mean.",
            })
            session.conversation_history = history
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            return self._session_to_response(session)

        msg_lower = message.strip().lower()
        if _is_explicit_field_removal_request(message):
            target_field = _match_field_from_text(msg_lower)
            if target_field:
                app_data = dict(session.application_data or {})
                old_val = _app_fields(app_data).get(target_field)
                if old_val:
                    app_data.pop(target_field, None)
                    app_data.pop("_edit_field", None)
                    if target_field == "student_full_name":
                        app_data.pop("_pending_confirmation", None)
                        app_data.pop("_single_word_name_candidate", None)
                    tracked_rc = app_data.get("_rejected_corrections")
                    if isinstance(tracked_rc, dict) and target_field in tracked_rc:
                        tracked_rc = dict(tracked_rc)
                        tracked_rc.pop(target_field, None)
                        if tracked_rc:
                            app_data["_rejected_corrections"] = tracked_rc
                        else:
                            app_data.pop("_rejected_corrections", None)
                    label = target_field.replace("_", " ").title()
                    fields = _app_fields(app_data)
                    new_pct = _compute_completeness(fields, session.current_topic, session.status, app_data)

                    if target_field in REQUIRED_FIELDS:
                        session.status = "active"
                        for topic, topic_fields in TOPIC_FIELDS.items():
                            if target_field in topic_fields:
                                session.current_topic = topic
                                break
                        _set_awaiting_field(app_data, target_field)
                    elif session.current_topic not in TOPIC_FIELDS:
                        _set_awaiting_field(app_data, None)
                    else:
                        _set_awaiting_field(
                            app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                        )

                    history.append({
                        "role": "assistant",
                        "content": (
                            f"Done! I've removed {label} (was: \"{old_val}\"). "
                            f"Progress is now {new_pct}%."
                            + (f" Since {label} is required, please provide it again when you're ready."
                               if target_field in REQUIRED_FIELDS else "")
                        ),
                    })
                    session.application_data = app_data
                    session.conversation_history = history
                    session.updated_at = datetime.now(timezone.utc)
                    await trace_persistence(self.db, "chatbot_session_flush")
                    return self._session_to_response(session)
                else:
                    label = target_field.replace("_", " ").title()
                    if "_awaiting_field" not in app_data:
                        _set_awaiting_field(
                            app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                        )
                        session.application_data = app_data
                    history.append({
                        "role": "assistant",
                        "content": f"{label} is not currently set, so there's nothing to remove.",
                    })
                    session.conversation_history = history
                    session.updated_at = datetime.now(timezone.utc)
                    await trace_persistence(self.db, "chatbot_session_flush")
                    return self._session_to_response(session)

        strict_on_turn = bool(getattr(get_settings(), "AGENT_STRICT_FIELD_VALIDATION", False))
        possible_existing_child_signal: dict[str, Any] | None = None
        if strict_on_turn and session.current_topic in ("welcome", "student_details"):
            app_data_curr = dict(session.application_data or {})
            children_curr = app_data_curr.get("_children") or []
            pending_curr = app_data_curr.get("_pending_confirmation")
            if (
                isinstance(pending_curr, dict)
                and pending_curr.get("reason") == "possible_existing_child"
            ):
                child_reply = classify_child_match_reply(
                    message,
                    str(pending_curr.get("child_name", "")),
                    str(pending_curr.get("value", "")),
                )
                if child_reply == "same_child":
                    idx = pending_curr.get("child_index")
                    if (
                        isinstance(idx, int)
                        and 0 <= idx < len(children_curr)
                        and _name_key(children_curr[idx].get("name"))
                        == _name_key(pending_curr.get("child_name"))
                    ):
                        app_data_curr.pop("_pending_confirmation", None)
                        app_data_curr.pop("_single_word_name_candidate", None)
                        app_data_curr.pop("_skip_child_match", None)
                        session.application_data = app_data_curr
                        session.conversation_history = history
                        await trace_persistence(self.db, "chatbot_session_flush")
                        return await self.select_child(
                            session.id, session.parent_id, children_curr[idx]["id"]
                        )
                elif child_reply != "new_child" and children_curr:
                    m = match_saved_child(children_curr, message)
                    if m and m["match_type"] == "exact":
                        app_data_curr.pop("_pending_confirmation", None)
                        app_data_curr.pop("_single_word_name_candidate", None)
                        app_data_curr.pop("_skip_child_match", None)
                        session.application_data = app_data_curr
                        session.conversation_history = history
                        await trace_persistence(self.db, "chatbot_session_flush")
                        return await self.select_child(
                            session.id, session.parent_id, m["child"]["id"]
                        )
                    if m and m["match_type"] == "partial":
                        possible_existing_child_signal = {
                            "index": m["index"],
                            "display_name": m["display_name"],
                            "typed_name": m["typed_name"],
                        }
            elif children_curr:
                msg_lower_child = message.lower()
                apply_phrases = (
                    "apply for", "apply to", "want to apply", "like to apply", "enroll", "enrol",
                )
                explicitly_requesting = any(p in msg_lower_child for p in apply_phrases)
                eligible = (
                    (not app_data_curr.get("_skip_child_match") or explicitly_requesting)
                    and (not _app_fields(app_data_curr).get("student_full_name") or explicitly_requesting)
                )
                if eligible:
                    m = match_saved_child(children_curr, message)
                    if m and m["match_type"] == "exact":
                        app_data_curr.pop("_pending_confirmation", None)
                        app_data_curr.pop("_single_word_name_candidate", None)
                        app_data_curr.pop("_skip_child_match", None)
                        session.application_data = app_data_curr
                        session.conversation_history = history
                        await trace_persistence(self.db, "chatbot_session_flush")
                        return await self.select_child(
                            session.id, session.parent_id, m["child"]["id"]
                        )
                    if m and m["match_type"] == "partial":
                        possible_existing_child_signal = {
                            "index": m["index"],
                            "display_name": m["display_name"],
                            "typed_name": m["typed_name"],
                        }
        else:
            matched_child = self._match_child_by_name(session, message)
            if matched_child and session.current_topic in ("welcome", "student_details"):
                app_data = dict(session.application_data or {})
                app_data.pop("_skip_child_match", None)
                session.application_data = app_data
                session.conversation_history = history
                await trace_persistence(self.db, "chatbot_session_flush")
                return await self.select_child(session.id, session.parent_id, matched_child["id"])

        affirmative_replies = {
            "yes", "yeah", "yep", "yup", "y", "sure", "ok", "okay", "correct",
            "they did", "he did", "she did", "yes they did", "yes he did", "yes she did",
        }
        ack_only_replies = {"proceed", "continue", "ok", "okay", "go ahead", "carry on"}
        skip_words = {"skip", "no", "none", "no thanks", "nope", "na", "nah", "nothing"}
        skip_phrases = {
            "i dont know", "i don't know", "dont know", "don't know",
            "not sure", "no idea", "i have no idea", "i am not sure",
            "im not sure", "i'm not sure", "no clue",
            "skip all", "skip optional", "skip optionals",
        }
        msg_lower_stripped = message.strip().lower().rstrip(".!")
        awaiting_child_selection_turn = _is_awaiting_child_selection(
            session.current_topic, session.application_data
        )
        pending_age_warning = _has_pending_age_grade_warning(session.application_data)
        has_pending_confirmation = bool(
            (session.application_data or {}).get("_pending_confirmation")
            or possible_existing_child_signal
            or (strict_on_turn and (session.application_data or {}).get("_single_word_name_candidate"))
        )
        if not pending_age_warning and not has_pending_confirmation and msg_lower_stripped in affirmative_replies and session.current_topic in TOPIC_FIELDS:
            app_data = dict(session.application_data or {})
            validated_fields = _app_fields(app_data)
            required_here = [f for f in TOPIC_FIELDS[session.current_topic] if f in REQUIRED_FIELDS]
            missing_required = [f for f in required_here if not validated_fields.get(f)]
            if not missing_required:
                target_opt = (
                    awaiting_field
                    if (
                        awaiting_field in OPTIONAL_FIELDS
                        and awaiting_field in TOPIC_FIELDS[session.current_topic]
                        and not validated_fields.get(awaiting_field)
                    )
                    else None
                )
                if not target_opt:
                    target_opt = next(
                        (
                            f for f in TOPIC_FIELDS[session.current_topic]
                            if f in OPTIONAL_FIELDS and not validated_fields.get(f)
                        ),
                        None,
                    )
                if target_opt:
                    _set_awaiting_field(app_data, target_opt)
                    detail_prompt = _narrow_missing_field_prompt(target_opt, previous_assistant_question)
                    history.append({"role": "assistant", "content": detail_prompt})
                    session.application_data = app_data
                    session.conversation_history = history
                    session.updated_at = datetime.now(timezone.utc)
                    await trace_persistence(self.db, "chatbot_session_flush")
                    return self._session_to_response(session)

        if (
            not pending_age_warning
            and not has_pending_confirmation
            and not awaiting_child_selection_turn
            and msg_lower_stripped in ack_only_replies
            and session.current_topic in TOPIC_FIELDS
        ):
            app_data = dict(session.application_data or {})
            validated_fields = _app_fields(app_data)
            first_missing = next(
                (f for f in TOPIC_FIELDS[session.current_topic] if not validated_fields.get(f)),
                None,
            )
            if first_missing:
                _set_awaiting_field(app_data, first_missing)
                reask = _build_dynamic_transition(
                    session.current_topic, validated_fields, include_preface=False
                )
                if previous_assistant_question and reask.strip() == previous_assistant_question.strip():
                    reask = _narrow_missing_field_prompt(first_missing, previous_assistant_question)
                history.append({"role": "assistant", "content": reask})
                session.application_data = app_data
                session.conversation_history = history
                session.updated_at = datetime.now(timezone.utc)
                await trace_persistence(self.db, "chatbot_session_flush")
                return self._session_to_response(session)

        is_skip = msg_lower_stripped in skip_words or msg_lower_stripped in skip_phrases
        if not pending_age_warning and not has_pending_confirmation and is_skip and session.current_topic in TOPIC_FIELDS:
            app_data = dict(session.application_data or {})

            required_here = [f for f in TOPIC_FIELDS[session.current_topic] if f in REQUIRED_FIELDS]
            validated_fields = _app_fields(app_data)
            missing_required = [f for f in required_here if not validated_fields.get(f)]

            if not missing_required:
                target_opt = (
                    awaiting_field
                    if (
                        awaiting_field in OPTIONAL_FIELDS
                        and awaiting_field in TOPIC_FIELDS[session.current_topic]
                        and not validated_fields.get(awaiting_field)
                    )
                    else None
                )
                explicit_multi_skip = (
                    msg_lower_stripped in {"skip all", "skip optional", "skip optionals"}
                    or (
                        msg_lower_stripped == "skip"
                        and "say 'skip' to continue" in previous_assistant_question.lower()
                    )
                )
                updated_optional = False
                verified_declines = {
                    str(x) for x in (app_data.get("_verified_declined_optionals") or [])
                    if str(x) in OPTIONAL_FIELDS
                }
                if target_opt and not validated_fields.get(target_opt):
                    app_data[target_opt] = "None"
                    verified_declines.add(target_opt)
                    updated_optional = True
                elif explicit_multi_skip:
                    for f in TOPIC_FIELDS[session.current_topic]:
                        if f in OPTIONAL_FIELDS and not validated_fields.get(f):
                            app_data[f] = "None"
                            verified_declines.add(f)
                            updated_optional = True
                if updated_optional:
                    app_data["_verified_declined_optionals"] = sorted(verified_declines)

                validated_after = _app_fields(app_data)
                remaining_in_topic = [
                    f for f in TOPIC_FIELDS[session.current_topic]
                    if not validated_after.get(f)
                ]
                if not remaining_in_topic:
                    ack = _format_saved_acknowledgement(validated_fields, validated_after)
                    nxt = _next_topic(session.current_topic)
                    if nxt:
                        trace_state_transition(session.current_topic, nxt)
                        session.current_topic = nxt
                    _set_awaiting_field(
                        app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                    )
                    if session.current_topic == "review":
                        missing_m, _ = _get_missing_fields(validated_after)
                        if not missing_m:
                            summary_lines = _format_review_summary_lines(validated_after)
                            history.append({
                                "role": "assistant",
                                "content": f"{ack}All details collected! Here's a summary:\n" + "\n".join(summary_lines) + "\n\nPlease review and click 'Select Schools' to continue.",
                            })
                        else:
                            history.append({"role": "assistant", "content": f"{ack}No problem! Let's move on."})
                    else:
                        transition = _build_dynamic_transition(
                            session.current_topic, validated_after, include_preface=True
                        )
                        history.append({"role": "assistant", "content": f"{ack}{transition}"})
                    session.application_data = app_data
                    session.conversation_history = history
                    session.updated_at = datetime.now(timezone.utc)
                    await trace_persistence(self.db, "chatbot_session_flush")
                    return self._session_to_response(session)

                if updated_optional or remaining_in_topic:
                    _set_awaiting_field(
                        app_data, _next_missing_field_for_topic(session.current_topic, app_data)
                    )
                    next_prompt = _build_dynamic_transition(session.current_topic, validated_after)
                    if updated_optional and target_opt:
                        label = target_opt.replace("_", " ").title()
                        next_prompt = f"Got it, noted {label}: None. {next_prompt}"
                    elif previous_assistant_question and next_prompt.strip() == previous_assistant_question.strip() and remaining_in_topic:
                        next_prompt = _narrow_missing_field_prompt(remaining_in_topic[0], previous_assistant_question)
                    history.append({"role": "assistant", "content": next_prompt})
                    session.application_data = app_data
                    session.conversation_history = history
                    session.updated_at = datetime.now(timezone.utc)
                    await trace_persistence(self.db, "chatbot_session_flush")
                    return self._session_to_response(session)
            # else: required fields still missing — fall through to LLM

        agent_mode = _agent_mode()
        turn_failed_providers: dict[str, str] = {}
        shadow_before_fields: dict[str, Any] | None = None
        if agent_mode != "off" and session.current_topic in _AGENT_TOPICS:
            if agent_mode == "shadow":
                shadow_before_fields = dict(_app_fields(session.application_data or {}))
            agent_response = await self._try_agent_turn(
                session,
                history,
                message,
                agent_mode,
                allow_bare_name=allow_bare_student_name,
                awaiting_field=awaiting_field,
                failed_providers=turn_failed_providers,
                possible_existing_child=possible_existing_child_signal,
            )
            if agent_response is not None:
                return agent_response

        outage_skip = {
            p: c for p, c in turn_failed_providers.items() if c in _OUTAGE_FAILURE_CATEGORIES
        }

        def _finalize_shadow(sess: ChatbotSession) -> None:
            if shadow_before_fields is None:
                return
            after_fields = _app_fields(sess.application_data or {})
            legacy_changed = sorted(k for k, v in after_fields.items() if shadow_before_fields.get(k) != v)
            finalize_agent_shadow_comparison(
                legacy_topic=sess.current_topic,
                legacy_changed_fields=legacy_changed,
            )

        if session.current_topic == "review":
            app_data = dict(session.application_data or {})
            old_snapshot = dict(_app_fields(app_data))
            changed_fields: list[str] = []
            review_rejected: dict[str, str] = {}

            review_messages = _build_messages(session, message)
            llm_result = await (
                _call_llm(review_messages, skip_providers=outage_skip)
                if outage_skip
                else _call_llm(review_messages)
            )
            app_data, rejected = trace_validated_merge(merge_validated_fields,
                app_data,
                llm_result.get("extracted_fields") or {},
                raw_input=message,
                allow_bare_name=allow_bare_student_name,
            )
            review_rejected = {
                key: raw_value for key, (raw_value, _reason) in rejected.items()
            }
            review_reasons = {key: reason for key, (_raw_value, reason) in rejected.items()}

            def merge_review_candidate(field: str, value: str) -> None:
                nonlocal app_data
                app_data, candidate_rejections = trace_validated_merge(merge_validated_fields,
                    app_data,
                    {field: value},
                    raw_input=message,
                    allow_bare_name=allow_bare_student_name,
                )
                if field in candidate_rejections:
                    rejected_value, reason = candidate_rejections[field]
                    review_rejected[field] = rejected_value
                    review_reasons[field] = reason
                else:
                    review_rejected.pop(field, None)
                    review_reasons.pop(field, None)

            raw_date_issue = date_of_birth_issue_from_message(message)
            if raw_date_issue and "date_of_birth" not in review_rejected:
                review_rejected["date_of_birth"] = message.strip()
                review_reasons["date_of_birth"] = raw_date_issue
            elif has_conflicting_date_mentions(message) and "date_of_birth" not in review_rejected:
                review_rejected["date_of_birth"] = message.strip()
                review_reasons["date_of_birth"] = "conflicting_date_mentions"
            if has_negated_gender_mention(message) and "gender" not in review_rejected:
                review_rejected["gender"] = message.strip()
                review_reasons["gender"] = "negated_gender_mention"

            # Rule-based fallback: try to extract fields the LLM missed
            target_field = _match_field_from_text(message)
            if target_field and target_field not in (llm_result.get("extracted_fields") or {}):
                raw_val = re.sub(
                    r"(?i)^.*?(?:update|change|set|modify|correct|fix)\s+(?:\w+\s+){0,3}(?:to|:)\s*",
                    "", message,
                ).strip().rstrip(".,!?")
                if not raw_val:
                    colon_match = re.search(r"[:\-]\s*(.+)", message)
                    if colon_match:
                        raw_val = colon_match.group(1).strip()
                if raw_val:
                    merge_review_candidate(target_field, raw_val)

            # Direct DOB extraction from the message
            dob_m = re.search(r'(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})', message)
            if dob_m and not date_of_birth_issue_from_message(message) and not has_conflicting_date_mentions(message):
                raw_dob = f"{dob_m.group(1)}/{dob_m.group(2)}/{dob_m.group(3)}"
                merge_review_candidate("date_of_birth", raw_dob)
            elif not dob_m and not date_of_birth_issue_from_message(message) and not has_conflicting_date_mentions(message):
                dob_m2 = re.search(r'(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})', message)
                if dob_m2:
                    raw_dob = f"{dob_m2.group(1)}-{dob_m2.group(2)}-{dob_m2.group(3)}"
                    merge_review_candidate("date_of_birth", raw_dob)

            # Direct phone extraction (supports +CC formats and plain 10-digit)
            phone_m = re.search(r'(\+?\d[\d\s\-]{7,15}\d)', message)
            if phone_m and "emergency_contact_phone" not in (llm_result.get("extracted_fields") or {}):
                merge_review_candidate("emergency_contact_phone", phone_m.group(1))

            review_had_pending_warning = _has_pending_age_grade_warning(app_data)
            age_grade_msg, age_grade_warned, age_grade_blocked_field = _apply_age_grade_check(
                app_data, old_snapshot, review_rejected, review_reasons
            )
            review_confirmed_kept = _clear_resolved_rejected_corrections(
                app_data, message, review_rejected
            )
            review_rejected_corrections = _record_rejected_corrections(
                app_data, old_snapshot, review_rejected, review_reasons
            )

            new_fields = _app_fields(app_data)
            for f in ALL_FIELDS:
                if new_fields.get(f) != old_snapshot.get(f):
                    changed_fields.append(f)

            missing_m, _ = _get_missing_fields(new_fields)

            if review_rejected:
                rejection_parts = []
                for k, v in review_rejected.items():
                    base_msg = (
                        age_grade_msg
                        if (age_grade_blocked_field == k and age_grade_msg)
                        else None
                    )
                    if k in review_rejected_corrections:
                        rejection_parts.append(
                            _format_rejected_correction_message(
                                k,
                                v,
                                review_rejected_corrections[k]["kept_value"],
                                review_reasons.get(k),
                                base_message=base_msg,
                            )
                        )
                    else:
                        rejection_parts.append(
                            base_msg if base_msg else _rejection_message(k, v, review_reasons.get(k))
                        )
                if changed_fields:
                    labels = [f.replace("_", " ").title() for f in changed_fields]
                    history.append({
                        "role": "assistant",
                        "content": f"Updated: {', '.join(labels)}. However: {' '.join(rejection_parts)}",
                    })
                else:
                    history.append({
                        "role": "assistant",
                        "content": " ".join(rejection_parts),
                    })
            elif age_grade_warned and age_grade_msg:
                if changed_fields:
                    labels = [f.replace("_", " ").title() for f in changed_fields]
                    history.append({
                        "role": "assistant",
                        "content": f"Updated: {', '.join(labels)}. {age_grade_msg}",
                    })
                else:
                    history.append({"role": "assistant", "content": age_grade_msg})
            elif changed_fields:
                labels = [f.replace("_", " ").title() for f in changed_fields]
                if not missing_m:
                    history.append({
                        "role": "assistant",
                        "content": f"Done! Updated: {', '.join(labels)}. Your application is ready — click 'Select Schools' to continue.",
                    })
                else:
                    history.append({
                        "role": "assistant",
                        "content": f"Updated: {', '.join(labels)}. But we're still missing: {', '.join(f.replace('_', ' ').title() for f in missing_m)}. Could you provide those?",
                    })
            elif review_confirmed_kept:
                kept_summary = ", ".join(
                    f"{f.replace('_', ' ').lower()} ({val})" for f, val in review_confirmed_kept
                )
                history.append({
                    "role": "assistant",
                    "content": f"Got it, I've kept the saved {kept_summary}. Your application is ready — click 'Select Schools' to continue.",
                })
            elif review_had_pending_warning and not _has_pending_age_grade_warning(app_data):
                history.append({
                    "role": "assistant",
                    "content": "Got it, I've kept both the date of birth and grade as entered. Your application is ready — click 'Select Schools' to continue.",
                })
            else:
                raw_review_edit_field = llm_result.get("edit_field")
                review_edit_field = (
                    raw_review_edit_field
                    if isinstance(raw_review_edit_field, str)
                    and raw_review_edit_field in ALL_FIELDS
                    and raw_review_edit_field not in changed_fields
                    else None
                )
                if review_edit_field is not None:
                    app_data["_edit_field"] = review_edit_field
                    _set_awaiting_field(app_data, review_edit_field)
                    history.append({"role": "assistant", "content": llm_result["message"]})
                    session.conversation_history = history
                    session.application_data = app_data
                    session.updated_at = datetime.now(timezone.utc)
                    await trace_persistence(self.db, "chatbot_session_flush")
                    _finalize_shadow(session)
                    return self._session_to_response(session)
                history.append({
                    "role": "assistant",
                    "content": (
                        "I couldn't identify what to update from your message. "
                        "Please try like this:\n"
                        '• "change name to Ravi Kumar"\n'
                        '• "update DOB to 15/03/2010"\n'
                        '• "set grade to Grade 5"\n'
                        '• "update emergency phone to 9876543210"'
                    ),
                })
            app_data.pop("_edit_field", None)
            _set_awaiting_field(app_data, None)
            session.conversation_history = history
            session.application_data = app_data
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")
            _finalize_shadow(session)
            return self._session_to_response(session)

        messages = _build_messages(session, message)
        llm_result = await (
            _call_llm(messages, skip_providers=outage_skip)
            if outage_skip
            else _call_llm(messages)
        )

        app_data = dict(session.application_data or {})
        fields_before_turn = _app_fields(app_data)
        if (
            session.current_topic in {"welcome", "student_details"}
            and bool(app_data.get("_children"))
            and not app_data.get("_skip_child_match")
            and not fields_before_turn.get("student_full_name")
            and _is_explicit_new_child_choice(message)
        ):
            app_data["_skip_child_match"] = True
        extracted_candidates = dict(llm_result.get("extracted_fields") or {})
        if (
            _is_awaiting_child_selection(session.current_topic, app_data)
            and "student_full_name" in extracted_candidates
        ):
            raw_cand = str(extracted_candidates.get("student_full_name") or "").strip().rstrip(".!?").strip()
            if (
                raw_cand.casefold() in _NON_NAME_SINGLE_WORDS
                or _is_skip_or_ack_phrase(raw_cand)
            ):
                extracted_candidates.pop("student_full_name", None)
        if (
            awaiting_field == "previous_marks"
            and "previous_school_name" in extracted_candidates
            and is_bare_numeric_value(extracted_candidates["previous_school_name"])
            and not re.search(r"(?i)\bschool\b", message)
        ):
            rerouted_val = extracted_candidates.pop("previous_school_name")
            extracted_candidates.setdefault("previous_marks", rerouted_val)
        app_data, rejected = trace_validated_merge(merge_validated_fields,
            app_data,
            extracted_candidates,
            raw_input=message,
            allow_bare_name=allow_bare_student_name,
        )
        rejected_fields = {key: raw for key, (raw, _reason) in rejected.items()}
        rejected_reasons = {key: reason for key, (_raw, reason) in rejected.items()}

        # A date may be rejected from the raw input even if the model failed to
        # return a DOB candidate; keep the correction request deterministic.
        raw_date_issue = date_of_birth_issue_from_message(message)
        if raw_date_issue and "date_of_birth" not in rejected_fields:
            rejected_fields["date_of_birth"] = message.strip()
            rejected_reasons["date_of_birth"] = raw_date_issue
        elif has_conflicting_date_mentions(message) and "date_of_birth" not in rejected_fields:
            rejected_fields["date_of_birth"] = message.strip()
            rejected_reasons["date_of_birth"] = "conflicting_date_mentions"
        if has_negated_gender_mention(message) and "gender" not in rejected_fields:
            rejected_fields["gender"] = message.strip()
            rejected_reasons["gender"] = "negated_gender_mention"

        # Rule-based fallback: catch fields the LLM missed
        msg_stripped = message.strip()
        fallback_extracted = []

        if not app_data.get("grade_applying_for") and "grade_applying_for" not in rejected_fields:
            msg_lower = msg_stripped.lower()
            is_grade_input = bool(re.match(r'^\d{1,2}$', msg_stripped)) or \
                bool(re.match(r'^(grade|class|std|standard|nursery|lkg|ukg)\s*\d*$', msg_lower, re.IGNORECASE))
            if is_grade_input:
                grade_val = _validate_field("grade_applying_for", msg_stripped)
                if grade_val:
                    app_data["grade_applying_for"] = grade_val
                    fallback_extracted.append("grade_applying_for")

        # Do not infer a gender value from relationship words or pronouns.

        phone_match_fb = re.search(r'(\+?\d[\d\s\-]{7,15}\d)', msg_stripped)
        if phone_match_fb and "emergency_contact_phone" not in (llm_result.get("extracted_fields") or {}):
            validated_phone = _validate_field("emergency_contact_phone", phone_match_fb.group(1))
            if validated_phone:
                app_data["emergency_contact_phone"] = validated_phone
                fallback_extracted.append("emergency_contact_phone")

        if "date_of_birth" not in (llm_result.get("extracted_fields") or {}) and "date_of_birth" not in rejected_fields and not date_of_birth_issue_from_message(message) and not has_conflicting_date_mentions(message):
            raw_dob_candidate: str | None = None
            dob_m = re.search(r'(?<!\d)(\d{4})[-/:.](\d{1,2})[-/:.](\d{1,2})(?!\d)', msg_stripped)
            if dob_m:
                raw_dob_candidate = f"{dob_m.group(1)}-{dob_m.group(2).zfill(2)}-{dob_m.group(3).zfill(2)}"
            else:
                dob_m2 = re.search(r'(?<!\d)(\d{1,2})[-/:.](\d{1,2})[-/:.](\d{4})(?!\d)', msg_stripped)
                if dob_m2:
                    raw_dob_candidate = f"{dob_m2.group(1)}/{dob_m2.group(2)}/{dob_m2.group(3)}"
                else:
                    dob_spelled = re.search(
                        r'(?i)\b(?:\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4}|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?[,]?\s+\d{4})\b',
                        msg_stripped,
                    )
                    if dob_spelled:
                        raw_dob_candidate = dob_spelled.group(0)
            if raw_dob_candidate:
                dob_result = _deterministic_validate_field("date_of_birth", raw_dob_candidate, raw_input=message)
                if dob_result.valid:
                    app_data["date_of_birth"] = dob_result.value
                    fallback_extracted.append("date_of_birth")
                else:
                    rejected_fields["date_of_birth"] = raw_dob_candidate
                    if dob_result.reason:
                        rejected_reasons["date_of_birth"] = dob_result.reason

        age_grade_msg, age_grade_warned, age_grade_blocked_field = _apply_age_grade_check(
            app_data,
            fields_before_turn,
            rejected_fields,
            rejected_reasons,
        )
        confirmed_kept = _clear_resolved_rejected_corrections(
            app_data,
            message,
            rejected_fields,
        )
        newly_rejected_corrections = _record_rejected_corrections(
            app_data,
            fields_before_turn,
            rejected_fields,
            rejected_reasons,
        )

        bot_message = llm_result["message"]

        if fallback_extracted:
            labels = [f.replace("_", " ").title() for f in fallback_extracted]
            cur = session.current_topic
            still_need = [
                f.replace("_", " ").title()
                for f in (TOPIC_FIELDS.get(cur) or [])
                if not app_data.get(f)
            ]
            if still_need:
                bot_message = f"Got it, noted {', '.join(labels)}! I still need: {', '.join(still_need)}. Could you provide those?"
            else:
                bot_message = f"Got it, noted {', '.join(labels)}! Let me check what's next."

        if rejected_fields:
            rejection_parts = []
            for k, v in rejected_fields.items():
                base_msg = (
                    age_grade_msg
                    if (age_grade_blocked_field == k and age_grade_msg)
                    else None
                )
                if k in newly_rejected_corrections:
                    rejection_parts.append(
                        _format_rejected_correction_message(
                            k,
                            v,
                            newly_rejected_corrections[k]["kept_value"],
                            rejected_reasons.get(k),
                            base_message=base_msg,
                        )
                    )
                else:
                    rejection_parts.append(
                        base_msg if base_msg else _rejection_message(k, v, rejected_reasons.get(k))
                    )
            updated_labels = [
                f"{field.replace('_', ' ').title()}: {app_data[field]}"
                for field in ALL_FIELDS
                if fields_before_turn.get(field) != app_data.get(field) and app_data.get(field)
            ]
            if updated_labels:
                bot_message = f"Thanks, I’ve noted {', '.join(updated_labels)}. " + " ".join(rejection_parts)
            else:
                bot_message = " ".join(rejection_parts)
            all_rejected_had_saved_value = bool(newly_rejected_corrections) and (
                len(newly_rejected_corrections) == len(rejected_fields)
            )
            if all_rejected_had_saved_value and session.current_topic in TOPIC_FIELDS:
                validated_now = _app_fields(app_data)
                if any(not validated_now.get(f) for f in TOPIC_FIELDS[session.current_topic]):
                    pending_question = _build_dynamic_transition(
                        session.current_topic, validated_now, include_preface=False
                    )
                    bot_message = f"{bot_message} {pending_question}"
        elif age_grade_warned and age_grade_msg:
            updated_labels = [
                f"{field.replace('_', ' ').title()}: {app_data[field]}"
                for field in ALL_FIELDS
                if fields_before_turn.get(field) != app_data.get(field) and app_data.get(field)
            ]
            if updated_labels:
                bot_message = f"Thanks, I’ve noted {', '.join(updated_labels)}. {age_grade_msg}"
            else:
                bot_message = age_grade_msg
        required_completion_cache: dict[tuple[str, frozenset[str]], bool] = {}
        already_gave_details = bool(
            re.search(r"(?i)\b(already gave|already told|provided).{0,30}\b(name|details)\b", message)
        )
        if session.current_topic in TOPIC_FIELDS and not rejected_fields and not age_grade_warned:
            required_for_topic = {
                field for field in TOPIC_FIELDS[session.current_topic]
                if field in REQUIRED_FIELDS
            }
            completion_key = (session.current_topic, frozenset(required_for_topic))
            required_complete = trace_required_fields(
                required_fields_complete, app_data, required_for_topic
            )
            required_completion_cache[completion_key] = required_complete
            if not required_complete:
                next_question = _build_dynamic_transition(session.current_topic, app_data)
                acknowledgement = _format_saved_acknowledgement(
                    fields_before_turn, _app_fields(app_data)
                )
                if not acknowledgement and confirmed_kept:
                    kept_summary = ", ".join(
                        f"{f.replace('_', ' ').lower()} ({val})" for f, val in confirmed_kept
                    )
                    acknowledgement = f"Got it, I've kept the saved {kept_summary}. "
                if already_gave_details and not app_data.get("student_full_name"):
                    acknowledgement = "I’m sorry, I don’t have the student’s name saved in this chat. "
                bot_message = acknowledgement + next_question
        if already_gave_details and not rejected_fields and not age_grade_warned and session.current_topic not in TOPIC_FIELDS:
            bot_message = _build_dynamic_transition(session.current_topic, _app_fields(app_data))
        last_bot = next(
            (m["content"] for m in reversed(history) if m["role"] == "assistant"),
            None,
        )

        history.append({"role": "assistant", "content": bot_message})

        current_topic = session.current_topic

        # Handle legacy "documents" topic from old sessions and welcome fallback
        if current_topic == "documents":
            current_topic = "review"
        elif current_topic == "welcome":
            current_topic = "student_details"

        topic_advanced = False

        while True:
            advanced_this_round = False
            if current_topic in TOPIC_FIELDS:
                required_for_topic = [
                    f for f in TOPIC_FIELDS[current_topic]
                    if f in REQUIRED_FIELDS
                ]
                completion_key = (current_topic, frozenset(required_for_topic))
                if completion_key in required_completion_cache:
                    all_required_done = required_completion_cache.pop(completion_key)
                else:
                    all_required_done = trace_required_fields(
                        required_fields_complete, app_data, set(required_for_topic)
                    )
                if all_required_done and not rejected_fields and not age_grade_warned:
                    raw_loop_edit = llm_result.get("edit_field")
                    if (
                        isinstance(raw_loop_edit, str)
                        and raw_loop_edit in ALL_FIELDS
                        and _app_fields(app_data).get(raw_loop_edit)
                        == fields_before_turn.get(raw_loop_edit)
                    ):
                        break
                    validated_now = _app_fields(app_data)
                    optional_for_topic = [
                        f for f in TOPIC_FIELDS[current_topic]
                        if f in OPTIONAL_FIELDS and not validated_now.get(f)
                    ]
                    if optional_for_topic:
                        next_opt_q = _build_dynamic_transition(current_topic, validated_now)
                        ack = (
                            _format_saved_acknowledgement(fields_before_turn, validated_now)
                            if not topic_advanced else ""
                        )
                        if not ack and confirmed_kept and not topic_advanced:
                            kept_summary = ", ".join(
                                f"{f.replace('_', ' ').lower()} ({val})" for f, val in confirmed_kept
                            )
                            ack = f"Got it, I've kept the saved {kept_summary}. "
                        history[-1] = {
                            "role": "assistant",
                            "content": ack + next_opt_q,
                        }
                        break
                    nxt = _next_topic(current_topic)
                    if nxt:
                        current_topic = nxt
                        topic_advanced = True
                        advanced_this_round = True
            # Topic advancement is derived from backend state and explicit
            # workflow actions. The model's topic_complete is advisory only.
            if not advanced_this_round:
                break

        if topic_advanced:
            validated_final = _app_fields(app_data)
            ack = _format_saved_acknowledgement(fields_before_turn, validated_final)
            if not ack and confirmed_kept:
                kept_summary = ", ".join(
                    f"{f.replace('_', ' ').lower()} ({val})" for f, val in confirmed_kept
                )
                ack = f"Got it, I've kept the saved {kept_summary}. "
            if current_topic == "review":
                missing_m, _ = _get_missing_fields(validated_final)
                if not missing_m:
                    summary_lines = []
                    for f in ALL_FIELDS:
                        label = f.replace("_", " ").title()
                        val = validated_final.get(f)
                        opt = " (Optional)" if f in OPTIONAL_FIELDS else ""
                        summary_lines.append(f"  - {label}{opt}: {val or '—'}")
                    summary = "\n".join(summary_lines)
                    review_msg = TOPIC_TRANSITIONS.get("review", "Please review your details.")
                    history[-1] = {
                        "role": "assistant",
                        "content": f"{ack}{review_msg}\n\n{summary}",
                    }
                else:
                    current_topic = session.current_topic
                    topic_advanced = False
            else:
                transition = _build_dynamic_transition(current_topic, app_data, include_preface=True)
                history[-1] = {"role": "assistant", "content": f"{ack}{transition}"}

        if last_bot and history and history[-1]["role"] == "assistant" and history[-1]["content"].strip() == last_bot.strip():
            if current_topic in TOPIC_FIELDS:
                validated_final = _app_fields(app_data)
                first_missing = next(
                    (f for f in TOPIC_FIELDS[current_topic] if not validated_final.get(f)),
                    None,
                )
                if first_missing:
                    history[-1] = {
                        "role": "assistant",
                        "content": _narrow_missing_field_prompt(first_missing, last_bot),
                    }
                else:
                    history[-1] = {
                        "role": "assistant",
                        "content": "Great, I have everything I need for this section! Let me move on.",
                    }

        raw_edit_field = llm_result.get("edit_field")
        legacy_edit_field = (
            raw_edit_field
            if isinstance(raw_edit_field, str)
            and raw_edit_field in ALL_FIELDS
            and _app_fields(app_data).get(raw_edit_field) == fields_before_turn.get(raw_edit_field)
            else None
        )
        app_data.pop("_edit_field", None)
        if rejected_fields:
            if (
                all_rejected_had_saved_value
                and current_topic in TOPIC_FIELDS
                and _next_missing_field_for_topic(current_topic, app_data)
            ):
                _set_awaiting_field(
                    app_data, _next_missing_field_for_topic(current_topic, app_data)
                )
            elif len(rejected_fields) == 1 and next(iter(rejected_fields)) not in newly_rejected_corrections:
                _set_awaiting_field(app_data, next(iter(rejected_fields)))
            else:
                _set_awaiting_field(app_data, None, topic=current_topic)
        elif age_grade_warned:
            _set_awaiting_field(app_data, None, topic=current_topic)
        elif legacy_edit_field is not None:
            app_data["_edit_field"] = legacy_edit_field
            _set_awaiting_field(app_data, legacy_edit_field)
        else:
            _set_awaiting_field(app_data, _next_missing_field_for_topic(current_topic, app_data))

        session.conversation_history = history
        session.application_data = app_data
        if session.current_topic != current_topic:
            trace_state_transition(session.current_topic, current_topic)
        session.current_topic = current_topic
        session.updated_at = datetime.now(timezone.utc)
        await trace_persistence(self.db, "chatbot_session_flush")

        _finalize_shadow(session)
        return self._session_to_response(session)

    async def get_summary(self, session_id: UUID, parent_id: UUID) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.summary",
            lambda: self._get_summary(session_id, parent_id),
            session_id=session_id,
        )

    async def _get_summary(self, session_id: UUID, parent_id: UUID) -> dict:
        session = await self._get_session(session_id, parent_id)
        raw = session.application_data or {}
        fields = _app_fields(raw)
        missing_m, missing_o = _get_missing_fields(fields)
        summary = {
            "session_id": str(session.id),
            "application_data": fields,
            "completeness": _compute_completeness(fields, session.current_topic, session.status, raw),
            "missing_fields": missing_m,
            "missing_mandatory": missing_m,
            "missing_optional": missing_o,
            "status": session.status,
        }
        if raw.get("_rejected_corrections"):
            summary["rejected_corrections"] = {
                k: dict(v) for k, v in raw["_rejected_corrections"].items()
                if isinstance(v, dict)
            }
        return summary

    async def switch_to_form(self, session_id: UUID, parent_id: UUID) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.switch_to_form",
            lambda: self._switch_to_form(session_id, parent_id),
            session_id=session_id,
        )

    async def _switch_to_form(self, session_id: UUID, parent_id: UUID) -> dict:
        session = await self.db.scalar(
            select(ChatbotSession).where(
                ChatbotSession.id == session_id,
                ChatbotSession.parent_id == parent_id,
            )
        )
        if not session:
            raise AppError(404, "Chat session not found")
        app_data = session.application_data or {}

        if session.status in ("active", "completed"):
            session.status = "switched_to_form"
            session.updated_at = datetime.now(timezone.utc)
            await trace_persistence(self.db, "chatbot_session_flush")

        return {
            "form_data": app_data,
            "session_id": str(session.id),
        }

    async def list_sessions(self, parent_id: UUID) -> list[dict]:
        return await trace_parent_chatbot_operation(
            "chatbot.sessions.list",
            lambda: self._list_sessions(parent_id),
        )

    async def _list_sessions(self, parent_id: UUID) -> list[dict]:
        from app.models.application import Application
        from app.models.application_school import ApplicationSchool

        sessions = (
            await self.db.scalars(
                select(ChatbotSession)
                .where(ChatbotSession.parent_id == parent_id)
                .order_by(ChatbotSession.updated_at.desc())
                .limit(10)
            )
        ).all()
        result = []
        for s in sessions:
            raw = s.application_data or {}
            fields = _app_fields(raw)
            student_name = fields.get("student_full_name", "")
            completeness = _compute_completeness(fields, s.current_topic, s.status, raw)
            if not student_name and completeness == 0:
                continue

            submitted_count = 0
            if s.status in ("submitted", "completed") and student_name:
                apps = (await self.db.scalars(
                    select(Application).where(
                        Application.parent_id == parent_id,
                        Application.method == "agentic",
                        Application.status == "submitted",
                    )
                )).all()
                for app in apps:
                    if (app.form_data or {}).get("student_full_name", "").strip().lower() == student_name.strip().lower():
                        count = await self.db.scalar(
                            select(func.count()).select_from(ApplicationSchool).where(
                                ApplicationSchool.application_id == app.id
                            )
                        )
                        submitted_count += count or 0

            result.append({
                "session_id": str(s.id),
                "status": s.status,
                "current_topic": s.current_topic,
                "student_name": student_name,
                "completeness": completeness,
                "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "submitted_school_count": submitted_count,
            })
        return result

    async def delete_sessions(self, session_ids: list[UUID], parent_id: UUID) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.sessions.delete",
            lambda: self._delete_sessions(session_ids, parent_id),
        )

    async def _delete_sessions(self, session_ids: list[UUID], parent_id: UUID) -> dict:
        from sqlalchemy import delete as sa_delete
        result = await self.db.execute(
            sa_delete(ChatbotSession).where(
                ChatbotSession.id.in_(session_ids),
                ChatbotSession.parent_id == parent_id,
            )
        )
        await trace_persistence(self.db, "chatbot_session_flush")
        return {"deleted": result.rowcount}

    async def resume_session(self, session_id: UUID, parent_id: UUID) -> dict:
        return await trace_parent_chatbot_operation(
            "chatbot.resume",
            lambda: self._resume_session(session_id, parent_id),
            session_id=session_id,
        )

    async def _resume_session(self, session_id: UUID, parent_id: UUID) -> dict:
        session = await self.db.scalar(
            select(ChatbotSession).where(
                ChatbotSession.id == session_id,
                ChatbotSession.parent_id == parent_id,
            )
        )
        if not session:
            raise AppError(404, "Chat session not found")
        if session.status not in ("active", "completed", "abandoned", "submitted", "switched_to_form"):
            raise AppError(400, "This chat session can no longer be resumed")
        if session.status == "abandoned":
            session.status = "active"
        app_data = dict(session.application_data or {})
        app_data_changed = False
        if "_children" not in app_data or "_parent_context" not in app_data:
            profile, children = await self._load_parent_context(parent_id)
            if profile and "_parent_context" not in app_data:
                app_data["_parent_context"] = {
                    "name": profile.full_name,
                    "phone": profile.phone,
                    "city": profile.city,
                    "state": profile.state,
                }
                app_data_changed = True
            if "_children" not in app_data:
                app_data["_children"] = [
                    {
                        "id": str(c.id), "name": c.full_name,
                        "dob": c.date_of_birth, "gender": c.gender,
                        "nationality": c.nationality,
                        "previous_school_name": c.previous_school_name,
                        "previous_board": c.previous_board,
                        "previous_grade": c.previous_grade,
                        "previous_marks": c.previous_marks,
                        "medical_conditions": c.medical_conditions,
                        "special_needs": c.special_needs,
                    }
                    for c in children
                ]
                app_data_changed = True
        if "_awaiting_field" not in app_data:
            target_topic = (
                "student_details"
                if session.current_topic == "welcome"
                else session.current_topic
            )
            derived = _next_missing_field_for_topic(target_topic, app_data)
            if derived is not None:
                _set_awaiting_field(app_data, derived)
                app_data_changed = True
            elif session.current_topic not in TOPIC_FIELDS and session.current_topic != "welcome":
                _set_awaiting_field(app_data, None)
                app_data_changed = True
        if app_data_changed:
            session.application_data = app_data
            await trace_persistence(self.db, "chatbot_session_flush")
        resp = self._session_to_response(session)
        if session.current_topic == "schools":
            applied_filters = _normalize_school_filters((session.application_data or {}).get("_school_filters"))
            resp["school_filters"] = dict(applied_filters)
            resp["schools"] = await self._query_active_schools(applied_filters)
        return resp

    async def _get_session(self, session_id: UUID, parent_id: UUID) -> ChatbotSession:
        session = await self.db.scalar(
            select(ChatbotSession).where(
                ChatbotSession.id == session_id,
                ChatbotSession.parent_id == parent_id,
            )
        )
        if not session:
            raise AppError(404, "Chat session not found")
        if session.status not in ("active", "completed", "abandoned", "submitted"):
            raise AppError(400, "This chat session is no longer active")
        return session

    def _session_to_response(self, session: ChatbotSession) -> dict:
        history = session.conversation_history or []
        last_message = history[-1]["content"] if history else ""
        raw_data = session.application_data or {}
        fields = _app_fields(raw_data)
        missing_m, missing_o = _get_missing_fields(fields)
        has_student_progress = any(
            fields.get(field)
            for field in ("student_full_name", "date_of_birth", "gender", "grade_applying_for")
        )
        skip_child_match = bool(raw_data.get("_skip_child_match"))
        raw_children = raw_data.get("_children") or []
        saved_children_count = sum(
            1 for c in raw_children
            if isinstance(c, dict) and str(c.get("name") or "").strip()
        )
        awaiting_child_selection = _is_awaiting_child_selection(
            session.current_topic, raw_data
        )
        no_saved_children = _has_no_saved_children(
            session.current_topic, raw_data, status=session.status
        )
        children = (
            []
            if skip_child_match or has_student_progress
            else raw_children
        )
        selected_school_ids = raw_data.get("_selected_school_ids") or []
        already_submitted_school_ids = raw_data.get("_already_submitted_school_ids") or []
        response = {
            "session_id": str(session.id),
            "message": last_message,
            "current_topic": session.current_topic,
            "conversation_history": history,
            "application_data": fields,
            "completeness": _compute_completeness(fields, session.current_topic, session.status, raw_data),
            "status": session.status,
            "missing_mandatory": missing_m,
            "missing_optional": missing_o,
            "awaiting_field": (
                None
                if session.status == "submitted" or awaiting_child_selection
                else _resolve_awaiting_field(session.current_topic, raw_data)
            ),
            "awaiting_child_selection": awaiting_child_selection,
            "no_saved_children": no_saved_children,
            "saved_children_count": saved_children_count,
            "skip_child_match": skip_child_match,
            "children": children,
            "selected_school_ids": selected_school_ids,
            "already_submitted_school_ids": already_submitted_school_ids,
        }
        if (
            session.status != "submitted"
            and not awaiting_child_selection
            and raw_data.get("_edit_field") in ALL_FIELDS
        ):
            response["edit_field"] = raw_data["_edit_field"]
        if session.current_topic == "schools" or "_school_filters" in raw_data:
            response["school_filters"] = _normalize_school_filters(raw_data.get("_school_filters"))
        if session.status != "submitted" and isinstance(raw_data.get("_age_grade_warning"), dict):
            warn = dict(raw_data["_age_grade_warning"])
            if "min_age" not in warn and warn.get("min_age_years") is not None:
                warn["min_age"] = warn["min_age_years"]
            if (
                "age_label" not in warn
                and isinstance(warn.get("age_years"), int)
                and isinstance(warn.get("age_months"), int)
            ):
                warn["age_label"] = _format_age_years_months(
                    warn["age_years"], warn["age_months"]
                )
            response["age_grade_warning"] = warn
        if isinstance(raw_data.get("_pending_confirmation"), dict):
            response["pending_confirmation"] = {
                k: v
                for k, v in raw_data["_pending_confirmation"].items()
                if not str(k).startswith("_")
                and k not in {"child_index", "id", "child_id", "parent_id", "session_id"}
            }
        if raw_data.get("_rejected_corrections"):
            response["rejected_corrections"] = {
                k: dict(v) for k, v in raw_data["_rejected_corrections"].items()
                if isinstance(v, dict)
            }
        return response

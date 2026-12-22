"""Agent tools: thin ``@tool`` wrappers over existing validation/persistence.

All tools return a JSON-serialisable dict and never raise. Session state is
supplied through ``AgentContext`` (closure), never through model arguments, so
the model cannot forge IDs, confirmation, or persistence targets.
"""
from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Literal
from uuid import UUID

from langchain_core.tools import BaseTool, StructuredTool, tool
from pydantic import BaseModel, Field

from app.agent.retriever import PolicyRetriever
from app.config import get_settings
from app.services.chatbot_validation import (
    APPLICATION_REQUIRED_FIELDS,
    BOARD_ALIASES,
    CHATBOT_FIELDS,
    _extract_date_candidate_from_message,
    _fuzzy_nationality_candidates,
    _message_targets_field,
    _name_key,
    _raw_input_mentions_country,
    _validate_strict_marks,
    check_grade_age_fit,
    check_phone_nationality_country_mismatch,
    check_phone_region_mismatch,
    classify_single_word_name_reply,
    extract_and_validate_intl_phone,
    extract_grade_mentions,
    format_spelled_date,
    has_ambiguous_numeric_date,
    has_decline_intent,
    is_decline_marker,
    is_decline_relevant_to_field,
    is_explicit_confirmation_cancel,
    is_greeting_or_chitchat_only,
    is_pending_confirmation_declined,
    is_phone_country_confirmation,
    is_phone_region_confirmation,
    is_single_word_name,
    is_single_word_name_confirmation,
    merge_validated_fields,
    normalize_grade_value,
    resolve_typo_confirmation,
    validate_field,
)
from app.services.chatbot_validation import grade_input_issue_from_message

logger = logging.getLogger(__name__)

FieldName = Literal[
    "student_full_name", "date_of_birth", "gender", "nationality",
    "grade_applying_for", "previous_school_name", "previous_board",
    "previous_marks", "emergency_contact_name", "emergency_contact_phone",
    "medical_conditions", "special_needs",
]


@dataclass
class AgentContext:
    """Per-turn state injected by code. Not visible to the model."""

    fields: dict[str, Any] = field(default_factory=dict)  # staged, validated values
    user_message: str = ""  # current parent turn, used as raw_input for validation
    parent_confirmed: bool = False  # set by code only, after explicit parent confirmation
    persist: Callable[[dict[str, Any]], Any] | None = None  # wraps existing persistence
    topic: str = "student_details"  # staged topic (committed by the service gate)
    rejections: dict[str, str] = field(default_factory=dict)  # this turn: field -> reason
    rejected_attempts: dict[str, str] = field(default_factory=dict)  # this turn: field -> raw value
    pending_rejections: dict[str, dict[str, str]] = field(default_factory=dict)  # prior unresolved
    allow_bare_name: bool = True
    awaiting_field: str | None = None
    edit_field: str | None = None
    prior_edit_field: str | None = None
    selected_school_ids: list[str] = field(default_factory=list)  # staged school IDs
    searched_school_ids: set[str] = field(default_factory=set)  # IDs returned by search_schools
    already_submitted_school_ids: set[str] = field(default_factory=set)
    verified_declined_optionals: set[str] = field(default_factory=set)
    query_schools: Callable[[dict[str, str]], Any] | None = None
    get_submitted_school_ids: Callable[[], Any] | None = None
    commit_gate: Callable[[str], Any] | None = None  # invoked once by after_agent middleware
    failed_providers: dict[str, str] = field(default_factory=dict)  # this turn: provider -> failure_category
    confirm_single_word_name: bool = False
    strict_field_validation: bool = False
    intl_phone_validation: bool = False
    pending_confirmation: dict[str, Any] | None = None
    needs_confirmation: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_assistant_message: str = ""
    turn_signal: str | None = None
    fields_updated_this_turn: bool = False
    propose_fields_called: bool = False
    safety_net_candidates: dict[str, str] = field(default_factory=dict)
    pre_model_finding: dict[str, Any] | None = None
    single_word_name_candidate: dict[str, Any] | None = None
    possible_existing_child: dict[str, Any] | None = None
    turn_signal_subject: str = ""
    skip_child_match: bool = False
    saved_children: list[str] = field(default_factory=list)
    saved_children_checked: bool = False
    age_grade_acknowledged: bool = False

    def __post_init__(self) -> None:
        opt_fields = {
            "nationality", "previous_school_name", "previous_board",
            "previous_marks", "medical_conditions", "special_needs",
        }
        self.verified_declined_optionals.update(
            k for k, v in self.fields.items()
            if k in opt_fields and is_decline_marker(v)
        )


def _enrich_typo_candidates(field_name: str, cands: list[str]) -> list[str]:
    """Return spelled display forms for date_of_birth ISO typo candidates."""
    if field_name != "date_of_birth":
        return []
    out: list[str] = []
    for c in cands:
        try:
            out.append(format_spelled_date(str(c)))
        except ValueError:
            continue
    return out


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message, **extra}}


class SavePolicyArgs(BaseModel):
    query: str = Field(min_length=2, description="Parent's policy/FAQ question in plain words.")


def _build_search_policy_tool(retr: PolicyRetriever) -> BaseTool:
    @tool("search_policy", args_schema=SavePolicyArgs)
    def search_policy(query: str) -> dict:
        """Search the school policy / FAQ documents and return up to 3 snippets.

        Use for factual questions (fees, admission rules, documents, dates).
        Answer ONLY from the returned snippets and cite `source`. If
        `snippets` is empty, say you don't have that information; never guess.
        """
        try:
            if retr.is_empty:
                return {"ok": True, "snippets": [], "note": "No policy documents are available."}
            return {"ok": True, "snippets": [s.as_dict() for s in retr.search(query, k=3)]}
        except Exception:  # noqa: BLE001
            logger.exception("search_policy failed")
            return _err("internal_error", "Policy search failed.")

    return search_policy


# ---------------------------------------------------------------------------
# Agent-mode tools (docs/AGENT_DESIGN.md section 2). All writes are STAGED on
# ``ctx``; the service gate re-validates and commits once per turn.
# ---------------------------------------------------------------------------
OptionalFieldName = Literal[
    "nationality", "previous_school_name", "previous_board",
    "previous_marks", "medical_conditions", "special_needs",
]
AGENT_TOPIC_ORDER = ["welcome", "student_details", "academic_history", "additional_info", "review"]
_GROUNDED_TEXT_FIELDS = {"student_full_name", "emergency_contact_name", "previous_school_name"}
_DECLINED = "None"  # legacy marker for a declined optional field
_TYPO_OR_PHONE_CONFIRM_REASONS = frozenset({
    "possible_typo",
    "phone_country_differs_from_nationality",
    "phone_region_mismatch",
})
_DECLINE_OR_NEGATIVE_TOKENS = frozenset({"no", "none", "skip", "nope", "nah"})


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().casefold()


def _confirming_pending_value(
    ctx: AgentContext, field_name: str, proposed_value: str
) -> str | None:
    """Return the confirmed value if ``proposed_value`` confirms ``ctx.pending_confirmation``."""
    if field_name in ctx.needs_confirmation:
        return None
    pending = ctx.pending_confirmation
    if (
        ctx.strict_field_validation
        and (ctx.confirm_single_word_name or ctx.strict_field_validation)
        and ctx.topic in {"welcome", "student_details"}
        and field_name == "student_full_name"
    ):
        if (
            isinstance(pending, dict)
            and pending.get("field") == field_name
            and pending.get("reason") == "single_word_name"
            and _name_key(proposed_value) == _name_key(pending.get("value"))
            and classify_single_word_name_reply(ctx.user_message, str(pending.get("value", ""))) == "affirmative"
        ):
            return str(pending.get("value", ""))
        cand = ctx.single_word_name_candidate
        if (
            pending is None
            and isinstance(cand, dict)
            and _name_key(proposed_value) == _name_key(cand.get("value"))
            and classify_single_word_name_reply(ctx.user_message, str(cand.get("value", ""))) == "affirmative"
        ):
            return str(cand.get("value", ""))
    if not isinstance(pending, dict) or pending.get("field") != field_name:
        return None
    reason = pending.get("reason")
    if (
        reason == "single_word_name"
        and (ctx.confirm_single_word_name or ctx.strict_field_validation)
        and ctx.topic in {"welcome", "student_details"}
        and field_name == "student_full_name"
        and _name_key(proposed_value) == _name_key(pending.get("value"))
        and is_single_word_name_confirmation(ctx.user_message, str(pending.get("value", "")))
    ):
        return str(pending.get("value", ""))
    if (
        reason == "possible_typo"
        and ctx.strict_field_validation
        and field_name in {"nationality", "date_of_birth"}
    ):
        confirmed = resolve_typo_confirmation(ctx.user_message, pending)
        if confirmed and validate_field(field_name, proposed_value).value == confirmed:
            return confirmed
    if (
        reason == "phone_country_differs_from_nationality"
        and ctx.strict_field_validation
        and field_name == "emergency_contact_phone"
        and is_phone_country_confirmation(ctx.user_message, pending)
    ):
        pending_digits = re.sub(r"\D", "", str(pending.get("value", "")))
        proposed_digits = re.sub(r"\D", "", proposed_value)
        if pending_digits and proposed_digits == pending_digits:
            return str(pending.get("value", ""))
    if (
        reason == "phone_region_mismatch"
        and ctx.intl_phone_validation
        and field_name == "emergency_contact_phone"
        and is_phone_region_confirmation(ctx.user_message, pending)
    ):
        pending_e164 = str(pending.get("value", "")).strip()
        pending_digits = re.sub(r"\D", "", pending_e164)
        proposed_digits = re.sub(r"\D", "", proposed_value)
        proposed_ext = extract_and_validate_intl_phone(
            proposed_value, nationality=ctx.fields.get("nationality")
        )
        if (
            (proposed_ext.e164 and proposed_ext.e164 == pending_e164)
            or (pending_digits and proposed_digits == pending_digits)
            or not proposed_digits
            or (len(proposed_digits) < 7 and pending_digits.endswith(proposed_digits))
        ):
            return pending_e164
    return None


def _grounded(
    field_name: str,
    value: str,
    message: str,
    *,
    intl_phone: bool = False,
    nationality: str | None = None,
) -> bool:
    """Parent-supplied names/phones/grades must literally match what the parent stated."""
    if field_name in _GROUNDED_TEXT_FIELDS:
        msg = _norm(message)
        return all(tok in msg for tok in _norm(value).split())
    if field_name == "emergency_contact_phone":
        if intl_phone:
            msg_ext = extract_and_validate_intl_phone(message, nationality=nationality)
            val_ext = extract_and_validate_intl_phone(value, nationality=nationality)
            if msg_ext.e164:
                if val_ext.e164:
                    return val_ext.e164 == msg_ext.e164
                val_digits = re.sub(r"\D", "", value)
                return (
                    len(val_digits) >= 4
                    and val_digits[-7:] in re.sub(r"\D", "", message)
                )
            msg_digits = re.sub(r"\D", "", message)
            val_digits = re.sub(r"\D", "", value)
            if val_digits and not msg_digits:
                return False
            if val_digits and msg_digits:
                return val_digits in msg_digits or msg_digits in val_digits
            return _norm(value) in _norm(message)
        return re.sub(r"\D", "", value)[-10:] in re.sub(r"\D", "", message)
    if field_name == "grade_applying_for":
        if grade_input_issue_from_message(message):
            return True
        canonical = normalize_grade_value(value)
        if canonical is None:
            return True
        return canonical in extract_grade_mentions(message)
    if field_name == "date_of_birth":
        return _message_targets_field("date_of_birth", value, message)
    if field_name == "nationality":
        if (is_decline_marker(value) or _norm(value) == "no") and has_decline_intent(message, message):
            return True
        if _raw_input_mentions_country(message, value):
            return True
        msg_n = _norm(message)
        val_tokens = _norm(value).split()
        if val_tokens and all(tok in msg_n for tok in val_tokens):
            return True
        words = [w for w in re.findall(r"[a-zA-Z'\-]+", msg_n) if len(w) >= 3]
        probes = [" ".join(words[i:i + 2]) for i in range(max(0, len(words) - 1))] + words
        return any(bool(_fuzzy_nationality_candidates(p, limit=1)) for p in probes)
    if field_name == "previous_board":
        if (is_decline_marker(value) or _norm(value) == "no") and has_decline_intent(message, message):
            return True
        msg_n = _norm(message)
        val_n = _norm(value)
        if val_n and val_n in msg_n:
            return True
        canonical_board = BOARD_ALIASES.get(val_n.removesuffix(" board").strip(), value)
        for alias, target in BOARD_ALIASES.items():
            if target.casefold() == canonical_board.casefold():
                if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", msg_n):
                    return True
        return False
    if field_name == "previous_marks":
        if (is_decline_marker(value) or _norm(value) == "no") and has_decline_intent(message, message):
            return True
        msg_n = _norm(message)
        val_n = _norm(value)
        if val_n and val_n in msg_n:
            return True
        val_nums = re.findall(r"\d+(?:\.\d+)?", value)
        if val_nums:
            return all(re.search(rf"(?<!\d){re.escape(n)}(?!\d)", message) for n in val_nums)
        return False
    if field_name in {"medical_conditions", "special_needs"}:
        if (is_decline_marker(value) or _norm(value) == "no") and has_decline_intent(message, message):
            return True
        msg_n = _norm(message)
        val_tokens = [tok for tok in _norm(value).split() if len(tok) >= 2]
        return bool(val_tokens) and all(tok in msg_n for tok in val_tokens)
    return True


def _svc():
    from app.services import chatbot_service as svc  # lazy: avoids an import cycle

    return svc


def _state_snapshot(ctx: AgentContext) -> dict[str, Any]:
    svc = _svc()
    filled = {k: v for k, v in ctx.fields.items() if v and k in CHATBOT_FIELDS}
    missing_required = [f for f in sorted(svc.REQUIRED_FIELDS) if not filled.get(f)]
    missing_optional = [f for f in sorted(svc.OPTIONAL_FIELDS) if not filled.get(f)]
    topic_fields = svc.TOPIC_FIELDS.get(ctx.topic, [])
    missing_in_topic = [f for f in topic_fields if not filled.get(f)]
    topic_next_field = missing_in_topic[0] if missing_in_topic else None
    if (
        topic_next_field is None
        and ctx.topic == "welcome"
        and ctx.awaiting_field
        and not filled.get(ctx.awaiting_field)
    ):
        topic_next_field = ctx.awaiting_field
    active_edit_field = (
        None
        if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("value")
        else (ctx.edit_field or ctx.prior_edit_field)
    )
    if active_edit_field not in CHATBOT_FIELDS:
        active_edit_field = None
    effective_next_field = active_edit_field or topic_next_field
    snap: dict[str, Any] = {
        "topic": ctx.topic,
        "fields": filled,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
        "missing_in_topic": missing_in_topic,
        "topic_complete": ctx.topic in svc.TOPIC_FIELDS and not missing_in_topic,
        "next_field": effective_next_field,
        "rejected_this_turn": dict(ctx.rejections),
        "pending_rejections": {
            k: dict(v)
            for k, v in ctx.pending_rejections.items()
            if isinstance(v, dict)
            and (not ctx.strict_field_validation or k not in ctx.rejections)
        },
    }
    dob, grade = filled.get("date_of_birth"), filled.get("grade_applying_for")
    has_unacknowledged_age_mismatch = False
    if dob and grade:
        try:
            check = check_grade_age_fit(dob, grade)
        except ValueError:
            check = None
        if check is not None and not check.fits:
            age_label = svc._format_age_years_months(check.age_years, check.age_months)
            snap["age_grade_warning"] = {
                "dob": check.dob,
                "grade": check.grade,
                "cutoff_date": check.cutoff_date,
                "age_years": check.age_years,
                "age_months": check.age_months,
                "min_age_years": check.min_age_years,
                "min_age": check.min_age_years,
                "age_label": age_label,
            }
            has_unacknowledged_age_mismatch = not ctx.age_grade_acknowledged
    if ctx.pending_confirmation:
        snap["pending_confirmation"] = {
            k: v
            for k, v in ctx.pending_confirmation.items()
            if not str(k).startswith("_")
            and k not in {"child_index", "id", "child_id", "parent_id", "session_id"}
        }
    if ctx.needs_confirmation:
        snap["needs_confirmation"] = {
            k: dict(v) for k, v in ctx.needs_confirmation.items() if isinstance(v, dict)
        }
    if ctx.turn_signal:
        snap["turn_signal"] = ctx.turn_signal
    if isinstance(ctx.possible_existing_child, dict):
        snap["possible_existing_child"] = {
            "index": ctx.possible_existing_child.get("index"),
            "display_name": ctx.possible_existing_child.get("display_name"),
        }
    if ctx.edit_field:
        snap["edit_field"] = ctx.edit_field
    has_student_progress = any(
        filled.get(f)
        for f in ("student_full_name", "date_of_birth", "gender", "grade_applying_for")
    )
    saved_names = [str(n).strip() for n in (ctx.saved_children or []) if str(n).strip()]
    has_pending_single_word_name = (
        isinstance(ctx.pending_confirmation, dict)
        and ctx.pending_confirmation.get("field") == "student_full_name"
        and ctx.pending_confirmation.get("reason") == "single_word_name"
        and bool(ctx.pending_confirmation.get("value"))
    )
    awaiting_child_selection = (
        ctx.topic in {"welcome", "student_details"}
        and bool(saved_names)
        and not ctx.skip_child_match
        and not has_student_progress
        and not has_pending_single_word_name
    )
    no_saved_children = (
        ctx.topic in {"welcome", "student_details"}
        and ctx.saved_children_checked
        and not saved_names
        and not ctx.skip_child_match
        and not has_student_progress
        and not has_pending_single_word_name
    )
    if awaiting_child_selection:
        snap["awaiting_child_selection"] = True
        snap["saved_children_count"] = len(saved_names)
        snap["saved_children"] = saved_names
    elif no_saved_children:
        snap["no_saved_children"] = True
        snap["saved_children_count"] = 0
    if ctx.strict_field_validation:
        future_topic_missing_required = [
            f
            for f in svc._ORDERED_ALL_FIELDS
            if f in svc.REQUIRED_FIELDS and f not in topic_fields and not filled.get(f)
        ]
        snap["current_topic"] = ctx.topic
        if (has_unacknowledged_age_mismatch and not active_edit_field) or awaiting_child_selection:
            snap["awaiting_field"] = None
        else:
            snap["awaiting_field"] = active_edit_field or ctx.awaiting_field or topic_next_field
        snap["filled_in_topic"] = {f: filled[f] for f in topic_fields if f in filled}
        snap["current_topic_remaining"] = list(missing_in_topic)
        snap["future_topic_missing_required"] = future_topic_missing_required
        if active_edit_field is not None:
            rej_reason = ctx.rejections.get(active_edit_field)
            if rej_reason:
                snap["ask_next_instruction"] = (
                    f"Resolve '{active_edit_field}' first (rejected: {rej_reason}; "
                    f"current saved value: {filled.get(active_edit_field)!r}): explain why "
                    f"it was not accepted and ask for a valid value for '{active_edit_field}' "
                    f"before asking for any other field."
                )
            else:
                snap["ask_next_instruction"] = (
                    f"Resolve the requested edit for '{active_edit_field}' first "
                    f"(current saved value: {filled.get(active_edit_field)!r}): ask for "
                    f"the updated '{active_edit_field}' value before asking for any other field."
                )
        elif has_unacknowledged_age_mismatch:
            snap["ask_next_instruction"] = (
                "Resolve the age_grade_warning first: ask the parent whether to update "
                "'date_of_birth' or 'grade_applying_for' before asking for any other field."
            )
        elif awaiting_child_selection:
            snap["ask_next_instruction"] = (
                "Resolve child selection first: if the parent named a new child not in "
                f"saved_children ({', '.join(saved_names)}), call propose_fields with "
                "student_full_name and new_child=true; otherwise ask them to pick a saved "
                "child or add a new child before asking for other fields."
            )
        elif topic_next_field is not None:
            snap["next_field_required_before_advancing"] = topic_next_field
            snap["ask_next_instruction"] = (
                f"Ask for '{topic_next_field}' next (remaining in current topic '{ctx.topic}': {missing_in_topic}); "
                f"do not jump to future-topic fields until every field in '{ctx.topic}' (including optionals) is answered or declined."
            )
    return snap


MAX_SCHOOL_RESULTS = 10


class ProposeFieldsArgs(BaseModel):
    fields: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Field -> value stated by the parent. Use canonical format for grade_applying_for: "
            "Nursery, LKG, UKG, or 'Grade 1' to 'Grade 12'. "
            "Map class/std/grade/pre-primary phrasings to canonical grade_applying_for immediately, even during another topic. "
            "Pass out-of-range grades verbatim; never substitute. "
            "Pass date_of_birth exactly as the parent wrote it (code parses the date; do not convert or reformat it). "
            "Pass gender and other fields as the parent said them — including 'Prefer not to say', "
            "presets (e.g. 'Non-binary', 'Transgender', 'Third gender'), and custom 'Other: <label>' values; "
            "never map them to skip/None. "
            "When confirming a pending single-word student_full_name, pass that pending name and the parent's confirmation words as evidence."
        ),
    )
    evidence: str = Field(
        min_length=1,
        description=(
            "Exact quote from the parent's CURRENT message supporting the values "
            "(keep the parent's exact words, for example '6th' or '6', while fields uses the canonical form)."
        ),
    )
    edit_field: FieldName | None = Field(
        default=None,
        description=(
            "Optional field name the parent asked to change or re-enter without giving the new value yet "
            "(e.g. date_of_birth, gender, emergency_contact_phone). Pass fields={} with their request "
            "quote as evidence so the UI re-opens that field's picker."
        ),
    )
    new_child: bool = Field(
        default=False,
        description=(
            "Set true when the parent chooses to add/enroll a new child instead of selecting a saved child "
            "(pass fields={'student_full_name': '<name>'} when they stated an unmatched child name, or "
            "fields={} when no name is given yet, with their quote as evidence so the saved-child selector is dismissed)."
        ),
    )


class DeclineOptionalArgs(BaseModel):
    field: OptionalFieldName = Field(description="The ONE optional field the parent declined.")
    evidence: str = Field(
        description=(
            "Exact verbatim quote from the parent's CURRENT message expressing "
            "that they want to skip or decline this optional field (e.g. 'skip', 'none', 'no')."
        ),
    )


class SearchSchoolsArgs(BaseModel):
    board: str | None = Field(default=None, description="Optional board filter (e.g. CBSE, ICSE).")
    city: str | None = Field(default=None, description="Optional city filter.")
    name: str | None = Field(default=None, description="Optional school name filter.")


class SelectSchoolsArgs(BaseModel):
    school_ids: list[UUID] = Field(
        min_length=1, description="Active, not-yet-submitted school UUIDs selected by the parent."
    )


class NoArgs(BaseModel):
    pass


def _format_school_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active = [s for s in rows if s.get("status", "active") == "active"]
    return [
        {"id": str(s["id"]), "name": s["name"], "board": s.get("board"), "city": s.get("city")}
        for s in active[:MAX_SCHOOL_RESULTS]
    ]


def _check_select_schools_ready(ctx: AgentContext, school_ids: list[UUID]) -> tuple[list[str], dict[str, Any] | None]:
    svc = _svc()
    missing_req = [f for f in sorted(svc.REQUIRED_FIELDS) if not ctx.fields.get(f)]
    if missing_req:
        return [], _err(
            "missing_required_fields",
            "Complete all required fields before selecting schools.",
            missing=missing_req,
        )
    ordered = list(dict.fromkeys(str(uid) for uid in school_ids))
    if not ordered:
        return [], _err("empty_selection", "Select at least one school.")
    return ordered, None


def _apply_school_selection(
    ctx: AgentContext, ordered: list[str], rows: list[dict[str, Any]], submitted: set[str]
) -> dict[str, Any]:
    if not ctx.searched_school_ids:
        return {
            "ok": False,
            "accepted": [],
            "rejected": {sid: "not_in_search_results" for sid in ordered},
            "error": {
                "code": "no_prior_school_search",
                "message": "Search for schools with search_schools before selecting.",
            },
        }
    active_ids = {str(s["id"]) for s in rows if s.get("status", "active") == "active"}
    accepted: list[str] = []
    rejected: dict[str, str] = {}
    for sid in ordered:
        if sid in submitted:
            rejected[sid] = "already_submitted"
        elif sid not in active_ids:
            rejected[sid] = "inactive_or_unknown"
        elif sid not in ctx.searched_school_ids:
            rejected[sid] = "not_in_search_results"
        else:
            accepted.append(sid)
    ok = bool(accepted) and not rejected
    if ok:
        ctx.selected_school_ids = list(accepted)
    return {"ok": ok, "accepted": accepted, "rejected": rejected}


def build_agent_tools(ctx: AgentContext, retriever: PolicyRetriever | None = None) -> list[BaseTool]:
    """Tool set exposed to the agent. ``record_field`` and ``save_application`` are excluded."""
    retr = retriever if retriever is not None else PolicyRetriever()

    @tool("get_application_state", args_schema=NoArgs)
    def get_application_state() -> dict:
        """Return the current topic, collected fields, missing required/optional
        fields, fields missing in this topic, pending/current rejections and any
        age-grade warning. Use if you need to inspect the full current application state."""
        try:
            return {"ok": True, **_state_snapshot(ctx)}
        except Exception:  # noqa: BLE001
            logger.exception("get_application_state failed")
            return _err("internal_error", "Could not read the application state.")

    @tool("propose_fields", args_schema=ProposeFieldsArgs)
    def propose_fields(
        fields: dict | None = None,
        evidence: str = "",
        edit_field: str | None = None,
        new_child: bool = False,
    ) -> dict:
        """Record student field values the parent just stated. Use canonical format for
        grade_applying_for: Nursery, LKG, UKG, or "Grade 1" to "Grade 12".
        Pass date_of_birth exactly as the parent wrote it (code parses the date; do not
        convert or reformat it), and pass gender and other fields as the parent said them —
        "Prefer not to say", presets (e.g. "Non-binary", "Transgender", "Third gender"), and
        custom "Other: <label>" are valid gender values and must never be mapped to skip/None.
        `evidence` stays the parent's exact words from their current message
        (for example "6th" or "6") while grade_applying_for in `fields` uses the canonical form.
        Code validates every value; rejected values are never stored and keep the
        previous valid value. Returns accepted, rejected{field: reason}, optional
        needs_confirmation{field: {field, value, reason}}, and the updated application
        state snapshot.
        Always call this when the parent states a concrete value or correction for any
        field (even outside the current topic or if it looks invalid), with an exact
        quote in evidence; map class/std/grade/pre-primary phrasings to grade_applying_for
        immediately, even in another topic. Pass out-of-range grades verbatim for rejection.
        never infer or complete vague phrases like an approximate age or relative class.
        If needs_confirmation has single_word_name, do not reject it—ask kindly whether it
        is the full name or has a surname/middle name; when confirmed, call propose_fields
        with that name and their confirmation words as evidence. For date rejections
        (incomplete_year, not_a_date, relative_date, ambiguous_day_month_order), give a
        warm explanation with a short example (e.g. 5 April 2015).
        Never extract fields from greeting_only turns. Call propose_fields even for a single-word child name.
        When the parent asks to change/re-enter a saved field without supplying the new value yet, call propose_fields(fields={}, edit_field="<field_name>", evidence="<quote>") so the UI re-opens its picker.
        When the parent chooses to add a new child instead of selecting a saved child, call propose_fields(fields={}, new_child=True, evidence="<quote>").
        Never substitute nearby countries; handle possible_typo and phone_country_differs_from_nationality via needs_confirmation."""
        try:
            proposed_fields = dict(fields or {})
            if is_greeting_or_chitchat_only(ctx.user_message):
                ctx.propose_fields_called = True
                for name, val in proposed_fields.items():
                    ctx.rejections[name] = "greeting_only"
                    ctx.rejected_attempts[name] = str(val)
                return {
                    "ok": False,
                    "accepted": {},
                    "rejected": dict(ctx.rejections),
                    "error": {
                        "code": "greeting_only",
                        "message": "Message is only a greeting or chit-chat; acknowledge warmly and re-ask.",
                    },
                }
            pending_conf_only = False
            if len(proposed_fields) == 1:
                only_name, only_val = next(iter(proposed_fields.items()))
                pending_conf_only = (
                    _confirming_pending_value(ctx, str(only_name), str(only_val)) is not None
                )
            elif (
                not proposed_fields
                and edit_field is None
                and new_child
                and isinstance(ctx.pending_confirmation, dict)
                and ctx.pending_confirmation.get("field") == "student_full_name"
                and ctx.pending_confirmation.get("reason") == "single_word_name"
                and ctx.pending_confirmation.get("value")
            ):
                confirmed_pending_name = _confirming_pending_value(
                    ctx, "student_full_name", str(ctx.pending_confirmation["value"])
                )
                if confirmed_pending_name is not None:
                    proposed_fields = {"student_full_name": confirmed_pending_name}
                    pending_conf_only = True
            ev_norm = _norm(evidence)
            msg_norm = _norm(ctx.user_message)
            evidence_ok = bool(ev_norm) and (
                ev_norm == msg_norm if len(ev_norm) < 2 else ev_norm in msg_norm
            )
            if not pending_conf_only and not evidence_ok:
                for name, val in proposed_fields.items():
                    ctx.rejections[name] = "evidence_not_in_message"
                    ctx.rejected_attempts[name] = str(val)
                return {"ok": False, "accepted": {}, "rejected": dict(ctx.rejections),
                        "error": {"code": "evidence_not_in_message",
                                  "message": "Evidence must be an exact quote from the parent's message."}}
            active_strict_pending = (
                ctx.pending_confirmation
                if isinstance(ctx.pending_confirmation, dict)
                and ctx.pending_confirmation.get("reason") in _TYPO_OR_PHONE_CONFIRM_REASONS
                else None
            )
            strict_pending_field = (
                str(active_strict_pending.get("field") or "")
                if active_strict_pending is not None
                else ""
            )
            saved_names_before = [str(n).strip() for n in (ctx.saved_children or []) if str(n).strip()]
            has_student_progress_before = any(
                ctx.fields.get(f)
                for f in ("student_full_name", "date_of_birth", "gender", "grade_applying_for")
            )
            started_awaiting_child_selection = (
                ctx.topic in {"welcome", "student_details"}
                and bool(saved_names_before)
                and not ctx.skip_child_match
                and not has_student_progress_before
            )
            if new_child:
                msg_cleaned_new = ctx.user_message.strip().rstrip(".!?").strip()
                if (
                    not pending_conf_only
                    and (
                        msg_cleaned_new.casefold() in _svc()._NON_NAME_SINGLE_WORDS
                        or _svc()._is_skip_or_ack_phrase(msg_cleaned_new)
                        or is_explicit_confirmation_cancel(ctx.user_message)
                    )
                ):
                    return {
                        "ok": False,
                        "accepted": {},
                        "rejected": {"student_full_name": "ambiguous_child_selection"},
                        "error": {
                            "code": "ambiguous_child_selection",
                            "message": "Clarify whether to select a saved child or add a new child before continuing.",
                        },
                        **_state_snapshot(ctx),
                    }
                single_word_new_child_unconfirmed = (
                    started_awaiting_child_selection
                    and bool(proposed_fields)
                    and set(proposed_fields.keys()) == {"student_full_name"}
                    and is_single_word_name(proposed_fields.get("student_full_name"))
                    and _confirming_pending_value(
                        ctx,
                        "student_full_name",
                        str(proposed_fields.get("student_full_name") or ""),
                    ) is None
                    and not _svc()._is_explicit_new_child_choice(ctx.user_message)
                )
                if not single_word_new_child_unconfirmed:
                    ctx.skip_child_match = True
                    if ctx.topic == "welcome":
                        ctx.topic = "student_details"
                if (
                    isinstance(ctx.pending_confirmation, dict)
                    and ctx.pending_confirmation.get("reason") == "possible_existing_child"
                ):
                    ctx.pending_confirmation = None
                    ctx.needs_confirmation.pop("student_full_name", None)
                if not proposed_fields and edit_field is None:
                    ctx.propose_fields_called = True
                    return {
                        "ok": True,
                        "new_child": True,
                        "skip_child_match": True,
                        "accepted": {},
                        "rejected": {},
                        **_state_snapshot(ctx),
                    }
            saved_names = [str(n).strip() for n in (ctx.saved_children or []) if str(n).strip()]
            has_student_progress = any(
                ctx.fields.get(f)
                for f in ("student_full_name", "date_of_birth", "gender", "grade_applying_for")
            )
            has_pending_single_word_name = (
                isinstance(ctx.pending_confirmation, dict)
                and ctx.pending_confirmation.get("field") == "student_full_name"
                and ctx.pending_confirmation.get("reason") == "single_word_name"
                and bool(ctx.pending_confirmation.get("value"))
            )
            awaiting_child_selection = (
                ctx.topic in {"welcome", "student_details"}
                and bool(saved_names)
                and not ctx.skip_child_match
                and not has_student_progress
                and not has_pending_single_word_name
            )
            if not proposed_fields and edit_field is not None:
                if awaiting_child_selection:
                    return {
                        "ok": False,
                        "accepted": {},
                        "rejected": {edit_field: "ambiguous_child_selection"},
                        "error": {
                            "code": "ambiguous_child_selection",
                            "message": "Select a saved child or confirm adding a new child first.",
                        },
                        **_state_snapshot(ctx),
                    }
                if edit_field not in CHATBOT_FIELDS:
                    return _err("unknown_field", f"'{edit_field}' is not a valid application field.")
                if active_strict_pending is not None and edit_field != strict_pending_field:
                    return {
                        "ok": False,
                        "accepted": {},
                        "rejected": {edit_field: "pending_confirmation_active"},
                        "error": {
                            "code": "pending_confirmation_active",
                            "message": f"Resolve pending confirmation for '{strict_pending_field}' first.",
                        },
                        **_state_snapshot(ctx),
                    }
                if edit_field == "emergency_contact_phone":
                    if active_strict_pending is not None and strict_pending_field == "emergency_contact_phone":
                        if (
                            (
                                ctx.intl_phone_validation
                                and is_phone_region_confirmation(ctx.user_message, active_strict_pending)
                            )
                            or (
                                ctx.strict_field_validation
                                and is_phone_country_confirmation(ctx.user_message, active_strict_pending)
                            )
                        ):
                            pending_val = str(active_strict_pending.get("value") or "")
                            if pending_val:
                                proposed_fields = {"emergency_contact_phone": pending_val}
                    if not proposed_fields:
                        if ctx.intl_phone_validation:
                            ext = extract_and_validate_intl_phone(
                                ctx.user_message, nationality=ctx.fields.get("nationality")
                            )
                            if ext.raw_match:
                                proposed_fields = {"emergency_contact_phone": ext.e164 or ext.raw_match}
                        else:
                            detected = _svc()._detect_awaiting_field_candidate(
                                ctx.user_message,
                                awaiting_field="emergency_contact_phone",
                                strict_validation=ctx.strict_field_validation,
                                intl_phone_validation=False,
                                nationality=ctx.fields.get("nationality"),
                            )
                            if detected is not None and detected[0] == "emergency_contact_phone":
                                proposed_fields = {"emergency_contact_phone": detected[1]}
                if not proposed_fields and edit_field == "previous_marks":
                    ctx.edit_field = "previous_marks"
                    vr_marks = (
                        _validate_strict_marks(ctx.user_message)
                        if ctx.strict_field_validation
                        else validate_field("previous_marks", ctx.user_message, raw_input=ctx.user_message)
                    )
                    if not vr_marks.valid and vr_marks.reason:
                        ctx.propose_fields_called = True
                        ctx.rejections["previous_marks"] = vr_marks.reason
                        ctx.rejected_attempts["previous_marks"] = ctx.user_message.strip()
                        return {
                            "ok": False,
                            "edit_field": "previous_marks",
                            "current_value": ctx.fields.get("previous_marks"),
                            "accepted": {},
                            "rejected": {"previous_marks": vr_marks.reason},
                            **_state_snapshot(ctx),
                        }
                if not proposed_fields and edit_field == "date_of_birth":
                    unproposed_dob = _svc()._detect_unproposed_invalid_date(
                        ctx.user_message,
                        awaiting_field="date_of_birth",
                        strict_validation=ctx.strict_field_validation,
                    )
                    if unproposed_dob is not None:
                        proposed_fields = {"date_of_birth": unproposed_dob[0]}
                if not proposed_fields:
                    ctx.propose_fields_called = True
                    ctx.edit_field = edit_field
                    return {
                        "ok": True,
                        "edit_field": edit_field,
                        "current_value": ctx.fields.get(edit_field),
                        "accepted": {},
                        "rejected": {},
                        **_state_snapshot(ctx),
                    }
            if proposed_fields:
                ctx.propose_fields_called = True
            before_call = dict(ctx.fields)
            accepted: dict[str, str] = {}
            rejected: dict[str, str] = {}
            rejection_details: dict[str, dict[str, Any]] = {}
            grounded_regular: dict[str, str] = {}
            grounded_confirming: dict[str, str] = {}
            for name, value in proposed_fields.items():
                if name not in CHATBOT_FIELDS:
                    rejected[name] = "unknown_field"
                    ctx.rejected_attempts[name] = str(value)
                    continue
                if (
                    ctx.strict_field_validation
                    and name == "student_full_name"
                    and ctx.turn_signal == "possible_existing_child"
                    and isinstance(ctx.possible_existing_child, dict)
                ):
                    ctx.needs_confirmation["student_full_name"] = {
                        "field": "student_full_name",
                        "reason": "possible_existing_child",
                        "index": ctx.possible_existing_child.get("index"),
                        "display_name": ctx.possible_existing_child.get("display_name"),
                    }
                    continue
                if (
                    ctx.strict_field_validation
                    and name == "student_full_name"
                    and isinstance(ctx.pending_confirmation, dict)
                    and ctx.pending_confirmation.get("reason") == "possible_existing_child"
                    and _name_key(value) != _name_key(ctx.pending_confirmation.get("value"))
                ):
                    ctx.pending_confirmation = None
                    ctx.needs_confirmation.pop("student_full_name", None)
                if active_strict_pending is not None:
                    if name != strict_pending_field:
                        rejected[name] = "pending_confirmation_active"
                        ctx.rejected_attempts[name] = str(value)
                        continue
                    val_cf = str(value).strip().rstrip(".!?").strip().casefold()
                    if is_decline_marker(value) or val_cf in _DECLINE_OR_NEGATIVE_TOKENS:
                        if is_pending_confirmation_declined(ctx.user_message, active_strict_pending):
                            ctx.pending_confirmation = None
                            ctx.needs_confirmation.pop(strict_pending_field, None)
                            rejected[name] = "pending_confirmation_declined"
                        else:
                            rejected[name] = "pending_confirmation_active"
                        ctx.rejected_attempts[name] = str(value)
                        continue
                confirmed_val = _confirming_pending_value(ctx, name, str(value))
                if name == "student_full_name" and confirmed_val is None:
                    val_cleaned = str(value).strip().rstrip(".!?").strip()
                    if (
                        val_cleaned.casefold() in _svc()._NON_NAME_SINGLE_WORDS
                        or _svc()._is_skip_or_ack_phrase(val_cleaned)
                    ):
                        rejected[name] = (
                            "ambiguous_child_selection"
                            if awaiting_child_selection
                            else "ambiguous_student_name"
                        )
                        ctx.rejected_attempts[name] = str(value)
                        continue
                if (
                    ctx.strict_field_validation
                    and name == "date_of_birth"
                    and confirmed_val is None
                    and has_ambiguous_numeric_date(str(value))
                    and not has_ambiguous_numeric_date(ctx.user_message)
                ):
                    curr_date = _extract_date_candidate_from_message(ctx.user_message)
                    if curr_date is not None:
                        value = curr_date
                    else:
                        rejected[name] = "value_not_stated_by_parent"
                        ctx.rejected_attempts[name] = str(value)
                        continue
                if (
                    name in _svc().OPTIONAL_FIELDS
                    and (is_decline_marker(value) or str(value).strip().casefold() == "no")
                    and confirmed_val is None
                ):
                    snap_cur = _state_snapshot(ctx)
                    if not has_decline_intent(evidence, ctx.user_message) or not is_decline_relevant_to_field(
                        name,
                        evidence,
                        ctx.user_message,
                        awaiting_field=ctx.awaiting_field,
                        next_field=snap_cur.get("next_field"),
                    ):
                        rejected[name] = "missing_decline_evidence"
                        ctx.rejected_attempts[name] = str(value)
                        continue
                if confirmed_val is not None:
                    grounded_confirming[name] = confirmed_val
                elif not _grounded(
                    name,
                    str(value),
                    ctx.user_message,
                    intl_phone=ctx.intl_phone_validation,
                    nationality=ctx.fields.get("nationality"),
                ):
                    rejected[name] = "value_not_stated_by_parent"
                    ctx.rejected_attempts[name] = str(value)
                else:
                    grounded_regular[name] = str(value)

            def _apply_merge_group(group: dict[str, str], *, raw_input_for_group: str, force_bare: bool) -> None:
                if not group:
                    return
                merged, merge_rej = merge_validated_fields(
                    dict(ctx.fields),
                    group,
                    raw_input=raw_input_for_group,
                    allow_bare_name=ctx.allow_bare_name or force_bare,
                )
                for name, raw_val in group.items():
                    if name in merge_rej:
                        rejected[name] = merge_rej[name][1]
                        ctx.rejected_attempts[name] = raw_val
                        vr_extra = (
                            validate_field(
                                name,
                                raw_val,
                                raw_input=raw_input_for_group,
                                nationality=ctx.fields.get("nationality"),
                            )
                            if name == "emergency_contact_phone"
                            else validate_field(name, raw_val, raw_input=raw_input_for_group)
                        )
                        if vr_extra.details:
                            rejection_details[name] = dict(vr_extra.details)
                        continue
                    vr = (
                        validate_field(
                            name,
                            raw_val,
                            raw_input=raw_input_for_group,
                            nationality=ctx.fields.get("nationality"),
                        )
                        if name == "emergency_contact_phone"
                        else validate_field(name, raw_val, raw_input=raw_input_for_group)
                    )
                    merged_val = merged.get(name)
                    if vr.valid and merged_val == vr.value:
                        ctx.fields[name] = str(merged_val)
                        accepted[name] = str(merged_val)
                        if name in _svc().OPTIONAL_FIELDS and (
                            is_decline_marker(merged_val) or str(merged_val).strip().casefold() == "no"
                        ):
                            ctx.verified_declined_optionals.add(name)
                    else:
                        rejected[name] = vr.reason or "contextual_validation_failed"
                        ctx.rejected_attempts[name] = raw_val
                        if vr.details:
                            rejection_details[name] = dict(vr.details)

            _apply_merge_group(grounded_regular, raw_input_for_group=ctx.user_message, force_bare=False)
            _apply_merge_group(grounded_confirming, raw_input_for_group="", force_bare=True)

            grounded = {**grounded_regular, **grounded_confirming}
            if grounded:
                if (
                    (
                        ctx.confirm_single_word_name
                        or (ctx.strict_field_validation and started_awaiting_child_selection)
                    )
                    and ctx.topic in {"welcome", "student_details"}
                    and "student_full_name" in accepted
                ):
                    accepted_name = accepted["student_full_name"]
                    pending_match = "student_full_name" in grounded_confirming
                    prior_cand = ctx.single_word_name_candidate if ctx.strict_field_validation else None
                    retyped_same_cand = (
                        isinstance(prior_cand, dict)
                        and _name_key(prior_cand.get("value")) == _name_key(accepted_name)
                    )
                    if is_single_word_name(accepted_name) and not pending_match and not retyped_same_cand:
                        if before_call.get("student_full_name"):
                            ctx.fields["student_full_name"] = before_call["student_full_name"]
                        else:
                            ctx.fields.pop("student_full_name", None)
                        accepted.pop("student_full_name", None)
                        if ctx.strict_field_validation:
                            ctx.single_word_name_candidate = None
                        pending_entry = {
                            "field": "student_full_name",
                            "value": accepted_name,
                            "reason": "single_word_name",
                        }
                        ctx.pending_confirmation = pending_entry
                        ctx.needs_confirmation["student_full_name"] = dict(pending_entry)
                    else:
                        if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("field") == "student_full_name":
                            ctx.pending_confirmation = None
                        ctx.needs_confirmation.pop("student_full_name", None)
                        if ctx.strict_field_validation:
                            ctx.single_word_name_candidate = None

                if ctx.strict_field_validation:
                    for typo_field in ("nationality", "date_of_birth"):
                        if rejected.get(typo_field) == "possible_typo":
                            cands = list((rejection_details.get(typo_field) or {}).get("candidates") or [])
                            if cands:
                                if before_call.get(typo_field):
                                    ctx.fields[typo_field] = before_call[typo_field]
                                else:
                                    ctx.fields.pop(typo_field, None)
                                pending_entry = {
                                    "field": typo_field,
                                    "value": str(cands[0]),
                                    "raw_value": grounded.get(typo_field, str(proposed_fields.get(typo_field, ""))),
                                    "candidates": cands[:3],
                                    "reason": "possible_typo",
                                }
                                ctx.pending_confirmation = pending_entry
                                ctx.needs_confirmation[typo_field] = dict(pending_entry)
                        elif typo_field in accepted:
                            if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("field") == typo_field:
                                ctx.pending_confirmation = None
                            ctx.needs_confirmation.pop(typo_field, None)

                if ctx.intl_phone_validation and "emergency_contact_phone" in accepted:
                    if (
                        "emergency_contact_phone" in grounded_confirming
                        or accepted["emergency_contact_phone"] == before_call.get("emergency_contact_phone")
                    ):
                        if (
                            isinstance(ctx.pending_confirmation, dict)
                            and ctx.pending_confirmation.get("field") == "emergency_contact_phone"
                        ):
                            ctx.pending_confirmation = None
                        ctx.needs_confirmation.pop("emergency_contact_phone", None)
                    else:
                        mismatch = check_phone_region_mismatch(
                            accepted["emergency_contact_phone"], ctx.fields.get("nationality")
                        )
                        if mismatch is not None:
                            if before_call.get("emergency_contact_phone"):
                                ctx.fields["emergency_contact_phone"] = before_call["emergency_contact_phone"]
                            else:
                                ctx.fields.pop("emergency_contact_phone", None)
                            accepted.pop("emergency_contact_phone", None)
                            pending_entry = {
                                "field": "emergency_contact_phone",
                                "value": mismatch["e164"],
                                "reason": "phone_region_mismatch",
                                **mismatch,
                            }
                            ctx.pending_confirmation = pending_entry
                            ctx.needs_confirmation["emergency_contact_phone"] = dict(pending_entry)
                        else:
                            if (
                                isinstance(ctx.pending_confirmation, dict)
                                and ctx.pending_confirmation.get("field") == "emergency_contact_phone"
                            ):
                                ctx.pending_confirmation = None
                            ctx.needs_confirmation.pop("emergency_contact_phone", None)
                elif ctx.strict_field_validation and "emergency_contact_phone" in accepted:
                    if "emergency_contact_phone" in grounded_confirming:
                        if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("field") == "emergency_contact_phone":
                            ctx.pending_confirmation = None
                        ctx.needs_confirmation.pop("emergency_contact_phone", None)
                    else:
                        phone_val = accepted["emergency_contact_phone"]
                        mismatch = check_phone_nationality_country_mismatch(
                            phone_val, ctx.fields.get("nationality")
                        )
                        if mismatch is not None:
                            if before_call.get("emergency_contact_phone"):
                                ctx.fields["emergency_contact_phone"] = before_call["emergency_contact_phone"]
                            else:
                                ctx.fields.pop("emergency_contact_phone", None)
                            accepted.pop("emergency_contact_phone", None)
                            pending_entry = {
                                "field": "emergency_contact_phone",
                                "value": phone_val,
                                "reason": "phone_country_differs_from_nationality",
                                **mismatch,
                            }
                            ctx.pending_confirmation = pending_entry
                            ctx.needs_confirmation["emergency_contact_phone"] = dict(pending_entry)
                        else:
                            if isinstance(ctx.pending_confirmation, dict) and ctx.pending_confirmation.get("field") == "emergency_contact_phone":
                                ctx.pending_confirmation = None
                            ctx.needs_confirmation.pop("emergency_contact_phone", None)

                dob, grade = ctx.fields.get("date_of_birth"), ctx.fields.get("grade_applying_for")
                if dob and grade and get_settings().AGE_GRADE_MODE == "block":
                    check = check_grade_age_fit(str(dob), str(grade))
                    if check is not None and not check.fits:
                        bad = "grade_applying_for" if "grade_applying_for" in accepted else "date_of_birth"
                        if before_call.get(bad):
                            ctx.fields[bad] = before_call[bad]
                        else:
                            ctx.fields.pop(bad, None)
                        accepted.pop(bad, None)
                        rejected[bad] = "age_grade_mismatch"
                        ctx.rejected_attempts[bad] = grounded.get(bad, str(proposed_fields.get(bad, "")))

                if (ctx.strict_field_validation or ctx.intl_phone_validation) and isinstance(ctx.pending_confirmation, dict):
                    pc_field = str(ctx.pending_confirmation.get("field") or "")
                    if pc_field in rejected and rejected[pc_field] not in {
                        "possible_typo",
                        "pending_confirmation_active",
                        "evidence_not_in_message",
                        "value_not_stated_by_parent",
                    }:
                        ctx.pending_confirmation = None
                        ctx.needs_confirmation.pop(pc_field, None)
                    elif pc_field in accepted:
                        ctx.pending_confirmation = None
                        ctx.needs_confirmation.pop(pc_field, None)

            if accepted:
                ctx.fields_updated_this_turn = True
                if ctx.edit_field and ctx.edit_field in accepted:
                    ctx.edit_field = None
                if ctx.prior_edit_field and ctx.prior_edit_field in accepted:
                    ctx.prior_edit_field = None
                if edit_field and edit_field in accepted:
                    ctx.edit_field = None
            if ctx.edit_field and ctx.edit_field in ctx.needs_confirmation:
                ctx.edit_field = None
            if ctx.prior_edit_field and ctx.prior_edit_field in ctx.needs_confirmation:
                ctx.prior_edit_field = None
            if (
                not accepted
                and not ctx.needs_confirmation
                and edit_field in CHATBOT_FIELDS
                and (not rejected or edit_field in rejected)
                and (active_strict_pending is None or edit_field == strict_pending_field)
            ):
                ctx.edit_field = edit_field
            elif (
                not accepted
                and not ctx.needs_confirmation
                and ctx.prior_edit_field in CHATBOT_FIELDS
                and ctx.prior_edit_field in rejected
                and (active_strict_pending is None or ctx.prior_edit_field == strict_pending_field)
            ):
                ctx.edit_field = ctx.prior_edit_field
            ctx.rejections.update(rejected)
            if ctx.strict_field_validation:
                for name in rejected:
                    ctx.pending_rejections.pop(name, None)
            for name in accepted:
                ctx.rejections.pop(name, None)
                ctx.rejected_attempts.pop(name, None)
                ctx.pending_rejections.pop(name, None)
            snap = _state_snapshot(ctx)
            out: dict[str, Any] = {
                "ok": bool(accepted) or bool(ctx.needs_confirmation) or not rejected,
                "accepted": accepted,
                "rejected": rejected,
                "missing": snap["missing_required"],
                **snap,
            }
            if rejection_details:
                out_details = {k: dict(v) for k, v in rejection_details.items()}
                if ctx.strict_field_validation and rejected.get("date_of_birth") == "possible_typo":
                    dob_det = out_details.get("date_of_birth")
                    if isinstance(dob_det, dict) and dob_det.get("candidates"):
                        disp = _enrich_typo_candidates("date_of_birth", list(dob_det["candidates"]))
                        if disp:
                            dob_det["candidates_display"] = disp
                out["rejection_details"] = out_details
            if ctx.needs_confirmation:
                out_needs = {
                    k: dict(v) for k, v in ctx.needs_confirmation.items()
                }
                if (
                    ctx.strict_field_validation
                    and rejected.get("date_of_birth") == "possible_typo"
                    and isinstance(out_needs.get("date_of_birth"), dict)
                ):
                    dob_nc = out_needs["date_of_birth"]
                    disp = _enrich_typo_candidates("date_of_birth", list(dob_nc.get("candidates") or []))
                    if disp:
                        dob_nc["display_value"] = disp[0]
                        dob_nc["candidates_display"] = disp
                out["needs_confirmation"] = out_needs
            if (
                ctx.strict_field_validation
                and rejected.get("date_of_birth") == "possible_typo"
                and isinstance(out.get("pending_confirmation"), dict)
                and out["pending_confirmation"].get("field") == "date_of_birth"
                and out["pending_confirmation"].get("reason") == "possible_typo"
            ):
                pc_copy = dict(out["pending_confirmation"])
                disp = _enrich_typo_candidates("date_of_birth", list(pc_copy.get("candidates") or []))
                if disp:
                    pc_copy["display_value"] = disp[0]
                    pc_copy["candidates_display"] = disp
                out["pending_confirmation"] = pc_copy
            if (
                ctx.strict_field_validation
                and isinstance(ctx.needs_confirmation.get("student_full_name"), dict)
                and ctx.needs_confirmation["student_full_name"].get("reason") == "single_word_name"
                and "student_full_name" not in accepted
            ):
                swn_val = str(ctx.needs_confirmation["student_full_name"].get("value") or "")
                out["saved"] = False
                if saved_names and not ctx.skip_child_match:
                    out["confirmation_required_note"] = (
                        f"NOT SAVED YET: student_full_name='{swn_val}' is still unsaved pending confirmation. "
                        f"Ask the parent whether '{swn_val}' is a new child's name to add (and if there is a surname or middle name), "
                        f"one of the saved children ({', '.join(saved_names)}), or a casual/non-name remark before asking for any other field."
                    )
                else:
                    out["confirmation_required_note"] = (
                        f"NOT SAVED YET: student_full_name='{swn_val}' is still unsaved pending single-word name confirmation. "
                        f"Ask the parent to confirm whether '{swn_val}' is the child's full name or has a surname/middle name before asking for any other field."
                    )
            return out
        except Exception:  # noqa: BLE001
            logger.exception("propose_fields failed")
            return _err("internal_error", "Could not record the fields; nothing was saved.")

    @tool("decline_optional", args_schema=DeclineOptionalArgs)
    def decline_optional(field: str, evidence: str = "") -> dict:
        """Mark exactly ONE optional field as declined (parent said skip/none for it).
        Requires a verbatim quote in `evidence` from the parent's current message.
        Never use for required fields or to skip a whole topic."""
        try:
            if field not in _svc().OPTIONAL_FIELDS:
                return {
                    "ok": False,
                    "rejected": {field: "not_optional"},
                    "reason": "not_optional",
                    "error": {"code": "not_optional", "message": f"'{field}' is not an optional field."},
                }
            ev_norm = _norm(evidence)
            msg_norm = _norm(ctx.user_message)
            evidence_in_msg = bool(ev_norm) and bool(msg_norm) and (
                ev_norm == msg_norm if len(ev_norm) < 2 else ev_norm in msg_norm
            )
            if not evidence_in_msg:
                return {
                    "ok": False,
                    "rejected": {field: "missing_decline_evidence"},
                    "reason": "missing_decline_evidence",
                    "error": {
                        "code": "missing_decline_evidence",
                        "field": field,
                        "message": (
                            f"Cannot decline '{field}': evidence must be a non-empty verbatim "
                            f"quote from the parent's current message."
                        ),
                    },
                    **_state_snapshot(ctx),
                }
            if (
                isinstance(ctx.pending_confirmation, dict)
                and ctx.pending_confirmation.get("reason") in _TYPO_OR_PHONE_CONFIRM_REASONS
            ):
                pending_field = str(ctx.pending_confirmation.get("field") or "")
                if is_pending_confirmation_declined(ctx.user_message, ctx.pending_confirmation):
                    ctx.pending_confirmation = None
                    ctx.needs_confirmation.pop(pending_field, None)
                    return {
                        "ok": False,
                        "declined_pending_confirmation": True,
                        "error": {
                            "code": "pending_confirmation_declined",
                            "message": (
                                f"Parent declined the confirmation suggestion only; "
                                f"'{pending_field}' is not skipped. Ask the parent for "
                                f"'{pending_field}' again."
                            ),
                        },
                        **_state_snapshot(ctx),
                    }
                return {
                    "ok": False,
                    "error": {
                        "code": "pending_confirmation_active",
                        "message": (
                            f"Resolve pending confirmation for '{pending_field}' "
                            f"before declining optional fields."
                        ),
                    },
                    **_state_snapshot(ctx),
                }
            if ctx.strict_field_validation:
                stated = _svc()._detect_message_field_value(
                    ctx.user_message,
                    awaiting_field=ctx.awaiting_field,
                    strict_validation=True,
                )
                if stated is not None:
                    return {
                        "ok": False,
                        "error": {
                            "code": "message_contains_field_value",
                            "field": stated[0],
                            "value": stated[1],
                            "message": (
                                f"Parent's message states a value for '{stated[0]}' "
                                f"('{stated[1]}'), not a skip. Call propose_fields for "
                                f"'{stated[0]}' instead."
                            ),
                        },
                        **_state_snapshot(ctx),
                    }
            if ctx.strict_field_validation and ctx.fields.get(field):
                snap = _state_snapshot(ctx)
                return {
                    "ok": False,
                    "error": {
                        "code": "already_set",
                        "field": field,
                        "message": (
                            f"'{field}' is already recorded as '{ctx.fields[field]}'. "
                            f"Do not decline it again; handle the current awaiting field "
                            f"'{snap.get('awaiting_field') or snap.get('next_field')}' in '{ctx.topic}'."
                        ),
                    },
                    **snap,
                }
            snap_before = _state_snapshot(ctx)
            if not has_decline_intent(evidence, ctx.user_message) or not is_decline_relevant_to_field(
                field,
                evidence,
                ctx.user_message,
                awaiting_field=ctx.awaiting_field,
                next_field=snap_before.get("next_field"),
            ):
                return {
                    "ok": False,
                    "rejected": {field: "missing_decline_evidence"},
                    "reason": "missing_decline_evidence",
                    "error": {
                        "code": "missing_decline_evidence",
                        "field": field,
                        "message": (
                            f"Cannot decline '{field}': parent's current message does not express "
                            f"skip/none/decline intent for '{field}'."
                        ),
                    },
                    **snap_before,
                }
            if not ctx.fields.get(field):
                ctx.fields[field] = _DECLINED
                ctx.verified_declined_optionals.add(field)
                ctx.fields_updated_this_turn = True
            return {"ok": True, "declined": field, **{k: v for k, v in _state_snapshot(ctx).items()
                                                       if k in ("missing_optional", "missing_in_topic")}}
        except Exception:  # noqa: BLE001
            logger.exception("decline_optional failed")
            return _err("internal_error", "Could not update the field.")

    @tool("advance_topic", args_schema=NoArgs)
    def advance_topic() -> dict:
        """Call advance_topic only when TOPIC COMPLETE is shown. Move to the next topic.
        Refuses (returns blocked + missing) unless every field of the current topic is
        filled or declined. Code decides, not you. Call right after a topic completes, including correction+completion turns."""
        try:
            svc = _svc()
            try:
                idx = AGENT_TOPIC_ORDER.index(ctx.topic)
            except ValueError:
                return _err("unsupported_topic", "The agent cannot advance from this topic.")
            if idx + 1 >= len(AGENT_TOPIC_ORDER):
                return {"ok": False, "blocked": True, "reason": "already_at_review", "missing": []}
            if ctx.pending_confirmation:
                pending_field = ctx.pending_confirmation.get("field")
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": "pending_confirmation",
                    "pending_confirmation": dict(ctx.pending_confirmation),
                    "missing": [pending_field] if pending_field else [],
                }
            if ctx.needs_confirmation:
                first_nc = next(iter(ctx.needs_confirmation))
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": "pending_confirmation",
                    "pending_confirmation": dict(ctx.needs_confirmation[first_nc]),
                    "missing": sorted(ctx.needs_confirmation.keys()),
                }
            if ctx.rejections:
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": "rejected_this_turn",
                    "rejected": dict(ctx.rejections),
                    "missing": [],
                }

            def _field_genuinely_accepted(fname: str) -> bool:
                val = ctx.fields.get(fname)
                if not val or not str(val).strip():
                    return False
                if fname in svc.REQUIRED_FIELDS:
                    if is_decline_marker(val):
                        return False
                    vr = (
                        validate_field(fname, val, nationality=ctx.fields.get("nationality"))
                        if fname == "emergency_contact_phone"
                        else validate_field(fname, val)
                    )
                    return vr.valid
                if is_decline_marker(val):
                    return fname in ctx.verified_declined_optionals
                return validate_field(fname, val).valid

            if ctx.topic == "welcome":
                if not (_field_genuinely_accepted("student_full_name") or ctx.skip_child_match):
                    return {"ok": False, "blocked": True, "missing": ["student_full_name"]}
            missing = [
                f for f in svc.TOPIC_FIELDS.get(ctx.topic, [])
                if not _field_genuinely_accepted(f)
            ]
            if missing:
                return {"ok": False, "blocked": True, "missing": missing}
            nxt = AGENT_TOPIC_ORDER[idx + 1]
            if nxt == "review":
                missing_req = [
                    f for f in sorted(svc.REQUIRED_FIELDS)
                    if not _field_genuinely_accepted(f)
                ]
                if missing_req:
                    return {"ok": False, "blocked": True, "missing": missing_req}
            ctx.topic = nxt
            ctx.fields_updated_this_turn = False
            return {"ok": True, "moved_to": nxt}
        except Exception:  # noqa: BLE001
            logger.exception("advance_topic failed")
            return _err("internal_error", "Could not change the topic.")

    def _norm_filters(board: str | None, city: str | None, name: str | None) -> dict[str, str]:
        return _svc()._normalize_school_filters(
            {"board": board or "", "city": city or "", "name": name or ""}
        )

    def _search_schools_sync(board: str | None = None, city: str | None = None, name: str | None = None) -> dict:
        try:
            if ctx.query_schools is None:
                return {"ok": True, "schools": []}
            res = ctx.query_schools(_norm_filters(board, city, name))
            if inspect.isawaitable(res):
                if inspect.iscoroutine(res):
                    res.close()
                return _err("async_only", "School query requires async execution.")
            formatted = _format_school_rows(list(res))
            ctx.searched_school_ids.update(row["id"] for row in formatted)
            return {"ok": True, "schools": formatted}
        except Exception:  # noqa: BLE001
            logger.exception("search_schools failed")
            return _err("internal_error", "Could not search schools.")

    async def _search_schools_async(board: str | None = None, city: str | None = None, name: str | None = None) -> dict:
        try:
            if ctx.query_schools is None:
                return {"ok": True, "schools": []}
            res = ctx.query_schools(_norm_filters(board, city, name))
            rows = await res if inspect.isawaitable(res) else res
            formatted = _format_school_rows(list(rows))
            ctx.searched_school_ids.update(row["id"] for row in formatted)
            return {"ok": True, "schools": formatted}
        except Exception:  # noqa: BLE001
            logger.exception("search_schools failed")
            return _err("internal_error", "Could not search schools.")

    search_schools = StructuredTool.from_function(
        func=_search_schools_sync,
        coroutine=_search_schools_async,
        name="search_schools",
        description=(
            "Search active schools by optional board, city, or name filters. "
            "Returns up to 10 active schools (id, name, board, city). Writes nothing."
        ),
        args_schema=SearchSchoolsArgs,
    )

    def _select_schools_sync(school_ids: list[UUID]) -> dict:
        try:
            ordered, err = _check_select_schools_ready(ctx, school_ids)
            if err is not None:
                return err
            if ctx.query_schools is None:
                return _apply_school_selection(ctx, ordered, [], set(ctx.already_submitted_school_ids))
            res = ctx.query_schools({})
            if inspect.isawaitable(res):
                if inspect.iscoroutine(res):
                    res.close()
                return _err("async_only", "School verification requires async execution.")
            submitted = set(ctx.already_submitted_school_ids)
            if ctx.get_submitted_school_ids is not None:
                sub_res = ctx.get_submitted_school_ids()
                if inspect.isawaitable(sub_res):
                    if inspect.iscoroutine(sub_res):
                        sub_res.close()
                    return _err("async_only", "School verification requires async execution.")
                submitted.update(str(x) for x in sub_res)
            return _apply_school_selection(ctx, ordered, list(res), submitted)
        except Exception:  # noqa: BLE001
            logger.exception("select_schools failed")
            return _err("internal_error", "Could not select schools.")

    async def _select_schools_async(school_ids: list[UUID]) -> dict:
        try:
            ordered, err = _check_select_schools_ready(ctx, school_ids)
            if err is not None:
                return err
            rows: list[dict[str, Any]] = []
            if ctx.query_schools is not None:
                res = ctx.query_schools({})
                rows = list(await res if inspect.isawaitable(res) else res)
            submitted = set(ctx.already_submitted_school_ids)
            if ctx.get_submitted_school_ids is not None:
                sub_res = ctx.get_submitted_school_ids()
                extra = await sub_res if inspect.isawaitable(sub_res) else sub_res
                submitted.update(str(x) for x in extra)
            return _apply_school_selection(ctx, ordered, rows, submitted)
        except Exception:  # noqa: BLE001
            logger.exception("select_schools failed")
            return _err("internal_error", "Could not select schools.")

    select_schools = StructuredTool.from_function(
        func=_select_schools_sync,
        coroutine=_select_schools_async,
        name="select_schools",
        description=(
            "Stage selected school UUIDs after all required student details are complete. "
            "IDs are verified against active, not-yet-submitted schools."
        ),
        args_schema=SelectSchoolsArgs,
    )

    return [
        get_application_state,
        propose_fields,
        decline_optional,
        advance_topic,
        search_schools,
        select_schools,
        _build_search_policy_tool(retr),
    ]


__all__ = [
    "AgentContext", "build_agent_tools", "FieldName", "OptionalFieldName",
    "APPLICATION_REQUIRED_FIELDS", "AGENT_TOPIC_ORDER", "MAX_SCHOOL_RESULTS",
]

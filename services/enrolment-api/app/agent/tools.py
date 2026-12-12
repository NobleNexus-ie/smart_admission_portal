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
    CHATBOT_FIELDS,
    check_grade_age_fit,
    merge_validated_fields,
    validate_application_form,
    validate_field,
)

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
    saved: bool = False
    topic: str = "student_details"  # staged topic (committed by the service gate)
    rejections: dict[str, str] = field(default_factory=dict)  # this turn: field -> reason
    rejected_attempts: dict[str, str] = field(default_factory=dict)  # this turn: field -> raw value
    pending_rejections: dict[str, dict[str, str]] = field(default_factory=dict)  # prior unresolved
    allow_bare_name: bool = True
    selected_school_ids: list[str] = field(default_factory=list)  # staged school IDs
    already_submitted_school_ids: set[str] = field(default_factory=set)
    query_schools: Callable[[dict[str, str]], Any] | None = None
    get_submitted_school_ids: Callable[[], Any] | None = None
    commit_gate: Callable[[str], Any] | None = None  # invoked once by after_agent middleware


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message, **extra}}


class RecordFieldArgs(BaseModel):
    field: FieldName = Field(description="Application field to record.")
    value: str = Field(description="Value exactly as the parent stated it for this field.")


class SavePolicyArgs(BaseModel):
    query: str = Field(min_length=2, description="Parent's policy/FAQ question in plain words.")


class SaveApplicationArgs(BaseModel):
    pass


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


def build_tools(ctx: AgentContext, retriever: PolicyRetriever | None = None) -> list[BaseTool]:
    retr = retriever if retriever is not None else PolicyRetriever()

    @tool("record_field", args_schema=RecordFieldArgs)
    def record_field(field: str, value: str) -> dict:
        """Record ONE student/application field the parent just provided.

        The value is validated and normalised by code before it is stored.
        If validation fails nothing is written and the existing value is kept;
        read `error.message` and ask the parent to correct it. Only record
        values the parent actually stated about the student (never the
        parent's own details). Returns {"ok": true, "field", "value"} on success.
        """
        try:
            if field not in CHATBOT_FIELDS:
                return _err("unknown_field", f"Unknown field '{field}'.")
            if not isinstance(value, str) or not value.strip():
                return _err("empty_value", "Value must be a non-empty string.", field=field)
            result = validate_field(field, value, raw_input=ctx.user_message or value)
            if not result.valid:
                return _err(
                    "invalid_value", f"'{value}' is not valid for {field}.",
                    field=field, reason=result.reason or "invalid_value",
                    kept=ctx.fields.get(field),
                )
            ctx.fields[field] = result.value
            return {"ok": True, "field": field, "value": result.value}
        except Exception:  # noqa: BLE001 - tools must never raise to the agent
            logger.exception("record_field failed")
            return _err("internal_error", "Could not record the field; nothing was saved.")

    @tool("save_application", args_schema=SaveApplicationArgs)
    def save_application() -> dict:
        """Save the application draft. Takes no arguments.

        Refuses (nothing is written) unless ALL mandatory fields are present
        and valid AND the parent has explicitly confirmed the summary.
        On refusal, `error.code` is `missing_fields` (see `error.missing`),
        `invalid_fields`, or `not_confirmed` (show the summary and ask the
        parent to confirm). This tool cannot submit the application.
        """
        try:
            if ctx.saved:
                return {"ok": True, "already_saved": True}
            normalized, errors = validate_application_form(dict(ctx.fields), require_required=True)
            missing = sorted(k for k, r in errors.items() if r == "required")
            invalid = {k: r for k, r in errors.items() if r != "required"}
            if missing:
                return _err("missing_fields", "Mandatory fields are missing.", missing=missing)
            if invalid:
                return _err("invalid_fields", "Some fields are invalid.", invalid=invalid)
            if not ctx.parent_confirmed:
                return _err("not_confirmed", "The parent has not confirmed the details yet.")
            if ctx.persist is None:
                return _err("persistence_unavailable", "No persistence is configured; nothing saved.")
            ctx.persist(normalized)
            ctx.saved = True
            return {"ok": True, "saved_fields": sorted(k for k, v in normalized.items() if v)}
        except Exception:  # noqa: BLE001
            logger.exception("save_application failed")
            return _err("internal_error", "Could not save the application; nothing was saved.")

    search_policy = _build_search_policy_tool(retr)
    return [record_field, save_application, search_policy]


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


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip().casefold()


def _grounded(field_name: str, value: str, message: str) -> bool:
    """Parent-supplied names/phones must literally appear in the current turn."""
    if field_name in _GROUNDED_TEXT_FIELDS:
        msg = _norm(message)
        return all(tok in msg for tok in _norm(value).split())
    if field_name == "emergency_contact_phone":
        return re.sub(r"\D", "", value)[-10:] in re.sub(r"\D", "", message)
    return True


def _svc():
    from app.services import chatbot_service as svc  # lazy: avoids an import cycle

    return svc


def _state_snapshot(ctx: AgentContext) -> dict[str, Any]:
    svc = _svc()
    filled = {k: v for k, v in ctx.fields.items() if v}
    missing_required = [f for f in sorted(svc.REQUIRED_FIELDS) if not filled.get(f)]
    missing_optional = [f for f in sorted(svc.OPTIONAL_FIELDS) if not filled.get(f)]
    topic_fields = svc.TOPIC_FIELDS.get(ctx.topic, [])
    snap: dict[str, Any] = {
        "topic": ctx.topic,
        "fields": filled,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
        "missing_in_topic": [f for f in topic_fields if not filled.get(f)],
        "rejected_this_turn": dict(ctx.rejections),
        "pending_rejections": {
            k: dict(v) for k, v in ctx.pending_rejections.items() if isinstance(v, dict)
        },
    }
    dob, grade = filled.get("date_of_birth"), filled.get("grade_applying_for")
    if dob and grade:
        try:
            check = check_grade_age_fit(dob, grade)
        except ValueError:
            check = None
        if check is not None and not check.fits:
            snap["age_grade_warning"] = {
                "grade": check.grade, "min_age_years": check.min_age_years,
                "age_years": check.age_years, "age_months": check.age_months,
            }
    return snap


MAX_SCHOOL_RESULTS = 10


class ProposeFieldsArgs(BaseModel):
    fields: dict[FieldName, str] = Field(
        description="Field -> value, exactly as the parent said it about the student."
    )
    evidence: str = Field(
        min_length=2, description="Exact quote from the parent's CURRENT message supporting the values."
    )


class DeclineOptionalArgs(BaseModel):
    field: OptionalFieldName = Field(description="The ONE optional field the parent declined.")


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
    active_ids = {str(s["id"]) for s in rows if s.get("status", "active") == "active"}
    accepted: list[str] = []
    rejected: dict[str, str] = {}
    for sid in ordered:
        if sid in submitted:
            rejected[sid] = "already_submitted"
        elif sid not in active_ids:
            rejected[sid] = "inactive_or_unknown"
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
        age-grade warning. Call this BEFORE asking the parent any question."""
        try:
            return {"ok": True, **_state_snapshot(ctx)}
        except Exception:  # noqa: BLE001
            logger.exception("get_application_state failed")
            return _err("internal_error", "Could not read the application state.")

    @tool("propose_fields", args_schema=ProposeFieldsArgs)
    def propose_fields(fields: dict, evidence: str) -> dict:
        """Record student field values the parent just stated. `evidence` must be an
        exact quote from the parent's current message. Code validates every value;
        rejected values are never stored and keep the previous valid value.
        Returns accepted, rejected{field: reason} and missing."""
        try:
            if _norm(evidence) not in _norm(ctx.user_message):
                for name, val in fields.items():
                    ctx.rejections[name] = "evidence_not_in_message"
                    ctx.rejected_attempts[name] = str(val)
                return {"ok": False, "accepted": {}, "rejected": dict(ctx.rejections),
                        "error": {"code": "evidence_not_in_message",
                                  "message": "Evidence must be an exact quote from the parent's message."}}
            before_call = dict(ctx.fields)
            accepted: dict[str, str] = {}
            rejected: dict[str, str] = {}
            grounded: dict[str, str] = {}
            for name, value in fields.items():
                if name not in CHATBOT_FIELDS:
                    rejected[name] = "unknown_field"
                    ctx.rejected_attempts[name] = str(value)
                elif not _grounded(name, str(value), ctx.user_message):
                    rejected[name] = "value_not_stated_by_parent"
                    ctx.rejected_attempts[name] = str(value)
                else:
                    grounded[name] = str(value)

            if grounded:
                merged, merge_rej = merge_validated_fields(
                    dict(ctx.fields),
                    grounded,
                    raw_input=ctx.user_message,
                    allow_bare_name=ctx.allow_bare_name,
                )
                for name, raw_val in grounded.items():
                    if name in merge_rej:
                        rejected[name] = merge_rej[name][1]
                        ctx.rejected_attempts[name] = raw_val
                        continue
                    vr = validate_field(name, raw_val, raw_input=ctx.user_message)
                    merged_val = merged.get(name)
                    if vr.valid and merged_val == vr.value:
                        ctx.fields[name] = str(merged_val)
                        accepted[name] = str(merged_val)
                    else:
                        rejected[name] = vr.reason or "contextual_validation_failed"
                        ctx.rejected_attempts[name] = raw_val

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
                        ctx.rejected_attempts[bad] = grounded.get(bad, str(fields.get(bad, "")))

            ctx.rejections.update(rejected)
            for name in accepted:
                ctx.rejections.pop(name, None)
                ctx.rejected_attempts.pop(name, None)
                ctx.pending_rejections.pop(name, None)
            snap = _state_snapshot(ctx)
            return {
                "ok": bool(accepted) or not rejected,
                "accepted": accepted,
                "rejected": rejected,
                "missing": snap["missing_required"],
                "missing_required": snap["missing_required"],
                "missing_in_topic": snap["missing_in_topic"],
                **({"age_grade_warning": snap["age_grade_warning"]} if "age_grade_warning" in snap else {}),
            }
        except Exception:  # noqa: BLE001
            logger.exception("propose_fields failed")
            return _err("internal_error", "Could not record the fields; nothing was saved.")

    @tool("decline_optional", args_schema=DeclineOptionalArgs)
    def decline_optional(field: str) -> dict:
        """Mark exactly ONE optional field as declined (parent said skip/none for it).
        Never use for required fields or to skip a whole topic."""
        try:
            if field not in _svc().OPTIONAL_FIELDS:
                return _err("not_optional", f"'{field}' is not an optional field.")
            if not ctx.fields.get(field):
                ctx.fields[field] = _DECLINED
            return {"ok": True, "declined": field, **{k: v for k, v in _state_snapshot(ctx).items()
                                                       if k in ("missing_optional", "missing_in_topic")}}
        except Exception:  # noqa: BLE001
            logger.exception("decline_optional failed")
            return _err("internal_error", "Could not update the field.")

    @tool("advance_topic", args_schema=NoArgs)
    def advance_topic() -> dict:
        """Move to the next topic. Refuses (returns blocked + missing) unless every
        field of the current topic is filled or declined. Code decides, not you."""
        try:
            svc = _svc()
            try:
                idx = AGENT_TOPIC_ORDER.index(ctx.topic)
            except ValueError:
                return _err("unsupported_topic", "The agent cannot advance from this topic.")
            if idx + 1 >= len(AGENT_TOPIC_ORDER):
                return {"ok": False, "blocked": True, "reason": "already_at_review", "missing": []}
            missing = [f for f in svc.TOPIC_FIELDS.get(ctx.topic, []) if not ctx.fields.get(f)]
            if missing:
                return {"ok": False, "blocked": True, "missing": missing}
            nxt = AGENT_TOPIC_ORDER[idx + 1]
            if nxt == "review":
                missing_req = [f for f in sorted(svc.REQUIRED_FIELDS) if not ctx.fields.get(f)]
                if missing_req:
                    return {"ok": False, "blocked": True, "missing": missing_req}
            ctx.topic = nxt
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
            return {"ok": True, "schools": _format_school_rows(list(res))}
        except Exception:  # noqa: BLE001
            logger.exception("search_schools failed")
            return _err("internal_error", "Could not search schools.")

    async def _search_schools_async(board: str | None = None, city: str | None = None, name: str | None = None) -> dict:
        try:
            if ctx.query_schools is None:
                return {"ok": True, "schools": []}
            res = ctx.query_schools(_norm_filters(board, city, name))
            rows = await res if inspect.isawaitable(res) else res
            return {"ok": True, "schools": _format_school_rows(list(rows))}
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
    "AgentContext", "build_tools", "build_agent_tools", "FieldName", "OptionalFieldName",
    "APPLICATION_REQUIRED_FIELDS", "AGENT_TOPIC_ORDER", "MAX_SCHOOL_RESULTS",
]

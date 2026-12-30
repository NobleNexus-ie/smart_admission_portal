"""Privacy-filtered, best-effort LangSmith tracing for parent enrollment.

Every free-text input, output, and exception is redacted before it can be
submitted. Custom runs separately emit a small allow-listed set of structural
facts (field names, topic names, validation codes, and success flags).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Awaitable, Callable

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)
_CURRENT_REQUEST_EXECUTION: ContextVar[dict[str, Any] | None] = ContextVar(
    "parent_chatbot_execution", default=None,
)
_ROOT_USAGE_CB_VAR: ContextVar[Any | None] = ContextVar(
    "parent_chatbot_usage_cb", default=None,
)
_EVAL_TRACING_ACTIVE: ContextVar[bool] = ContextVar(
    "parent_chatbot_eval_tracing", default=False,
)
try:
    from langchain_core.callbacks import BaseCallbackHandler as _BaseCallbackHandler
    from langchain_core.tracers.context import register_configure_hook as _register_configure_hook

    _register_configure_hook(_ROOT_USAGE_CB_VAR, inheritable=True)
except Exception:  # pragma: no cover - defensive import guard
    _BaseCallbackHandler = object  # type: ignore[misc, assignment]

_FIELDS = frozenset({
    "student_full_name", "date_of_birth", "gender", "nationality",
    "grade_applying_for", "previous_school_name", "previous_board",
    "previous_marks", "emergency_contact_name", "emergency_contact_phone",
    "medical_conditions", "special_needs",
})
_TOPICS = frozenset({
    "welcome", "student_details", "academic_history", "additional_info",
    "review", "schools", "documents",
})
_SAFE_KEYS = frozenset({
    "component", "event", "operation", "topic", "from_topic", "to_topic",
    "current_topic", "field_names", "candidate_fields", "accepted_fields", "rejected_fields",
    "missing_fields", "missing_required_fields", "required_fields",
    "validation_codes", "validation_status", "state_transition",
    "persistence_succeeded", "persistence_stage", "success", "candidate_count", "message_present",
    "provider", "model", "ls_provider", "ls_model_name", "error_type",
    "run_status", "entrypoint", "generation_success", "finish_reason",
    "token_usage", "input_tokens", "output_tokens", "prompt_tokens",
    "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens", "output_present",
    "output_length", "tool_call_count", "sanitized_model_output", "fallback_reason",
    "failure_category",
    "failed_provider", "failed_model",
    "final_provider", "execution_status", "provider_failures", "fallback_depth",
    "turn_type",
    "env", "agent_mode", "session_id", "latency_ms",
    "shadow_tool_names", "shadow_tool_call_count", "shadow_limit_hit",
    "shadow_changed_fields", "shadow_legacy_changed_fields", "shadow_fields_match",
    "shadow_both_empty",
    "shadow_agent_topic", "shadow_legacy_topic", "shadow_topic_match",
    "shadow_reply_produced", "shadow_agent_failed",
    "agent_fallback_to_legacy", "agent_failure_category",
})
_SAFE_TOOL_NAMES = frozenset({
    "get_application_state", "propose_fields", "decline_optional",
    "advance_topic", "search_schools", "select_schools", "search_policy",
})
_SAFE_CODES = frozenset({
    "unknown_field", "empty_value", "invalid_calendar_date",
    "ambiguous_day_month_order", "incomplete_or_unrecognized_date",
    "future_date", "incomplete_date", "approximate_age_is_not_a_date",
    "conflicting_date_mentions", "grade_needs_current_class_context",
    "uncertain_grade_phrase", "unsupported_gender",
    "gender_inference_requires_confirmation", "unsupported_grade",
    "contact_name_missing", "invalid_phone_characters", "invalid_phone_length",
    "invalid_value", "contextual_validation_failed",
    "parent_name_not_student_name", "ambiguous_student_name",
    "ambiguous_student_referent", "ambiguous_referent",
    "required_field_cannot_be_declined",
    "single_word_name", "incomplete_year", "not_a_date",
    "relative_date", "greeting_only",
    "possible_typo", "not_a_nationality", "invalid_country_code",
    "wrong_digit_count", "phone_country_differs_from_nationality",
    "phone_unparseable", "phone_impossible_length",
    "phone_invalid_for_region", "phone_region_mismatch",
    "negative_marks", "marks_out_of_range", "negated_gender_mention",
    "invalid_school_name",
    "pending_confirmation_declined", "pending_confirmation_active",
    "message_contains_field_value", "needs_more_name",
    "possible_existing_child",
    "confirm_child_vs_parent_name",
    "ambiguous_child_selection",
    "invalid_name",
    "invalid_board",
    "invalid_marks",
    "missing_decline_evidence",
    "not_in_search_results",
    "no_prior_school_search",
})
_SAFE_OPERATIONS = frozenset({
    "chatbot_session_flush", "chatbot_session_commit", "db_commit",
    "application_create", "application_update",
    "application_submit", "multi_application_submit",
})
_SAFE_RUN_FIELDS = frozenset({
    "id", "name", "run_type", "start_time", "end_time", "trace_id",
    "dotted_order", "parent_run_id", "session_name", "status",
})
_SAFE_RUN_NAMES = frozenset({
    "parent_chatbot_request",
    "contextual_semantic_validation_and_merge",
    "missing_required_field_detection", "chatbot_topic_state_transition",
    "application_persistence", "ChatOpenAI", "ChatGoogleGenerativeAI",
    "FakeListChatModel", "FakeToolModel", "RunnableSequence", "RunnableBinding",
    "PydanticOutputParser", "PydanticToolsParser",
    "rule_based_fallback",
    "parent_admissions_agent", "LangGraph", "model", "tools",
    "get_application_state", "propose_fields", "decline_optional",
    "advance_topic", "search_schools", "select_schools",
    "search_policy",
    "ToolCallLimitMiddleware.before_model", "ToolCallLimitMiddleware.after_model",
    "ModelCallLimitMiddleware.before_model", "ModelCallLimitMiddleware.after_model",
    "ModelFallbackMiddleware.wrap_model_call", "ModelFallbackMiddleware.awrap_model_call",
    "_ConfirmGateMiddleware.wrap_tool_call", "_ConfirmGateMiddleware.awrap_tool_call",
    "_PersistenceGateMiddleware.after_agent", "_PersistenceGateMiddleware.aafter_agent",
    "_RecordProviderFailureMiddleware.wrap_model_call", "_RecordProviderFailureMiddleware.awrap_model_call",
    "_prompt.wrap_model_call", "_prompt.awrap_model_call",
})
_SAFE_TAG_RE = re.compile(
    r"^(?:env:[a-z0-9_-]{1,32}|agent_mode:(?:off|shadow|on)|provider:(?:openai|google|rule_based|none)|turn:(?:llm|deterministic)|fallback:(?:none|used|legacy_from_agent)|progress:(?:saved|advanced|none))$"
)
_ENV_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_HASHED_SESSION_RE = re.compile(r"^sha256:[0-9a-f]{16,64}$")
_TOKEN_KEYS = frozenset({
    "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens",
    "total_tokens", "cached_tokens", "reasoning_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
})
_FINISH_REASONS = frozenset({
    "stop", "length", "tool_calls", "function_call", "content_filter",
    "end_turn", "max_tokens", "stop_sequence", "safety", "other",
})
_FALLBACK_REASONS = frozenset({
    "none",
    "no_provider_configured", "provider_attempt_failed",
    "openai_failed_try_gemini_attempt", "openai_failed_try_rule_based_fallback",
    "google_failed_try_rule_based_fallback", "all_ai_providers_failed",
})
_FAILURE_CATEGORIES = frozenset({
    "configuration", "dependency_missing", "model_not_found", "timeout", "authentication", "rate_limit", "network",
    "malformed_response", "unexpected",
})


def _safe_value(key: str, value: Any) -> Any:
    """Keep only values that cannot contain parent/student supplied text."""
    if key not in _SAFE_KEYS:
        return "[REDACTED]"
    if key in {"field_names", "candidate_fields", "accepted_fields", "rejected_fields", "missing_fields",
               "missing_required_fields", "required_fields",
               "shadow_changed_fields", "shadow_legacy_changed_fields"}:
        if not isinstance(value, (list, tuple, set)):
            return []
        return [item for item in value if isinstance(item, str) and item in _FIELDS]
    if key == "shadow_tool_names":
        if not isinstance(value, (list, tuple)):
            return []
        return [item for item in value if isinstance(item, str) and item in _SAFE_TOOL_NAMES]
    if key in {"topic", "from_topic", "to_topic", "current_topic", "shadow_agent_topic", "shadow_legacy_topic"}:
        return value if isinstance(value, str) and (value in _TOPICS or value == "not_applicable") else "unknown"
    if key == "validation_codes":
        if isinstance(value, dict):
            return {
                field: code for field, code in value.items()
                if field in _FIELDS and isinstance(code, str) and code in _SAFE_CODES
            }
        if isinstance(value, (list, tuple, set)):
            return [code for code in value if isinstance(code, str) and code in _SAFE_CODES]
        return []
    if key == "operation":
        if isinstance(value, str) and (
            value in _SAFE_OPERATIONS
            or (value.startswith("chatbot.") and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value))
        ):
            return value
        return "other"
    if key == "persistence_stage":
        return value if value in {"flush", "commit"} else "unknown"
    if key in {"provider", "ls_provider", "failed_provider", "final_provider"}:
        return value if value in {"openai", "google", "google_genai", "fallback", "none"} else "unknown"
    if key == "turn_type":
        return value if value in {"llm", "deterministic"} else "unknown"
    if key in {"model", "ls_model_name", "failed_model"}:
        settings = get_settings()
        allowed_models = {
            getattr(settings, "LLM_MODEL", "gpt-4o-mini"),
            getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash"),
            "rule-based",
        }
        if key == "model":
            allowed_models.add("none")
        return value if isinstance(value, str) and value in allowed_models else "unknown"
    if key == "env":
        return value if isinstance(value, str) and _ENV_RE.fullmatch(value) else "unknown"
    if key == "agent_mode":
        return value if value in {"off", "shadow", "on"} else "unknown"
    if key == "session_id":
        return value if isinstance(value, str) and _HASHED_SESSION_RE.fullmatch(value) else "[REDACTED]"
    if key == "latency_ms":
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 3_600_000:
            return round(float(value), 2)
        return None
    if key == "finish_reason":
        return value if isinstance(value, str) and value in _FINISH_REASONS else "other"
    if key == "token_usage":
        return _sanitize_token_usage(value)
    if key in _TOKEN_KEYS:
        return value if isinstance(value, int) and 0 <= value <= 1_000_000_000 else None
    if key in {"generation_success", "output_present"}:
        return bool(value)
    if key == "output_length":
        return value if isinstance(value, int) and 0 <= value <= 1_000_000 else 0
    if key in {"tool_call_count", "shadow_tool_call_count"}:
        return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1000 else 0
    if key == "sanitized_model_output":
        # Generated prose can echo personal or medical information. Preserve
        # its presence/length separately, never the text itself.
        if isinstance(value, dict):
            return {
                "text": "[REDACTED]" if value.get("text") else "",
                "character_count": _safe_value("output_length", value.get("character_count", 0)),
            }
        return "[REDACTED]" if value else ""
    if key == "fallback_reason":
        if value is None:
            return "none"
        return value if value in _FALLBACK_REASONS else "unknown"
    if key in {"failure_category", "agent_failure_category"}:
        if value is None:
            return None
        return value if value in _FAILURE_CATEGORIES else "unexpected"
    if key == "error_type":
        if value is None:
            return None
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,100}", value) else "Error"
    if key in {"component", "event", "entrypoint", "validation_status", "state_transition", "run_status"}:
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value) else "unknown"
    if key in {
        "success", "persistence_succeeded", "message_present",
        "shadow_limit_hit", "shadow_topic_match", "shadow_fields_match",
        "shadow_both_empty",
        "shadow_reply_produced", "shadow_agent_failed", "agent_fallback_to_legacy",
    }:
        return bool(value)
    if key == "execution_status":
        return value if value in {"success", "error"} else "unknown"
    if key == "fallback_depth":
        return value if isinstance(value, int) and 0 <= value <= 2 else 0
    if key == "provider_failures":
        if not isinstance(value, (list, tuple)):
            return []
        safe_failures = []
        for item in value:
            if not isinstance(item, dict):
                continue
            provider = item.get("provider")
            category = (
                item.get("failure_category")
                if item.get("failure_category") is not None
                else item.get("category")
            )
            if provider in {"openai", "google", "google_genai"} and category in _FAILURE_CATEGORIES:
                safe_failures.append({"provider": provider, "failure_category": category})
        return safe_failures
    if key == "candidate_count":
        return value if isinstance(value, int) and 0 <= value <= 20 else 0
    return "[REDACTED]"


def _sanitize_token_usage(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    safe: dict[str, int] = {}
    for key, item in value.items():
        if key in _TOKEN_KEYS and isinstance(item, int) and 0 <= item <= 1_000_000_000:
            safe[key] = item
        elif isinstance(item, dict):
            safe.update(_sanitize_token_usage(item))
    return safe


def _sanitize_finish_reason(*sources: Any) -> str | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("finish_reason", "finishReason", "stop_reason", "stopReason"):
            value = source.get(key)
            if isinstance(value, str):
                normalized = value.casefold()
                return normalized if normalized in _FINISH_REASONS else "other"
    return None


def _count_tool_calls(value: dict[str, Any], message: Any) -> int:
    if isinstance(message, dict):
        msg_kwargs = message.get("kwargs") if isinstance(message.get("kwargs"), dict) else {}
        for source in (message, msg_kwargs):
            tc = source.get("tool_calls")
            if isinstance(tc, (list, tuple)) and tc:
                return len(tc)
            add_kw = source.get("additional_kwargs")
            if isinstance(add_kw, dict):
                ak_tc = add_kw.get("tool_calls")
                if isinstance(ak_tc, (list, tuple)) and ak_tc:
                    return len(ak_tc)
                if add_kw.get("function_call"):
                    return 1
        return 0
    existing = value.get("tool_call_count")
    if isinstance(existing, int) and not isinstance(existing, bool) and existing > 0:
        return existing
    return 0


def _sanitize_generation(value: Any, *, has_error: bool = False) -> Any:
    if isinstance(value, list):
        return [_sanitize_generation(item, has_error=has_error) for item in value]
    if not isinstance(value, dict):
        return "[REDACTED]"

    message = value.get("message")
    msg_kwargs = message.get("kwargs") if isinstance(message, dict) and isinstance(message.get("kwargs"), dict) else {}
    generation_info = value.get("generation_info")
    response_metadata = (
        message.get("response_metadata") if message.get("response_metadata") is not None else msg_kwargs.get("response_metadata")
    ) if isinstance(message, dict) else None
    usage_metadata = (
        message.get("usage_metadata") if message.get("usage_metadata") is not None else msg_kwargs.get("usage_metadata")
    ) if isinstance(message, dict) else None
    text = value.get("text")
    if text is None and isinstance(message, dict):
        text = message.get("content")
        if text is None:
            text = msg_kwargs.get("content")
    if value.get("sanitized_model_output"):
        safe_text = value["sanitized_model_output"]
        length = value.get("output_length", 0)
    else:
        safe_text = {"text": "[REDACTED]" if text else "", "character_count": len(text) if isinstance(text, str) else 0}
        length = safe_text["character_count"]

    usage: dict[str, int] = {}
    for candidate in (value.get("token_usage"), usage_metadata, response_metadata, generation_info):
        usage.update(_sanitize_token_usage(candidate))
    finish_reason = _sanitize_finish_reason(generation_info, response_metadata, value)
    tool_call_count = _count_tool_calls(value, message)
    has_tool_calls = tool_call_count > 0
    text_present = bool(text) or bool(safe_text.get("text") if isinstance(safe_text, dict) else safe_text)
    output_present = text_present or has_tool_calls
    run_failed = has_error or bool(value.get("error")) or value.get("generation_success") is False
    output = {
        "sanitized_model_output": safe_text,
        "output_present": output_present,
        "output_length": length,
        "tool_call_count": tool_call_count,
        "generation_success": (not run_failed) and (text_present or has_tool_calls),
    }
    if finish_reason is not None:
        output["finish_reason"] = finish_reason
    if usage:
        output["token_usage"] = usage
    return output


def _sanitize_llm_output(value: Any) -> Any:
    if not isinstance(value, dict):
        return "[REDACTED]"
    usage = _sanitize_token_usage(value.get("token_usage") or value.get("usage") or value)
    result: dict[str, Any] = {}
    if usage:
        result["token_usage"] = usage
    finish_reason = _sanitize_finish_reason(value)
    if finish_reason is not None:
        result["finish_reason"] = finish_reason
    model_name = value.get("model_name") or value.get("model")
    if model_name is not None:
        result["model"] = _safe_value("model", model_name)
    return result


def _redact_mapping(payload: Any, *, has_error: bool = False) -> Any:
    """LangSmith anonymizer; unknown structures are redacted by default."""
    if not should_redact_traces():
        return payload
    if not isinstance(payload, dict):
        return "[REDACTED]"
    safe = {}
    for key, value in payload.items():
        if key == "generations":
            safe[key] = _sanitize_generation(value, has_error=has_error)
        elif key == "llm_output":
            safe[key] = _sanitize_llm_output(value)
        elif key in {"usage_metadata", "token_usage"}:
            safe[key] = _sanitize_token_usage(value)
        elif key in {"response_metadata", "generation_info"}:
            details = _sanitize_llm_output(value)
            if "finish_reason" in details:
                details["finish_reason"] = _safe_value("finish_reason", details["finish_reason"])
            safe[key] = details
        elif key == "message" and isinstance(value, dict):
            safe[key] = _sanitize_generation({"message": value}, has_error=has_error)
        elif key in {"execution_status", "provider_failures"}:
            safe[key] = _safe_value(key, value)
        else:
            safe[key] = _safe_value(key, value)
    return safe


def _parse_run_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
            return datetime.fromisoformat(normalized)
        except ValueError:
            return None
    return None


def _normalize_usage_dict(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    clean = _sanitize_token_usage(raw)
    if not clean:
        return None
    inp = clean.get("input_tokens")
    if inp is None:
        inp = clean.get("prompt_tokens", 0)
    out = clean.get("output_tokens")
    if out is None:
        out = clean.get("completion_tokens", 0)
    total = clean.get("total_tokens")
    if total is None:
        total = inp + out
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": total}


def _privacy_filter_run_operations(runs: list[dict]) -> list[dict]:
    """Sanitize complete LangSmith run payloads, including fields Client's
    input/output anonymizer does not cover (serialized model reprs, token
    events, invocation parameters, and attachments).
    """
    if not should_redact_traces():
        return [dict(run) for run in runs]
    project_name = langsmith_project_name()
    filtered = []
    for run in runs:
        safe = {key: value for key, value in run.items() if key in _SAFE_RUN_FIELDS}
        if "name" in safe and (
            not isinstance(safe["name"], str) or safe["name"] not in _SAFE_RUN_NAMES
        ):
            safe["name"] = "redacted_run"
        if safe.get("session_name") != project_name:
            safe.pop("session_name", None)
        if safe.get("run_type") not in {"chain", "llm", "tool", "retriever", "parser", "prompt", "embedding"}:
            safe["run_type"] = "chain"
        if "inputs" in run:
            safe["inputs"] = _redact_mapping(run["inputs"])
        if "outputs" in run:
            safe["outputs"] = _redact_mapping(run["outputs"], has_error=bool(run.get("error")))
        if "error" in run:
            safe["error"] = "[REDACTED]" if run["error"] else None
        raw_tags = run.get("tags")
        if isinstance(raw_tags, (list, tuple)):
            allowed_tags = list(dict.fromkeys(
                tag for tag in raw_tags if isinstance(tag, str) and _SAFE_TAG_RE.fullmatch(tag)
            ))
            if allowed_tags:
                safe["tags"] = allowed_tags
        extra = run.get("extra")
        if isinstance(extra, dict) and isinstance(extra.get("metadata"), dict):
            safe["extra"] = {"metadata": _redact_mapping(extra["metadata"])}
        if isinstance(run.get("child_runs"), list):
            safe["child_runs"] = _privacy_filter_run_operations(run["child_runs"])

        if safe.get("run_type") == "chain" and not safe.get("parent_run_id") and safe.get("end_time"):
            if safe.get("name") == "parent_chatbot_request" and isinstance(safe.get("outputs"), dict):
                existing_tags = list(safe.get("tags") or [])
                if not any(tag.startswith(("provider:", "turn:", "fallback:")) for tag in existing_tags):
                    existing_tags.extend(_turn_classification_tags(
                        safe["outputs"].get("final_provider"),
                        safe["outputs"].get("fallback_depth"),
                    ))
                    safe["tags"] = existing_tags
            extra_dict = safe.setdefault("extra", {})
            meta = extra_dict.setdefault("metadata", {})
            if meta.get("latency_ms") is None:
                start_dt = _parse_run_time(safe.get("start_time"))
                end_dt = _parse_run_time(safe.get("end_time"))
                if start_dt is not None and end_dt is not None:
                    try:
                        delta_ms = max(0.0, (end_dt - start_dt).total_seconds() * 1000.0)
                        meta["latency_ms"] = round(delta_ms, 2)
                    except TypeError:
                        pass

        # Deliberately omit token events, serialized model details,
        # attachments, non-allowlisted tags, and any unrecognized fields.
        filtered.append(safe)
    return filtered


_CLIENT_CACHE: tuple[tuple[bool, str, str | None, bool], Any] | None = None


def _is_truthy(val: str | bool | None) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _is_falsy(val: str | bool | None) -> bool:
    if isinstance(val, bool):
        return not val
    if isinstance(val, str):
        return val.strip().lower() in {"0", "false", "no", "off"}
    return False


_PROD_ENVS = frozenset({"prod", "production"})


def should_redact_traces() -> bool:
    """Return True unless LANGSMITH_REDACT_TRACES is explicitly set to a falsy value.

    In prod/production environments, trace redaction is always forced ON.
    """
    if current_env() in _PROD_ENVS:
        return True
    settings = get_settings()
    use_env = isinstance(settings, Settings)
    if use_env and "LANGSMITH_REDACT_TRACES" in os.environ:
        raw = os.environ["LANGSMITH_REDACT_TRACES"]
    else:
        raw = getattr(settings, "LANGSMITH_REDACT_TRACES", True)
    return not _is_falsy(raw)


@contextmanager
def eval_tracing_passthrough(enabled: bool = True):
    """Allow active langsmith.evaluate() spans to flow through without runtime client override."""
    token = _EVAL_TRACING_ACTIVE.set(bool(enabled))
    try:
        yield
    finally:
        _EVAL_TRACING_ACTIVE.reset(token)


def _has_active_eval_tracing() -> bool:
    if not _EVAL_TRACING_ACTIVE.get():
        return False
    try:
        from langsmith.run_helpers import get_current_run_tree, get_tracing_context

        return get_current_run_tree() is not None or get_tracing_context().get("enabled") is True
    except Exception:
        return False


def current_env() -> str:
    settings = get_settings()
    if isinstance(settings, Settings):
        raw = os.environ.get("APP_ENV") or os.environ.get("ENVIRONMENT") or getattr(settings, "APP_ENV", "dev")
    else:
        raw = getattr(settings, "APP_ENV", None) or getattr(settings, "ENVIRONMENT", None) or "dev"
    norm = str(raw or "dev").strip().lower()
    return norm if _ENV_RE.fullmatch(norm) else "dev"


def normalized_agent_mode(mode: str | None = None) -> str:
    if mode is None:
        settings = get_settings()
        if isinstance(settings, Settings) and "AGENT_MODE" in os.environ:
            raw = os.environ.get("AGENT_MODE", "off")
        else:
            raw = getattr(settings, "AGENT_MODE", "off")
    else:
        raw = mode
    norm = str(raw or "off").strip().lower()
    if norm in {"on", "true", "1", "yes"}:
        return "on"
    return "shadow" if norm == "shadow" else "off"


def _langsmith_env_config() -> tuple[bool, str, str, str | None]:
    """Resolve LangSmith configuration strictly from LANGSMITH_* env vars / settings."""
    settings = get_settings()
    use_env = isinstance(settings, Settings)

    def _read(name: str, default: Any = "") -> Any:
        if use_env and name in os.environ:
            return os.environ[name]
        return getattr(settings, name, default)

    enabled = _is_truthy(_read("LANGSMITH_TRACING", False))
    api_key = str(_read("LANGSMITH_API_KEY", "") or "").strip()
    raw_project = str(_read("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot") or "").strip()
    raw_endpoint = str(_read("LANGSMITH_ENDPOINT", "") or "").strip()

    project_name = raw_project or "VedaAcademy-Parent-Chatbot"
    endpoint = raw_endpoint or None
    return enabled, api_key, project_name, endpoint


def langsmith_project_name() -> str:
    return _langsmith_env_config()[2]


def hash_session_id(session_id: Any) -> str | None:
    if session_id is None:
        return None
    raw = str(session_id).strip()
    if not raw:
        return None
    digest = hashlib.sha256(f"session:{raw}".encode("utf-8")).hexdigest()[:32]
    return f"sha256:{digest}"


def resolve_model_name(*, model: Any = None, settings: Any = None) -> str:
    s = settings or get_settings()
    primary = str(getattr(s, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
    fallback = str(getattr(s, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
    allowed = {primary, fallback, "rule-based", "none"}
    if isinstance(model, str) and model in allowed:
        return model
    if model is not None and not isinstance(model, str):
        candidate = getattr(model, "model_name", None) or getattr(model, "model", None)
        if isinstance(candidate, str) and candidate in allowed:
            return candidate
    if getattr(s, "OPENAI_API_KEY", ""):
        return primary
    if getattr(s, "GOOGLE_API_KEY", ""):
        return fallback
    return primary


def _turn_classification_tags(final_provider: Any, fallback_depth: Any) -> list[str]:
    if final_provider == "openai":
        provider_tag = "provider:openai"
    elif final_provider in {"google", "google_genai"}:
        provider_tag = "provider:google"
    elif final_provider == "fallback":
        provider_tag = "provider:rule_based"
    else:
        provider_tag = "provider:none"

    if provider_tag == "provider:none":
        return [provider_tag, "turn:deterministic", "fallback:none"]

    fallback_tag = (
        "fallback:used"
        if isinstance(fallback_depth, int) and fallback_depth > 0
        else "fallback:none"
    )
    return [provider_tag, "turn:llm", fallback_tag]


def build_trace_tags(*, agent_mode: str | None = None) -> list[str]:
    return [f"env:{current_env()}", f"agent_mode:{normalized_agent_mode(agent_mode)}"]


def build_trace_metadata(
    *,
    session_id: Any = None,
    model: Any = None,
    agent_mode: str | None = None,
    component: str = "parent_chatbot",
    entrypoint: str | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "component": component,
        "env": current_env(),
        "agent_mode": normalized_agent_mode(agent_mode),
        "model": resolve_model_name(model=model),
    }
    if entrypoint is not None:
        meta["entrypoint"] = entrypoint
    hashed_sid = hash_session_id(session_id)
    if hashed_sid is not None:
        meta["session_id"] = hashed_sid
    return meta


class _RootUsageCallbackHandler(_BaseCallbackHandler):  # type: ignore[misc]
    """Collect token usage across nested LangChain/LangGraph LLM calls."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0
        self.last_model: str | None = None

    def on_llm_end(self, response: Any, **kwargs: Any) -> None:
        usage: dict[str, int] | None = None
        model_name: str | None = None
        generations = getattr(response, "generations", None) or []
        if generations and generations[0]:
            gen0 = generations[0][0]
            msg = getattr(gen0, "message", None)
            if msg is not None:
                usage = _normalize_usage_dict(getattr(msg, "usage_metadata", None))
                resp_meta = getattr(msg, "response_metadata", None)
                if isinstance(resp_meta, dict):
                    model_name = resp_meta.get("model_name") or resp_meta.get("model")
        llm_output = getattr(response, "llm_output", None)
        if isinstance(llm_output, dict):
            if usage is None:
                usage = _normalize_usage_dict(
                    llm_output.get("token_usage") or llm_output.get("usage")
                )
            if model_name is None:
                model_name = llm_output.get("model_name") or llm_output.get("model")
        if usage or model_name:
            with self._lock:
                if usage:
                    self.input_tokens += usage["input_tokens"]
                    self.output_tokens += usage["output_tokens"]
                    self.total_tokens += usage["total_tokens"]
                if isinstance(model_name, str) and model_name:
                    self.last_model = model_name

    def totals(self) -> dict[str, int]:
        with self._lock:
            return {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.total_tokens,
            }


def _langsmith_client():
    global _CLIENT_CACHE
    enabled, api_key, project_name, endpoint = _langsmith_env_config()
    if not enabled or not api_key:
        return None
    redact = should_redact_traces()
    cache_key = (enabled, api_key, endpoint, redact)
    if _CLIENT_CACHE is not None and _CLIENT_CACHE[0] == cache_key:
        return _CLIENT_CACHE[1]
    try:
        from langsmith import Client

        if redact:
            kwargs: dict[str, Any] = {
                "api_key": api_key,
                "anonymizer": _redact_mapping,
                "hide_inputs": _redact_mapping,
                "hide_outputs": _redact_mapping,
                "hide_metadata": _redact_mapping,
                "process_buffered_run_ops": _privacy_filter_run_operations,
                "run_ops_buffer_size": 1,
            }
        else:
            kwargs = {
                "api_key": api_key,
            }
        if endpoint:
            kwargs["api_url"] = endpoint
        client = Client(**kwargs)
        _CLIENT_CACHE = (cache_key, client)
        if redact:
            logger.info("LangSmith tracing enabled, project=%s", project_name)
        else:
            logger.info("LangSmith tracing enabled (redaction=OFF), project=%s", project_name)
        return client
    except Exception:
        logger.warning("LangSmith tracing initialization failed; chatbot processing continues")
        return None


def tracing_available() -> bool:
    enabled, api_key, _project_name, _endpoint = _langsmith_env_config()
    return bool(enabled and api_key and _langsmith_client())


@contextmanager
def _safe_tracing_context():
    """Ensure every custom/automatic child run uses the privacy-filtered client."""
    if _has_active_eval_tracing():
        yield True
        return
    enabled, api_key, project_name, _endpoint = _langsmith_env_config()
    client = _langsmith_client()
    if not enabled or not api_key or client is None:
        yield False
        return
    try:
        from langsmith.run_helpers import tracing_context
        context = tracing_context(
            enabled=True,
            project_name=project_name,
            client=client,
        )
        context.__enter__()
    except Exception:
        logger.warning("LangSmith tracing context failed; chatbot processing continues")
        yield False
        return
    try:
        yield True
    except BaseException as exc:
        context.__exit__(type(exc), exc, exc.__traceback__)
        raise
    else:
        context.__exit__(None, None, None)


@contextmanager
def agent_tracing_context(
    *,
    session_id: Any = None,
    agent_mode: str | None = None,
    model: Any = None,
):
    """Attach privacy-filtered LangSmith tracing context around native LangGraph agent runs."""
    if _has_active_eval_tracing():
        yield True
        return
    enabled, api_key, project_name, _endpoint = _langsmith_env_config()
    client = _langsmith_client()
    if not enabled or not api_key or client is None:
        with _tracing_disabled_context():
            yield False
        return
    already_active = False
    context = None
    try:
        from langsmith.run_helpers import get_tracing_context, tracing_context

        current = get_tracing_context()
        if current.get("enabled") is True and current.get("client") is client:
            already_active = True
        else:
            context = tracing_context(
                enabled=True,
                project_name=project_name,
                client=client,
                tags=build_trace_tags(agent_mode=agent_mode),
                metadata=build_trace_metadata(
                    session_id=session_id,
                    model=model,
                    agent_mode=agent_mode,
                    component="parent_chatbot",
                ),
            )
            context.__enter__()
    except Exception:
        logger.warning("LangSmith agent tracing context failed; agent continues untraced")
        with _tracing_disabled_context():
            yield False
        return
    if already_active:
        yield True
        return
    try:
        yield True
    except BaseException as exc:
        context.__exit__(type(exc), exc, exc.__traceback__)
        raise
    else:
        context.__exit__(None, None, None)


@contextmanager
def _tracing_disabled_context():
    """Prevent an ambient SDK environment flag from enabling an unsafe client."""
    try:
        from langsmith.run_helpers import tracing_context
    except Exception:
        yield
        return
    with tracing_context(enabled=False):
        yield


async def trace_parent_chatbot_operation(
    entrypoint: str,
    operation: Callable[[], Awaitable[Any]],
    *,
    session_id: Any = None,
    agent_mode: str | None = None,
    model: Any = None,
    debug_inputs: dict[str, Any] | None = None,
) -> Any:
    """Trace one parent chatbot endpoint operation; never let trace failures block it."""
    active_eval = _has_active_eval_tracing()
    if not active_eval:
        enabled, api_key, project_name, _endpoint = _langsmith_env_config()
        client = _langsmith_client()
        if not enabled or not api_key or client is None:
            with _tracing_disabled_context():
                return await operation()
    else:
        project_name = None
        client = None
    try:
        from langsmith import traceable
        from langsmith.run_helpers import get_current_run_tree, tracing_context

        execution_state: dict[str, Any] = {"entrypoint": entrypoint}
        tags = build_trace_tags(agent_mode=agent_mode)
        resolved_model = resolve_model_name(model=model) if model is not None else "none"
        metadata = build_trace_metadata(
            session_id=session_id,
            model=resolved_model,
            agent_mode=agent_mode,
            component="parent_chatbot",
            entrypoint=entrypoint,
        )
        usage_cb = _RootUsageCallbackHandler()

        def _process_inputs(_inputs: Any) -> dict[str, Any]:
            base = {
                "component": "parent_chatbot_request",
                "entrypoint": entrypoint,
            }
            if not should_redact_traces() and isinstance(debug_inputs, dict):
                base.update(debug_inputs)
            return base

        @traceable(
            name="parent_chatbot_request",
            run_type="chain",
            tags=tags,
            metadata=metadata,
            process_inputs=_process_inputs,
            process_outputs=lambda output: _parent_request_trace_output(output, execution_state),
        )
        async def traced_request() -> Any:
            started = time.perf_counter()
            cb_token = _ROOT_USAGE_CB_VAR.set(usage_cb)
            try:
                result = await operation()
            except BaseException:
                state["business_error"] = True
                execution_state["execution_status"] = "error"
                raise
            finally:
                _ROOT_USAGE_CB_VAR.reset(cb_token)
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                execution_state["latency_ms"] = latency_ms
                try:
                    run_tree = get_current_run_tree()
                    if run_tree is not None:
                        meta_update: dict[str, Any] = {
                            "latency_ms": latency_ms,
                            "model": _resolve_answered_model(
                                execution_state.get("final_provider"),
                                usage_cb.last_model,
                            ),
                        }
                        for obs_key in _AGENT_OBSERVABILITY_META_KEYS:
                            if obs_key in execution_state:
                                meta_update[obs_key] = _safe_value(obs_key, execution_state[obs_key])
                        run_tree.add_metadata(meta_update)
                        if hasattr(run_tree, "add_tags"):
                            extra_tags = _turn_classification_tags(
                                execution_state.get("final_provider"),
                                execution_state.get("fallback_depth"),
                            )
                            if execution_state.get("agent_fallback_to_legacy"):
                                extra_tags = [*extra_tags, "fallback:legacy_from_agent"]
                            progress = execution_state.get("progress")
                            if progress in {"saved", "advanced", "none"}:
                                extra_tags = [*extra_tags, f"progress:{progress}"]
                            run_tree.add_tags(extra_tags)
                except Exception:
                    pass
            state["result"] = result
            return result

        if active_eval:
            context = nullcontext()
        else:
            context = tracing_context(
                enabled=True,
                project_name=project_name,
                client=client,
                tags=tags,
                metadata=metadata,
            )
        state: dict[str, Any] = {}
        context.__enter__()
    except Exception:
        logger.warning("LangSmith tracing setup failed; chatbot processing continues")
        with _tracing_disabled_context():
            return await operation()

    try:
        execution_token = _CURRENT_REQUEST_EXECUTION.set(execution_state)
        try:
            return await traced_request()
        finally:
            _CURRENT_REQUEST_EXECUTION.reset(execution_token)
    except Exception:
        if state.get("business_error"):
            raise
        if "result" in state:
            # The operation already completed; suppress a trace-finalization error.
            return state["result"]
        logger.warning("LangSmith trace failed before chatbot execution; processing continues")
        with _tracing_disabled_context():
            return await operation()
    finally:
        try:
            context.__exit__(None, None, None)
        except Exception:
            logger.warning("LangSmith trace finalization failed; chatbot response is preserved")


async def run_parent_chatbot_request(
    service: Any, session_id: Any, parent_id: Any, message: str,
) -> dict:
    """Trace one /respond request; never let trace setup/delivery failures block it."""
    return await trace_parent_chatbot_operation(
        "chatbot.respond",
        lambda: service._process_response(session_id, parent_id, message),
        session_id=session_id,
        debug_inputs={"message": message},
    )


def _provider_name() -> str:
    settings = get_settings()
    if settings.OPENAI_API_KEY:
        return "openai"
    if settings.GOOGLE_API_KEY:
        return "google"
    return "fallback"


_AGENT_OBSERVABILITY_META_KEYS = (
    "shadow_tool_names",
    "shadow_tool_call_count",
    "shadow_limit_hit",
    "shadow_changed_fields",
    "shadow_legacy_changed_fields",
    "shadow_fields_match",
    "shadow_both_empty",
    "shadow_agent_topic",
    "shadow_legacy_topic",
    "shadow_topic_match",
    "shadow_reply_produced",
    "shadow_agent_failed",
    "agent_fallback_to_legacy",
    "agent_failure_category",
)


def record_agent_shadow_summary(
    *,
    tool_names: list[str],
    tool_call_count: int,
    limit_hit: bool,
    changed_fields: list[str],
    agent_topic: str,
    reply_produced: bool,
) -> None:
    """Attach redacted shadow-run summary (names/counts/booleans only) to the active request."""
    state = _CURRENT_REQUEST_EXECUTION.get()
    if state is None:
        return
    state.update({
        "shadow_tool_names": _safe_value("shadow_tool_names", tool_names),
        "shadow_tool_call_count": _safe_value("shadow_tool_call_count", tool_call_count),
        "shadow_limit_hit": bool(limit_hit),
        "shadow_changed_fields": sorted(set(_safe_value("shadow_changed_fields", changed_fields))),
        "shadow_agent_topic": _safe_value("shadow_agent_topic", agent_topic),
        "shadow_reply_produced": bool(reply_produced),
    })


def finalize_agent_shadow_comparison(
    *,
    legacy_topic: str | None,
    legacy_changed_fields: list[str],
) -> None:
    """Record legacy topic/field names alongside shadow summary for LangSmith diffing."""
    state = _CURRENT_REQUEST_EXECUTION.get()
    if state is None:
        return
    if "shadow_agent_topic" not in state and not state.get("shadow_agent_failed"):
        return
    safe_legacy_topic = _safe_value("shadow_legacy_topic", legacy_topic)
    safe_legacy_fields = sorted(set(_safe_value("shadow_legacy_changed_fields", legacy_changed_fields)))
    state["shadow_legacy_topic"] = safe_legacy_topic
    state["shadow_legacy_changed_fields"] = safe_legacy_fields
    if "shadow_agent_topic" in state:
        state["shadow_topic_match"] = state["shadow_agent_topic"] == safe_legacy_topic
    if "shadow_changed_fields" in state:
        shadow_fields = sorted(set(state["shadow_changed_fields"]))
        state["shadow_fields_match"] = shadow_fields == safe_legacy_fields
        state["shadow_both_empty"] = (not shadow_fields) and (not safe_legacy_fields)


def record_agent_fallback(*, failure_category: str, mode: str) -> None:
    """Record safe agent failure metadata; only AGENT_MODE=on sets fallback:legacy_from_agent."""
    state = _CURRENT_REQUEST_EXECUTION.get()
    if state is None:
        return
    safe_cat = _safe_value("agent_failure_category", failure_category)
    state["agent_failure_category"] = safe_cat
    if mode == "shadow":
        state["shadow_agent_failed"] = True
    elif mode == "on":
        state["agent_fallback_to_legacy"] = True


def record_turn_progress(*, fields_changed: bool, topic_changed: bool, is_command: bool = False) -> None:
    """Record whether a chat turn saved fields, advanced the topic, or stalled."""
    state = _CURRENT_REQUEST_EXECUTION.get()
    if state is None:
        return
    if fields_changed:
        state["progress"] = "saved"
    elif topic_changed:
        state["progress"] = "advanced"
    elif not is_command:
        state["progress"] = "none"


def record_chatbot_execution(
    *,
    final_provider: str,
    execution_status: str,
    provider_failures: list[dict[str, str]] | None = None,
    fallback_depth: int = 0,
    fallback_reason: str | None = None,
) -> None:
    """Attach only safe final-stage diagnostics to the active parent request."""
    state = _CURRENT_REQUEST_EXECUTION.get()
    if state is None:
        return
    state.update({
        "final_provider": final_provider,
        "execution_status": execution_status,
        "provider_failures": provider_failures or [],
        "fallback_depth": fallback_depth,
    })
    if fallback_reason:
        state["fallback_reason"] = fallback_reason


def _parent_request_trace_output(output: Any, execution_state: dict[str, Any]) -> dict[str, Any]:
    raw_topic = output.get("current_topic") if isinstance(output, dict) else None
    final_provider = execution_state.get("final_provider", "none")
    turn_type = "llm" if final_provider in {"openai", "google", "google_genai", "fallback"} else "deterministic"
    trace_out: dict[str, Any] = {
        "component": "parent_chatbot_response",
        "operation": execution_state.get("entrypoint", "unknown"),
        "success": isinstance(output, (dict, list)),
        "current_topic": raw_topic if raw_topic is not None else "not_applicable",
        "turn_type": turn_type,
        "final_provider": final_provider,
        "execution_status": execution_state.get("execution_status", "success"),
        "provider_failures": execution_state.get("provider_failures", []),
        "fallback_depth": execution_state.get("fallback_depth", 0),
        "fallback_reason": execution_state.get("fallback_reason"),
    }
    if execution_state.get("latency_ms") is not None:
        trace_out["latency_ms"] = execution_state["latency_ms"]
    if not should_redact_traces() and isinstance(output, (dict, list)):
        trace_out["raw_output"] = output
    return trace_out


def _provider_model(provider: str | None) -> str:
    settings = get_settings()
    if provider == "openai":
        return str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
    if provider in {"google", "google_genai"}:
        return str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
    if provider == "fallback":
        return "rule-based"
    return "none"


def _match_configured_model(model_name: Any) -> str | None:
    if not isinstance(model_name, str):
        return None
    raw = model_name.strip()
    if not raw:
        return None
    settings = get_settings()
    primary = str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
    fallback = str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
    if raw == primary or raw.startswith(f"{primary}-"):
        return primary
    normalized = raw.removeprefix("models/")
    if normalized == fallback or normalized.startswith(f"{fallback}-"):
        return fallback
    if raw == "rule-based":
        return "rule-based"
    return None


def _resolve_answered_model(final_provider: Any, last_model: str | None = None) -> str:
    if final_provider in {"openai", "google", "google_genai", "fallback"}:
        return _safe_value("model", _provider_model(final_provider))
    if last_model:
        matched = _match_configured_model(last_model)
        return _safe_value("model", matched) if matched else "unknown"
    return "none"


def _model_output_summary(result: Any) -> dict[str, Any]:
    text = result.get("message") if isinstance(result, dict) else None
    if not should_redact_traces():
        return {
            "text": text if isinstance(text, str) else "",
            "character_count": len(text) if isinstance(text, str) else 0,
        }
    return {
        "text": "[REDACTED]" if isinstance(text, str) and text else "",
        "character_count": len(text) if isinstance(text, str) else 0,
    }


async def trace_rule_based_fallback(
    fallback: Callable[[list[dict[str, str]]], dict],
    messages: list[dict[str, str]],
    *,
    reason: str,
    failure_category: str | None = None,
    failed_provider: str | None = None,
    failed_model: str | None = None,
) -> dict:
    """Trace only a rule-based fallback that the application actually runs."""
    try:
        from langsmith import traceable

        state: dict[str, Any] = {}

        def _fallback_inputs(_inputs: Any) -> dict[str, Any]:
            base: dict[str, Any] = {
                "provider": "fallback",
                "model": "rule-based",
                "fallback_reason": reason,
                "failure_category": failure_category,
                "failed_provider": failed_provider,
                "failed_model": failed_model,
            }
            if not should_redact_traces():
                base["messages"] = messages
            return base

        def _fallback_outputs(result: Any) -> dict[str, Any]:
            base: dict[str, Any] = {
                "provider": "fallback",
                "model": "rule-based",
                "generation_success": bool(
                    isinstance(result, dict)
                    and not result.get("error")
                    and (result.get("message") or result.get("extracted_fields"))
                ),
                "fallback_reason": reason,
                "failure_category": failure_category,
                "candidate_fields": list((result.get("extracted_fields") or {}).keys()) if isinstance(result, dict) else [],
                "candidate_count": len((result.get("extracted_fields") or {})) if isinstance(result, dict) else 0,
                "sanitized_model_output": _model_output_summary(result),
            }
            if not should_redact_traces() and isinstance(result, dict):
                base["extracted_fields"] = dict(result.get("extracted_fields") or {})
            return base

        @traceable(
            name="rule_based_fallback",
            run_type="chain",
            metadata={"component": "rule_based_fallback"},
            process_inputs=_fallback_inputs,
            process_outputs=_fallback_outputs,
        )
        def traced_fallback() -> dict:
            try:
                result = fallback(messages)
            except BaseException:
                state["call_error"] = True
                raise
            state["result"] = result
            return result

        with _safe_tracing_context() as active:
            if active:
                try:
                    return traced_fallback()
                except Exception:
                    if state.get("call_error"):
                        raise
                    if "result" in state:
                        return state["result"]
        with _tracing_disabled_context():
            return fallback(messages)
    except Exception:
        raise


def trace_validated_merge(merge: Callable[..., Any], current: dict, candidates: dict, **kwargs):
    try:
        from langsmith import traceable

        state: dict[str, Any] = {}
        def _merge_inputs(_inputs: Any) -> dict[str, Any]:
            base: dict[str, Any] = {"component": "contextual_semantic_validation"}
            if not should_redact_traces():
                base["current_fields"] = current
                base["candidate_fields"] = candidates
            return base

        def _merge_outputs(result: Any) -> dict[str, Any]:
            base: dict[str, Any] = {
                "component": "validated_application_data_merge",
                "field_names": list(result[0].keys()) if isinstance(result, tuple) and result else [],
                "rejected_fields": list(result[1].keys()) if isinstance(result, tuple) and len(result) > 1 else [],
                "validation_codes": {
                    field: reason for field, (_value, reason) in result[1].items()
                } if isinstance(result, tuple) and len(result) > 1 else {},
                "validation_status": "rejected" if isinstance(result, tuple) and len(result) > 1 and result[1] else "accepted",
            }
            if not should_redact_traces() and isinstance(result, tuple) and result:
                base["merged_fields"] = result[0]
                if len(result) > 1:
                    base["rejected_values"] = {
                        field: {"value": val, "reason": reason}
                        for field, (val, reason) in result[1].items()
                    }
            return base

        @traceable(
            name="contextual_semantic_validation_and_merge",
            run_type="tool",
            metadata={"component": "deterministic_validation"},
            process_inputs=_merge_inputs,
            process_outputs=_merge_outputs,
        )
        def traced_call():
            try:
                result = merge(current, candidates, **kwargs)
            except BaseException:
                state["call_error"] = True
                raise
            state["result"] = result
            return result

        with _safe_tracing_context() as active:
            if active:
                try:
                    return traced_call()
                except Exception:
                    if state.get("call_error"):
                        raise
                    if "result" in state:
                        return state["result"]
        return merge(current, candidates, **kwargs)
    except Exception:
        raise


def trace_required_fields(required_complete: Callable[..., bool], application_data: dict, required: set[str]) -> bool:
    try:
        from langsmith import traceable

        missing = sorted(
            field for field in required
            if not required_complete(application_data, {field})
        )

        state: dict[str, Any] = {}
        def _req_inputs(_inputs: Any) -> dict[str, Any]:
            base: dict[str, Any] = {"component": "missing_required_field_detection"}
            if not should_redact_traces():
                base["application_data"] = application_data
            return base

        @traceable(
            name="missing_required_field_detection",
            run_type="tool",
            metadata={"component": "required_field_check"},
            process_inputs=_req_inputs,
            process_outputs=lambda complete: {
                "component": "missing_required_field_detection",
                "required_fields": sorted(required),
                "missing_required_fields": missing,
                "success": bool(complete),
            },
        )
        def traced_call() -> bool:
            try:
                result = required_complete(application_data, required)
            except BaseException:
                state["call_error"] = True
                raise
            state["result"] = result
            return result

        with _safe_tracing_context() as active:
            if active:
                try:
                    return traced_call()
                except Exception:
                    if state.get("call_error"):
                        raise
                    if "result" in state:
                        return state["result"]
        return required_complete(application_data, required)
    except Exception:
        raise


def trace_state_transition(from_topic: str, to_topic: str) -> None:
    try:
        from langsmith import traceable

        @traceable(
            name="chatbot_topic_state_transition",
            run_type="tool",
            metadata={"component": "chatbot_state"},
            process_inputs=lambda _inputs: {
                "component": "chatbot_state_transition",
                "from_topic": from_topic,
                "to_topic": to_topic,
                "state_transition": f"{from_topic}->{to_topic}",
            },
            process_outputs=lambda _output: {
                "component": "chatbot_state_transition",
                "from_topic": from_topic,
                "to_topic": to_topic,
                "state_transition": f"{from_topic}->{to_topic}",
            },
        )
        def traced_transition() -> bool:
            return True

        with _safe_tracing_context() as active:
            if active:
                traced_transition()
    except Exception:
        # State tracing is observational and must never alter the transition.
        return


async def _record_persistence(
    operation: str,
    succeeded: bool,
    error_type: str | None = None,
    *,
    stage: str | None = None,
) -> None:
    try:
        from langsmith import traceable

        metadata: dict[str, Any] = {"component": "database_persistence", "operation": operation}
        if stage is not None:
            metadata["persistence_stage"] = stage

        @traceable(
            name="application_persistence",
            run_type="tool",
            metadata=metadata,
            process_inputs=lambda _inputs: (
                {"operation": operation, "persistence_stage": stage}
                if stage is not None
                else {"operation": operation}
            ),
            process_outputs=lambda _output: _persistence_trace_output(
                operation, succeeded, error_type, stage=stage
            ),
        )
        async def traced_event() -> None:
            return None

        with _safe_tracing_context() as active:
            if active:
                await traced_event()
    except Exception:
        logger.warning("LangSmith persistence trace failed; database operation is unaffected")


def _persistence_trace_output(
    operation: str,
    succeeded: bool,
    error_type: str | None,
    *,
    stage: str | None = None,
) -> dict[str, Any]:
    output: dict[str, Any] = {
        "operation": operation,
        "persistence_succeeded": succeeded,
    }
    if stage is not None:
        output["persistence_stage"] = stage
    if error_type is not None:
        output["error_type"] = error_type
    return output


async def trace_persistence(db: Any, operation: str) -> None:
    """Flush normally, then emit a best-effort success/failure event."""
    try:
        await db.flush()
    except Exception as exc:
        await _record_persistence(operation, False, type(exc).__name__, stage="flush")
        raise
    await _record_persistence(operation, True, stage="flush")


async def trace_commit(db: Any, operation: str = "db_commit") -> None:
    """Commit normally, then emit a best-effort success/failure event."""
    try:
        await db.commit()
    except Exception as exc:
        await _record_persistence(operation, False, type(exc).__name__, stage="commit")
        raise
    await _record_persistence(operation, True, stage="commit")

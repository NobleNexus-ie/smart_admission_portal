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
from collections import OrderedDict
from contextlib import contextmanager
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
    "output_length", "sanitized_model_output", "fallback_reason",
    "failure_category",
    "failed_provider", "failed_model",
    "final_provider", "execution_status", "provider_failures", "fallback_depth",
    "env", "agent_mode", "session_id", "latency_ms",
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
    "search_policy", "save_application", "record_field",
    "ToolCallLimitMiddleware.before_model", "ToolCallLimitMiddleware.after_model",
    "ModelCallLimitMiddleware.before_model", "ModelCallLimitMiddleware.after_model",
    "ModelFallbackMiddleware.wrap_model_call", "ModelFallbackMiddleware.awrap_model_call",
    "_ConfirmGateMiddleware.wrap_tool_call", "_ConfirmGateMiddleware.awrap_tool_call",
    "_PersistenceGateMiddleware.after_agent", "_PersistenceGateMiddleware.aafter_agent",
    "_prompt.wrap_model_call", "_prompt.awrap_model_call",
})
_SAFE_TAG_RE = re.compile(r"^(?:env:[a-z0-9_-]{1,32}|agent_mode:(?:off|shadow|on))$")
_ENV_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_HASHED_SESSION_RE = re.compile(r"^sha256:[0-9a-f]{16,64}$")
_TRACE_LLM_USAGE: OrderedDict[str, dict[str, dict[str, int]]] = OrderedDict()
_TRACE_LLM_USAGE_LOCK = threading.Lock()
_MAX_TRACKED_TRACES = 512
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
    "no_provider_configured", "provider_attempt_failed",
    "openai_failed_try_gemini_attempt", "openai_failed_try_rule_based_fallback",
    "google_failed_try_rule_based_fallback", "all_ai_providers_failed",
})
_FAILURE_CATEGORIES = frozenset({
    "configuration", "timeout", "authentication", "rate_limit", "network",
    "malformed_response", "unexpected",
})


def _safe_value(key: str, value: Any) -> Any:
    """Keep only values that cannot contain parent/student supplied text."""
    if key not in _SAFE_KEYS:
        return "[REDACTED]"
    if key in {"field_names", "candidate_fields", "accepted_fields", "rejected_fields", "missing_fields",
               "missing_required_fields", "required_fields"}:
        if not isinstance(value, (list, tuple, set)):
            return []
        return [item for item in value if isinstance(item, str) and item in _FIELDS]
    if key in {"topic", "from_topic", "to_topic", "current_topic"}:
        return value if isinstance(value, str) and value in _TOPICS else "unknown"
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
        return value if isinstance(value, str) and value in _SAFE_OPERATIONS else "other"
    if key == "persistence_stage":
        return value if value in {"flush", "commit"} else "unknown"
    if key in {"provider", "ls_provider", "failed_provider", "final_provider"}:
        return value if value in {"openai", "google", "google_genai", "fallback"} else "unknown"
    if key in {"model", "ls_model_name", "failed_model"}:
        settings = get_settings()
        allowed_models = {
            getattr(settings, "LLM_MODEL", "gpt-4o-mini"),
            getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash"),
            "rule-based",
        }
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
        return value if value in _FALLBACK_REASONS else "unknown"
    if key == "failure_category":
        if value is None:
            return None
        return value if value in _FAILURE_CATEGORIES else "unexpected"
    if key == "error_type":
        if value is None:
            return None
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,100}", value) else "Error"
    if key in {"component", "event", "entrypoint", "validation_status", "state_transition", "run_status"}:
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value) else "unknown"
    if key in {"success", "persistence_succeeded", "message_present"}:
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
            category = item.get("category")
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


def _sanitize_generation(value: Any) -> Any:
    if isinstance(value, list):
        return [_sanitize_generation(item) for item in value]
    if not isinstance(value, dict):
        return "[REDACTED]"

    message = value.get("message")
    generation_info = value.get("generation_info")
    response_metadata = message.get("response_metadata") if isinstance(message, dict) else None
    usage_metadata = message.get("usage_metadata") if isinstance(message, dict) else None
    text = value.get("text")
    if text is None and isinstance(message, dict):
        text = message.get("content")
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
    output = {
        "sanitized_model_output": safe_text,
        "output_present": bool(text) or bool(safe_text.get("text") if isinstance(safe_text, dict) else safe_text),
        "output_length": length,
        "generation_success": True,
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


def _redact_mapping(payload: Any) -> Any:
    """LangSmith anonymizer; unknown structures are redacted by default."""
    if not isinstance(payload, dict):
        return "[REDACTED]"
    safe = {}
    for key, value in payload.items():
        if key == "generations":
            safe[key] = _sanitize_generation(value)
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
            safe[key] = _sanitize_generation({"message": value})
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


def _extract_llm_run_usage(safe_run: dict[str, Any]) -> dict[str, int] | None:
    outputs = safe_run.get("outputs")
    if isinstance(outputs, dict):
        llm_output = outputs.get("llm_output")
        if isinstance(llm_output, dict):
            usage = _normalize_usage_dict(llm_output.get("token_usage"))
            if usage:
                return usage
        gens = outputs.get("generations")
        if isinstance(gens, list):
            for gen_group in gens:
                items = gen_group if isinstance(gen_group, list) else [gen_group]
                for gen in items:
                    if isinstance(gen, dict):
                        usage = _normalize_usage_dict(gen.get("token_usage"))
                        if usage:
                            return usage
    extra = safe_run.get("extra")
    if isinstance(extra, dict) and isinstance(extra.get("metadata"), dict):
        meta = extra["metadata"]
        for key in ("usage_metadata", "token_usage"):
            usage = _normalize_usage_dict(meta.get(key))
            if usage:
                return usage
    return None


def _privacy_filter_run_operations(runs: list[dict]) -> list[dict]:
    """Sanitize complete LangSmith run payloads, including fields Client's
    input/output anonymizer does not cover (serialized model reprs, token
    events, invocation parameters, and attachments).
    """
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
            safe["outputs"] = _redact_mapping(run["outputs"])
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

        trace_id_str = str(safe["trace_id"]) if safe.get("trace_id") is not None else None
        run_id_str = str(safe["id"]) if safe.get("id") is not None else None
        if safe.get("run_type") == "llm":
            usage = _extract_llm_run_usage(safe)
            if usage and trace_id_str and run_id_str:
                with _TRACE_LLM_USAGE_LOCK:
                    per_trace = _TRACE_LLM_USAGE.get(trace_id_str)
                    if per_trace is None:
                        if len(_TRACE_LLM_USAGE) >= _MAX_TRACKED_TRACES:
                            _TRACE_LLM_USAGE.popitem(last=False)
                        per_trace = {}
                        _TRACE_LLM_USAGE[trace_id_str] = per_trace
                    else:
                        _TRACE_LLM_USAGE.move_to_end(trace_id_str)
                    per_trace[run_id_str] = usage
        elif safe.get("run_type") == "chain" and not safe.get("parent_run_id") and safe.get("end_time"):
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
            agg = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
            if trace_id_str:
                with _TRACE_LLM_USAGE_LOCK:
                    per_trace = _TRACE_LLM_USAGE.pop(trace_id_str, {})
                for item in per_trace.values():
                    agg["input_tokens"] += item["input_tokens"]
                    agg["output_tokens"] += item["output_tokens"]
                    agg["total_tokens"] += item["total_tokens"]
            existing_usage = meta.get("token_usage")
            existing_total = existing_usage.get("total_tokens", 0) if isinstance(existing_usage, dict) else 0
            if not isinstance(existing_usage, dict) or (existing_total == 0 and agg["total_tokens"] > 0):
                meta["token_usage"] = agg
                meta["input_tokens"] = agg["input_tokens"]
                meta["output_tokens"] = agg["output_tokens"]
                meta["total_tokens"] = agg["total_tokens"]

        # Deliberately omit token events, serialized model details,
        # attachments, non-allowlisted tags, and any unrecognized fields.
        filtered.append(safe)
    return filtered


_CLIENT_CACHE: tuple[tuple[bool, str, str | None], Any] | None = None


def _is_truthy(val: str | bool | None) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on"}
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

    base = raw_project or "VedaAcademy-Parent-Chatbot"
    env = current_env()
    project_name = base if base.lower().endswith(f"-{env}") else f"{base}-{env}"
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
    allowed = {primary, fallback, "rule-based"}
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
    enabled, api_key, _project_name, endpoint = _langsmith_env_config()
    if not enabled or not api_key:
        return None
    cache_key = (enabled, api_key, endpoint)
    if _CLIENT_CACHE is not None and _CLIENT_CACHE[0] == cache_key:
        return _CLIENT_CACHE[1]
    try:
        from langsmith import Client

        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "anonymizer": _redact_mapping,
            "hide_inputs": _redact_mapping,
            "hide_outputs": _redact_mapping,
            "hide_metadata": _redact_mapping,
            "process_buffered_run_ops": _privacy_filter_run_operations,
            "run_ops_buffer_size": 1,
        }
        if endpoint:
            kwargs["api_url"] = endpoint
        client = Client(**kwargs)
        _CLIENT_CACHE = (cache_key, client)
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
    enabled, api_key, project_name, _endpoint = _langsmith_env_config()
    client = _langsmith_client()
    if not enabled or not api_key or client is None:
        with _tracing_disabled_context():
            yield False
        return
    try:
        from langsmith.run_helpers import get_tracing_context, tracing_context

        current = get_tracing_context()
        if current.get("enabled") is True and current.get("client") is client:
            yield True
            return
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
) -> Any:
    """Trace one parent chatbot endpoint operation; never let trace failures block it."""
    enabled, api_key, project_name, _endpoint = _langsmith_env_config()
    client = _langsmith_client()
    if not enabled or not api_key or client is None:
        with _tracing_disabled_context():
            return await operation()
    try:
        from langsmith import traceable
        from langsmith.run_helpers import get_current_run_tree, tracing_context

        execution_state: dict[str, Any] = {}
        tags = build_trace_tags(agent_mode=agent_mode)
        resolved_model = resolve_model_name(model=model)
        metadata = build_trace_metadata(
            session_id=session_id,
            model=resolved_model,
            agent_mode=agent_mode,
            component="parent_chatbot",
            entrypoint=entrypoint,
        )
        usage_cb = _RootUsageCallbackHandler()

        @traceable(
            name="parent_chatbot_request",
            run_type="chain",
            tags=tags,
            metadata=metadata,
            process_inputs=lambda _inputs: {
                "component": "parent_chatbot_request",
                "entrypoint": entrypoint,
            },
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
                usage = usage_cb.totals()
                execution_state["latency_ms"] = latency_ms
                execution_state["token_usage"] = usage
                try:
                    run_tree = get_current_run_tree()
                    if run_tree is not None:
                        meta_update: dict[str, Any] = {
                            "latency_ms": latency_ms,
                            "token_usage": usage,
                            "input_tokens": usage["input_tokens"],
                            "output_tokens": usage["output_tokens"],
                            "total_tokens": usage["total_tokens"],
                        }
                        if usage_cb.last_model:
                            meta_update["model"] = _safe_value("model", usage_cb.last_model)
                        run_tree.add_metadata(meta_update)
                except Exception:
                    pass
            state["result"] = result
            return result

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
    )


def _provider_name() -> str:
    settings = get_settings()
    if settings.OPENAI_API_KEY:
        return "openai"
    if settings.GOOGLE_API_KEY:
        return "google"
    return "fallback"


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
    trace_out: dict[str, Any] = {
        "component": "parent_chatbot_response",
        "success": isinstance(output, (dict, list)),
        "current_topic": output.get("current_topic") if isinstance(output, dict) else None,
        "final_provider": execution_state.get("final_provider", "unknown"),
        "execution_status": execution_state.get("execution_status", "success"),
        "provider_failures": execution_state.get("provider_failures", []),
        "fallback_depth": execution_state.get("fallback_depth", 0),
        "fallback_reason": execution_state.get("fallback_reason"),
    }
    if execution_state.get("latency_ms") is not None:
        trace_out["latency_ms"] = execution_state["latency_ms"]
    if execution_state.get("token_usage") is not None:
        trace_out["token_usage"] = execution_state["token_usage"]
    return trace_out


def _provider_model(provider: str) -> str:
    settings = get_settings()
    if provider == "openai":
        return settings.LLM_MODEL
    if provider in {"google", "google_genai"}:
        return settings.LLM_FALLBACK_MODEL
    return "rule-based"


def _model_output_summary(result: Any) -> dict[str, Any]:
    text = result.get("message") if isinstance(result, dict) else None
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

        @traceable(
            name="rule_based_fallback",
            run_type="chain",
            metadata={"component": "rule_based_fallback"},
            process_inputs=lambda _inputs: {
                "provider": "fallback",
                "model": "rule-based",
                "fallback_reason": reason,
                "failure_category": failure_category,
                "failed_provider": failed_provider,
                "failed_model": failed_model,
            },
            process_outputs=lambda result: {
                "provider": "fallback",
                "model": "rule-based",
                "generation_success": True,
                "fallback_reason": reason,
                "failure_category": failure_category,
                "candidate_fields": list((result.get("extracted_fields") or {}).keys()) if isinstance(result, dict) else [],
                "candidate_count": len((result.get("extracted_fields") or {})) if isinstance(result, dict) else 0,
                "sanitized_model_output": _model_output_summary(result),
            },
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
        @traceable(
            name="contextual_semantic_validation_and_merge",
            run_type="tool",
            metadata={"component": "deterministic_validation"},
            process_inputs=lambda _inputs: {"component": "contextual_semantic_validation"},
            process_outputs=lambda result: {
                "component": "validated_application_data_merge",
                "field_names": list(result[0].keys()) if isinstance(result, tuple) and result else [],
                "rejected_fields": list(result[1].keys()) if isinstance(result, tuple) and len(result) > 1 else [],
                "validation_codes": {
                    field: reason for field, (_value, reason) in result[1].items()
                } if isinstance(result, tuple) and len(result) > 1 else {},
                "validation_status": "rejected" if isinstance(result, tuple) and len(result) > 1 and result[1] else "accepted",
            },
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
        @traceable(
            name="missing_required_field_detection",
            run_type="tool",
            metadata={"component": "required_field_check"},
            process_inputs=lambda _inputs: {"component": "missing_required_field_detection"},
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

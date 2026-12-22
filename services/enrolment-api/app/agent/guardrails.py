"""Agent guardrails: call limits, PII trace redaction, persistence gate.

* Limits: ``ToolCallLimitMiddleware`` (default 8 tool calls/turn) and
  ``ModelCallLimitMiddleware`` cap loops; when a limit is hit, staged state is rolled back
  and nothing is persisted.
* PII: ``TRACE_POLICY`` + ``redact_trace_payload`` scrub phone numbers, emails and dates,
  and delegate mapping structures to ``chatbot_observability._redact_mapping`` before trace
  emission.
* Persistence gate: ``_PersistenceGateMiddleware`` runs once in ``after_agent`` /
  ``aafter_agent`` to roll back on limit hits or invoke ``ctx.commit_gate`` on clean turns.
"""
from __future__ import annotations

import copy
import inspect
import re
from typing import Any

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
    TracePolicy,
    configure_trace_policy,
)
from langchain_core.messages import AIMessage

from app.agent.tools import AgentContext

LIMIT_REPLY = (
    "I'm sorry, I couldn't complete that in one step, and nothing was changed. "
    "Could you please repeat that one detail at a time?"
)

_PHONE_RE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{6,}\d(?!\w)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b"
    r"|(?i:\b\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s+\d{2,4}\b)"
)
_HASHED_SESSION_RE = re.compile(r"^sha256:[0-9a-f]{16,64}$")
_UUID_RE = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def redact_text(text: str) -> str:
    text = _EMAIL_RE.sub("[EMAIL]", text)
    text = _DATE_RE.sub("[DATE]", text)
    text = _UUID_RE.sub("[ID]", text)
    return _PHONE_RE.sub("[PHONE]", text)


def redact_trace_payload(payload: Any) -> Any:
    """Redact PII from anything bound for a trace. Never raises."""
    try:
        from app.services.chatbot_observability import should_redact_traces

        if not should_redact_traces():
            return payload
        if isinstance(payload, str):
            return redact_text(payload)
        if isinstance(payload, dict):
            from app.services.chatbot_observability import _redact_mapping

            return _redact_mapping(payload)
        if isinstance(payload, (list, tuple)):
            return [redact_trace_payload(p) for p in payload]
        return "[REDACTED]"
    except Exception:  # noqa: BLE001
        return "[REDACTED]"


def redact_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Run/trace metadata: keep allow-listed hashed session IDs and scalars, scrub strings."""
    from app.services.chatbot_observability import should_redact_traces

    if not should_redact_traces():
        return dict(metadata)
    safe: dict[str, Any] = {}
    for key, value in metadata.items():
        if key == "session_id" and isinstance(value, str) and _HASHED_SESSION_RE.fullmatch(value):
            safe[key] = value
        elif isinstance(value, str):
            safe[key] = redact_text(value)
        elif isinstance(value, (int, float, bool)) or value is None:
            safe[key] = value
        else:
            safe[key] = "[REDACTED]"
    return safe


TRACE_POLICY = TracePolicy(
    process_inputs=redact_trace_payload,
    process_outputs=redact_trace_payload,
)
configure_trace_policy(TRACE_POLICY)


def _extract_text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)


class _PIITraceRedactionMiddleware(AgentMiddleware):
    """Ensure middleware hook trace spans apply PII redaction before trace upload."""

    trace_policy = TRACE_POLICY


class _PersistenceGateMiddleware(AgentMiddleware):
    """Single ``after_agent`` persistence gate: roll back on limit hits, else commit once."""

    trace_policy = TRACE_POLICY

    def __init__(self, ctx: AgentContext, *, max_tool_calls: int, max_model_calls: int) -> None:
        super().__init__()
        self._ctx = ctx
        self._max_tool_calls = max_tool_calls
        self._max_model_calls = max_model_calls

    def _inspect_and_rollback_if_needed(self, state: dict[str, Any]) -> str | None:
        start = getattr(self._ctx, "_turn_start_idx", 0)
        new = list(state.get("messages", []))[start:]
        ai_msgs = [m for m in new if isinstance(m, AIMessage)]
        requested = sum(len(m.tool_calls) for m in ai_msgs)
        limit_hit = requested > self._max_tool_calls or len(ai_msgs) > self._max_model_calls
        if limit_hit:
            snap = getattr(self._ctx, "_turn_snapshot", None)
            if snap is not None:
                (
                    self._ctx.fields,
                    self._ctx.topic,
                    self._ctx.selected_school_ids,
                    self._ctx.pending_rejections,
                ) = (
                    copy.deepcopy(snap[0]),
                    snap[1],
                    list(snap[2]),
                    copy.deepcopy(snap[3]),
                )
                if len(snap) >= 5:
                    self._ctx.pending_confirmation = copy.deepcopy(snap[4])
                if len(snap) >= 9:
                    self._ctx.single_word_name_candidate = copy.deepcopy(snap[7])
                    self._ctx.skip_child_match = bool(snap[8])
                if len(snap) >= 10:
                    self._ctx.edit_field = snap[9]
                if len(snap) >= 11:
                    self._ctx.prior_edit_field = snap[10]
                if len(snap) >= 12:
                    self._ctx.searched_school_ids = set(snap[11])
                if len(snap) >= 13:
                    self._ctx.verified_declined_optionals = set(snap[12])
            self._ctx.rejections.clear()
            self._ctx.rejected_attempts.clear()
            self._ctx.needs_confirmation.clear()
            setattr(self._ctx, "_limit_hit", True)
            return None
        final = next(
            (m for m in reversed(new) if isinstance(m, AIMessage) and not m.tool_calls and _extract_text(m).strip()),
            None,
        )
        return _extract_text(final).strip() if final is not None else None

    def after_agent(self, state: dict[str, Any], runtime: Any) -> None:
        reply = self._inspect_and_rollback_if_needed(state)
        if reply is not None and self._ctx.commit_gate is not None:
            res = self._ctx.commit_gate(reply)
            if inspect.iscoroutine(res):
                res.close()
        return None

    async def aafter_agent(self, state: dict[str, Any], runtime: Any) -> None:
        reply = self._inspect_and_rollback_if_needed(state)
        if reply is not None and self._ctx.commit_gate is not None:
            res = self._ctx.commit_gate(reply)
            if inspect.isawaitable(res):
                await res
        return None


def persistence_gate(
    ctx: AgentContext, *, max_tool_calls: int = 8, max_model_calls: int | None = None
) -> AgentMiddleware:
    """Single ``after_agent`` gate that rolls back limit hits or flushes staged state once."""
    effective_model_cap = max_model_calls if max_model_calls is not None else max_tool_calls + 2
    return _PersistenceGateMiddleware(
        ctx, max_tool_calls=max_tool_calls, max_model_calls=effective_model_cap
    )


def build_guardrails(
    ctx: AgentContext, *, max_tool_calls: int = 8, max_model_calls: int | None = None
) -> list[Any]:
    effective_model_cap = max_model_calls if max_model_calls is not None else max_tool_calls + 2
    return [
        _PIITraceRedactionMiddleware(),
        ToolCallLimitMiddleware(run_limit=max_tool_calls, exit_behavior="end"),
        ModelCallLimitMiddleware(run_limit=effective_model_cap, exit_behavior="end"),
        persistence_gate(ctx, max_tool_calls=max_tool_calls, max_model_calls=effective_model_cap),
    ]

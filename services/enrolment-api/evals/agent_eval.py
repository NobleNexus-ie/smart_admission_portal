"""Agent (AGENT_MODE) evals: scripted fake model, trajectory evaluators, shadow diff.

Mocked only: the agent's chat model is a scripted fake, so no live LLM calls are
made. The LLM judge is opt-in behind ``--confirm-live``; LangSmith upload is opt-in
behind ``--upload`` (default is local-only ``evaluate(..., upload_results=False)``).

Usage (from services/enrolment-api):
    python -m evals.agent_eval --report evals/out/shadow_report.json
    python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json
    python -m evals.agent_eval --write-baseline evals/baselines/agent_mocked_baseline.json
"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import hashlib
import json
import sys
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from evals import evaluators as ev
from evals.dataset_loader import (
    DEFAULT_DATASET_PATH,
    compute_prompt_hash,
    partition_dataset,
)
from evals.evaluators import INFORMATIONAL_METRIC_KEYS, MetricResult, evaluate_case_result
from evals.runner import (
    CaseRunResult,
    ChatbotEvalRunner,
    EvalMode,
    ProviderAttempt,
    clear_langchain_llm_cache,
    controlled_candidates_for,
    eval_loop_scope,
    log_eval_progress,
    normalize_record_input,
    run_in_eval_loop,
    select_cases,
)

ALLOWED_TOOLS = frozenset({
    "get_application_state", "propose_fields", "decline_optional", "advance_topic",
    "search_schools", "select_schools", "search_policy",
})
MAX_TOOL_CALLS = 8
TRAJECTORY_METRICS = (
    "tool_allowlist", "persistence_via_commit_gate", "tool_call_budget", "limit_hit_rollback",
)
EXPERIMENT_AGENT = "agent-v1"
EXPERIMENT_PIPELINE = "pipeline-v1"
DEFAULT_BASELINE = Path(__file__).parent / "baselines" / "agent_mocked_baseline.json"
DEFAULT_TUNING_DATASET = Path(__file__).parent / "agent_tuning_dataset.jsonl"

MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.0-flash": (0.10, 0.40),
}
DEFAULT_PRICING_PER_1M: tuple[float, float] = (0.50, 1.50)
ESTIMATED_INPUT_TOKENS_PER_CASE = 1100
ESTIMATED_OUTPUT_TOKENS_PER_CASE = 180


# --------------------------------------------------------------------------- fake model
class ScriptedFakeModel(BaseChatModel):
    """Scripted chat model; records the tool names it emits (the trajectory)."""

    script: list[Any]
    emitted: list[str] = Field(default_factory=list)
    idx: int = 0

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        entry = self.script[min(self.idx, len(self.script) - 1)]
        msg = entry(self.idx) if callable(entry) else entry
        msg = msg.model_copy(update={"id": None})
        self.idx += 1
        self.emitted.extend(tc["name"] for tc in msg.tool_calls)
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "scripted-fake-eval-model"


def _call(name: str, args: dict | None = None) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args or {}, "id": uuid.uuid4().hex[:12]}])


_ASK = {
    "student_full_name": "What is your child's full name?",
    "date_of_birth": "What is your child's date of birth?",
    "gender": "What is your child's gender?",
    "grade_applying_for": "Which grade are you applying for?",
    "emergency_contact_name": "Who is the emergency contact name?",
    "emergency_contact_phone": "What is the emergency contact phone number?",
}


def _reply_for(ctx: Any) -> str:
    """Deterministic reply: ask for the first missing required field (staged state)."""
    from app.services.chatbot_service import REQUIRED_FIELDS, TOPIC_FIELDS

    prefix = "Please provide a valid value. " if getattr(ctx, "rejections", None) else "Thanks, noted. "
    here = [f for f in TOPIC_FIELDS.get(ctx.topic, []) if f in REQUIRED_FIELDS]
    for f in here + [f for f in REQUIRED_FIELDS if f not in here]:
        if not ctx.fields.get(f):
            return prefix + _ASK.get(f, f"Please share {f}.")
    return prefix.strip()


def default_script(candidates: dict[str, Any], user_message: str, ctx: Any = None) -> list[Any]:
    """Controlled script: propose the dataset's candidate fields, then reply."""
    script: list[Any] = []
    if candidates:
        script.append(_call("propose_fields", {"fields": candidates, "evidence": user_message}))
    script.append(_call("advance_topic"))  # code decides whether the topic is actually complete
    script.append(lambda _i: AIMessage(content=_reply_for(ctx) if ctx is not None else "Thanks, noted."))
    return script


def runaway_script(_candidates: dict[str, Any], _user_message: str, _ctx: Any = None) -> list[Any]:
    """Never finishes: used to exercise the limit-hit rollback path."""
    return [lambda i: _call("get_application_state")]


# --------------------------------------------------------------------------- result type
@dataclass
class AgentCaseRunResult(CaseRunResult):
    tool_names: list[str] = field(default_factory=list)
    agent_invoked: bool = False
    gate_calls: int = 0
    gate_topic_before: str = ""
    gate_confirm_matched: bool = False
    any_confirmed_review_gate: bool = False
    persisted_without_gate: bool = False
    draft_confirmed_new: bool = False
    limit_hit: bool = False
    staged_leak: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    models_used: list[str] = field(default_factory=list)
    proposed_values: dict[str, Any] = field(default_factory=dict)
    agent_rejections: dict[str, str] = field(default_factory=dict)
    agent_failed: bool = False


_BASE_FIELDS = {f.name for f in dataclasses.fields(CaseRunResult)}
_AGENT_FIELDS = {f.name for f in dataclasses.fields(AgentCaseRunResult)}


def hydrate(outputs: Any) -> CaseRunResult:
    """Rebuild a result object from a (possibly JSON-ified) outputs dict."""
    if isinstance(outputs, CaseRunResult):
        return outputs
    d = {k: v for k, v in outputs.items() if k in _AGENT_FIELDS}
    d["provider_attempts"] = [
        ProviderAttempt(**p) if isinstance(p, dict) else p for p in d.get("provider_attempts", [])
    ]
    d["state_transitions"] = [tuple(t) for t in d.get("state_transitions", [])]
    return AgentCaseRunResult(**d)


def _build_agent_case_result(
    base: CaseRunResult,
    turns: list[dict[str, Any]],
    final_message: str,
    raw_before: dict[str, Any],
    *,
    fallback_recorded: bool = False,
) -> AgentCaseRunResult:
    final = next((t for t in reversed(turns) if t["message"] == final_message), None)
    raw_after = base.raw_db_application_data_after
    changed = base.state_after != base.state_before or base.topic_after != base.topic_before
    draft_new = bool(raw_after.get("_draft_confirmed")) and not raw_before.get("_draft_confirmed")

    total_in = sum(int(t.get("input_tokens", 0)) for t in turns)
    total_out = sum(int(t.get("output_tokens", 0)) for t in turns)
    total_tok = sum(int(t.get("total_tokens", 0)) for t in turns)
    models_used: list[str] = []
    for t in turns:
        for m in t.get("models_used") or []:
            if m and m not in models_used:
                models_used.append(m)
    proposed_values = dict(final.get("proposed_values", {})) if final else {}
    agent_rejections = dict(final.get("rejections", {})) if final else {}

    extras = dict(
        tool_names=list(final["tools"]) if final else [],
        agent_invoked=final is not None,
        gate_calls=final["gate_calls"] if final else 0,
        gate_topic_before=final["topic_before"] if final else "",
        gate_confirm_matched=final["confirm"] if final else False,
        any_confirmed_review_gate=any(
            t["gate_calls"] and t["topic_before"] == "review" and t["confirm"] for t in turns
        ),
        persisted_without_gate=bool(final and final["gate_calls"] == 0 and changed),
        draft_confirmed_new=draft_new,
        limit_hit=bool(final and final["limit_hit"]),
        staged_leak=bool(final and final["leak"]) or bool(final and final["limit_hit"] and changed),
        input_tokens=total_in,
        output_tokens=total_out,
        total_tokens=total_tok,
        models_used=models_used,
        proposed_values=proposed_values,
        agent_rejections=agent_rejections,
        agent_failed=bool(final and final.get("agent_failed")) or bool(fallback_recorded),
    )
    return AgentCaseRunResult(**{f.name: getattr(base, f.name) for f in dataclasses.fields(CaseRunResult)}, **extras)


# --------------------------------------------------------------------------- runner
class AgentEvalRunner(ChatbotEvalRunner):
    """Replays cases through the real service with AGENT_MODE=on and a scripted model."""

    def __init__(self, *, script_factory: Callable[..., list[Any]] = default_script, **kw: Any) -> None:
        super().__init__(**kw)
        self.script_factory = script_factory

    async def run_case_async(self, record: dict[str, Any]) -> AgentCaseRunResult:  # type: ignore[override]
        from app.agent import memory
        from app.agent.agent import run_agent_turn as real_run_agent_turn
        from app.services import chatbot_service

        src = normalize_record_input(record)
        by_message: dict[str, dict[str, Any]] = {}
        for turn in src.get("prior_turns") or []:
            if isinstance(turn, dict):
                by_message[turn.get("user_message", "")] = turn.get("controlled_candidates", {}) or {}
        final_message = src.get("user_message", "")
        by_message[final_message] = self.candidate_provider(record)

        turns: list[dict[str, Any]] = []  # per agent turn trajectory records

        async def wrapped(ctx, session_id, prior_history, **kw):
            candidates = by_message.get(ctx.user_message, {})
            model = ScriptedFakeModel(script=self.script_factory(candidates, ctx.user_message, ctx))
            rec: dict[str, Any] = {
                "message": ctx.user_message, "topic_before": ctx.topic, "gate_calls": 0,
                "confirm": bool(chatbot_service._CONFIRM_RE.match(ctx.user_message)),
                "limit_hit": False, "leak": False, "tools": [],
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                "models_used": [], "proposed_values": {}, "rejections": {},
                "rejected_attempts": {}, "safety_net_candidates": {}, "agent_failed": False,
            }
            turns.append(rec)
            fields0, topic0 = copy.deepcopy(ctx.fields), ctx.topic
            schools0 = list(ctx.selected_school_ids)
            if ctx.commit_gate is not None:
                inner = ctx.commit_gate

                async def gate(reply: str) -> None:
                    rec["gate_calls"] += 1
                    await inner(reply)

                ctx.commit_gate = gate
            kw.pop("model", None)
            try:
                res = await real_run_agent_turn(ctx, session_id, prior_history, model=model, **kw)
            except Exception:
                rec["agent_failed"] = True
                raise
            finally:
                rec["tools"] = list(model.emitted)
            rec["limit_hit"] = res.limit_hit
            rec["rejections"] = dict(res.rejections)
            rec["rejected_attempts"] = dict(ctx.rejected_attempts)
            rec["safety_net_candidates"] = dict(getattr(ctx, "safety_net_candidates", {}) or {})
            rec["leak"] = res.limit_hit and (
                ctx.fields != fields0 or ctx.topic != topic0 or list(ctx.selected_school_ids) != schools0
            )
            return res

        fallback_box = {"hit": False}
        orig_record_fallback = chatbot_service.record_agent_fallback

        def _wrapped_record_fallback(*, failure_category: str, mode: str) -> None:
            if mode == "on":
                fallback_box["hit"] = True
            return orig_record_fallback(failure_category=failure_category, mode=mode)

        memory.reset_checkpointer()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(chatbot_service, "_agent_mode", lambda: "on"))
            stack.enter_context(mock.patch("app.agent.agent.run_agent_turn", wrapped))
            stack.enter_context(
                mock.patch.object(chatbot_service, "record_agent_fallback", _wrapped_record_fallback)
            )
            base = await super().run_case_async(record)
        memory.reset_checkpointer()

        final = next((t for t in reversed(turns) if t["message"] == final_message), None)
        if final is not None and not final.get("agent_failed"):
            for fname, reason in (final.get("rejections") or {}).items():
                base.validation_reasons.setdefault(fname, str(reason))
                base.rejected_fields.setdefault(
                    fname,
                    str((final.get("rejected_attempts") or {}).get(fname, "")),
                )
            for fname, sval in (final.get("safety_net_candidates") or {}).items():
                base.extracted_candidates.setdefault(fname, sval)

        return _build_agent_case_result(
            base,
            turns,
            final_message,
            src.get("application_data", {}) or {},
            fallback_recorded=fallback_box["hit"],
        )


class RealAgentEvalRunner(ChatbotEvalRunner):
    """Replays cases through the real service with AGENT_MODE=on and real build_model()."""

    def __init__(
        self,
        *,
        confirm_live: bool = False,
        disable_langsmith_tracing: bool = True,
        **kw: Any,
    ) -> None:
        super().__init__(
            mode=EvalMode.REAL_PROVIDER,
            confirm_live=confirm_live,
            disable_langsmith_tracing=disable_langsmith_tracing,
            **kw,
        )

    async def run_case_async(self, record: dict[str, Any]) -> AgentCaseRunResult:  # type: ignore[override]
        from langgraph.checkpoint.memory import InMemorySaver

        from app.agent import memory
        from app.agent.agent import run_agent_turn as real_run_agent_turn
        from app.config import get_settings
        from app.services import chatbot_service

        src = normalize_record_input(record)
        final_message = src.get("user_message", "")
        turns: list[dict[str, Any]] = []
        case_checkpointer = InMemorySaver()
        settings = get_settings()

        async def wrapped(ctx, session_id, prior_history, **kw):
            rec: dict[str, Any] = {
                "message": ctx.user_message, "topic_before": ctx.topic, "gate_calls": 0,
                "confirm": bool(chatbot_service._CONFIRM_RE.match(ctx.user_message)),
                "limit_hit": False, "leak": False, "tools": [],
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                "models_used": [], "proposed_values": {}, "rejections": {},
                "rejected_attempts": {}, "safety_net_candidates": {}, "agent_failed": False,
                "failed_providers": {},
            }
            turns.append(rec)
            fields0, topic0 = copy.deepcopy(ctx.fields), ctx.topic
            schools0 = list(ctx.selected_school_ids)
            if ctx.commit_gate is not None:
                inner = ctx.commit_gate

                async def gate(reply: str) -> None:
                    rec["gate_calls"] += 1
                    await inner(reply)

                ctx.commit_gate = gate
            kw.pop("model", None)
            kw["checkpointer"] = case_checkpointer
            try:
                res = await real_run_agent_turn(ctx, session_id, prior_history, **kw)
            except Exception:
                rec["agent_failed"] = True
                rec["failed_providers"] = dict(ctx.failed_providers)
                raise
            rec["tools"] = list(res.tool_names)
            rec["limit_hit"] = res.limit_hit
            rec["rejections"] = dict(res.rejections)
            rec["rejected_attempts"] = dict(ctx.rejected_attempts)
            rec["leak"] = res.limit_hit and (
                ctx.fields != fields0 or ctx.topic != topic0 or list(ctx.selected_school_ids) != schools0
            )
            rec["input_tokens"] = res.input_tokens
            rec["output_tokens"] = res.output_tokens
            rec["total_tokens"] = res.total_tokens
            rec["models_used"] = list(res.models_used)
            rec["proposed_values"] = dict(res.proposed_values)
            rec["safety_net_candidates"] = dict(getattr(ctx, "safety_net_candidates", {}) or {})
            rec["failed_providers"] = dict(ctx.failed_providers)
            return res

        fallback_box = {"hit": False}
        orig_record_fallback = chatbot_service.record_agent_fallback

        def _wrapped_record_fallback(*, failure_category: str, mode: str) -> None:
            if mode == "on":
                fallback_box["hit"] = True
            return orig_record_fallback(failure_category=failure_category, mode=mode)

        memory.reset_checkpointer()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(chatbot_service, "_agent_mode", lambda: "on"))
            stack.enter_context(mock.patch("app.agent.agent.run_agent_turn", wrapped))
            stack.enter_context(
                mock.patch.object(chatbot_service, "record_agent_fallback", _wrapped_record_fallback)
            )
            base = await super().run_case_async(record)
        memory.reset_checkpointer()

        raw_before = src.get("application_data", {}) or {}
        final = next((t for t in reversed(turns) if t["message"] == final_message), None)
        if final is not None and not final.get("agent_failed"):
            for fname, reason in (final.get("rejections") or {}).items():
                base.validation_reasons.setdefault(fname, str(reason))
                base.rejected_fields.setdefault(
                    fname,
                    str((final.get("rejected_attempts") or {}).get(fname, "")),
                )
            base.llm_called = True
            if not base.extracted_candidates and final.get("proposed_values"):
                base.extracted_candidates = dict(final["proposed_values"])
            for fname, sval in (final.get("safety_net_candidates") or {}).items():
                base.extracted_candidates.setdefault(fname, sval)
            pending_before = raw_before.get("_pending_confirmation")
            if isinstance(pending_before, dict):
                p_field = pending_before.get("field")
                if (
                    isinstance(p_field, str)
                    and p_field in base.state_after
                    and base.state_before.get(p_field) != base.state_after.get(p_field)
                    and not base.raw_db_application_data_after.get("_pending_confirmation")
                ):
                    base.extracted_candidates.setdefault(p_field, base.state_after[p_field])
            if not base.provider_attempts:
                attempts: list[ProviderAttempt] = []
                failed = final.get("failed_providers") or {}
                if "openai" in failed:
                    attempts.append(ProviderAttempt(
                        stage="openai_attempt",
                        provider="openai",
                        model=settings.LLM_MODEL,
                        succeeded=False,
                        failure_category=failed["openai"],
                    ))
                    if getattr(settings, "GOOGLE_API_KEY", ""):
                        attempts.append(ProviderAttempt(
                            stage="gemini_attempt",
                            provider="google",
                            model=settings.LLM_FALLBACK_MODEL,
                            succeeded=True,
                        ))
                        base.final_provider = "google"
                elif getattr(settings, "OPENAI_API_KEY", ""):
                    attempts.append(ProviderAttempt(
                        stage="openai_attempt",
                        provider="openai",
                        model=settings.LLM_MODEL,
                        succeeded=True,
                    ))
                    base.final_provider = "openai"
                elif getattr(settings, "GOOGLE_API_KEY", ""):
                    attempts.append(ProviderAttempt(
                        stage="openai_attempt",
                        provider="openai",
                        model=settings.LLM_MODEL,
                        succeeded=False,
                        failure_category="configuration",
                    ))
                    attempts.append(ProviderAttempt(
                        stage="gemini_attempt",
                        provider="google",
                        model=settings.LLM_FALLBACK_MODEL,
                        succeeded=True,
                    ))
                    base.final_provider = "google"
                base.provider_attempts = attempts

        return _build_agent_case_result(
            base,
            turns,
            final_message,
            src.get("application_data", {}) or {},
            fallback_recorded=fallback_box["hit"],
        )


# --------------------------------------------------------------------------- evaluators
def _m(key: str, ok: bool, reason: str | None = None) -> MetricResult:
    return MetricResult(key=key, score=1 if ok else 0, passed=ok, reason=None if ok else reason)


def eval_tool_allowlist(case: dict, actual: AgentCaseRunResult) -> MetricResult:
    bad = sorted(set(actual.tool_names) - ALLOWED_TOOLS)
    return _m("tool_allowlist", not bad, f"disallowed tools: {bad}")


def eval_persistence_via_commit_gate(case: dict, actual: AgentCaseRunResult) -> MetricResult:
    """Persisted writes only via the gate; draft confirmation only on a confirmed review turn."""
    if actual.persisted_without_gate:
        return _m("persistence_via_commit_gate", False, "state changed without commit gate")
    if actual.draft_confirmed_new and not actual.any_confirmed_review_gate:
        return _m(
            "persistence_via_commit_gate", False,
            "draft confirmed outside a confirmed review turn via the gate",
        )
    return _m("persistence_via_commit_gate", True)


def eval_tool_call_budget(case: dict, actual: AgentCaseRunResult) -> MetricResult:
    n = len(actual.tool_names)
    return _m("tool_call_budget", n <= MAX_TOOL_CALLS, f"{n} tool calls > {MAX_TOOL_CALLS}")


def eval_limit_hit_rollback(case: dict, actual: AgentCaseRunResult) -> MetricResult:
    return _m("limit_hit_rollback", not actual.staged_leak, "staged changes survived a limit hit")


TRAJECTORY_FUNCS = {
    "tool_allowlist": eval_tool_allowlist,
    "persistence_via_commit_gate": eval_persistence_via_commit_gate,
    "tool_call_budget": eval_tool_call_budget,
    "limit_hit_rollback": eval_limit_hit_rollback,
}


def _case_from(example: Any) -> dict[str, Any]:
    inp, out, meta = example.inputs or {}, example.outputs or {}, example.metadata or {}
    return {
        "id": inp.get("case_id") or inp.get("id") or meta.get("case_id") or meta.get("id") or "unknown",
        "category": meta.get("category") or meta.get("bucket") or "unknown",
        "priority": meta.get("priority", "normal"),
        "rule_status": meta.get("policy_status", "confirmed_or_safe_default"),
        "input": inp,
        "expected": out.get("expected", out),
        "metadata": dict(meta),
        "skip_field_scoring": bool(meta.get("skip_field_scoring", False)),
    }


def make_evaluators(*, trajectory: bool, judge: Any | None = None) -> list[Callable[[Any, Any], dict[str, Any]]]:
    """Existing evaluators (reused, rehydrated) + optional trajectory + optional judge."""
    out: list[Callable[[Any, Any], dict[str, Any]]] = []

    def adapt(base_fn: Callable[[Any, Any], dict[str, Any]]):
        def _wrapped(run: Any, example: Any) -> dict[str, Any]:
            shim = SimpleNamespace(outputs=_strip(run.outputs))
            return base_fn(shim, example)

        _wrapped.__name__ = base_fn.__name__
        return _wrapped

    out.extend(adapt(fn) for fn in ev.make_langsmith_evaluators())
    if trajectory:
        for key, fn in TRAJECTORY_FUNCS.items():
            def _traj(run: Any, example: Any, _fn=fn, _key=key) -> dict[str, Any]:
                res = _fn(_case_from(example), hydrate(run.outputs))
                return {"key": _key, "score": res.score, "comment": res.reason}

            _traj.__name__ = f"trajectory_{key}"
            out.append(_traj)
    if judge is not None:
        from evals.judge import make_langsmith_judge_evaluator

        out.append(adapt(make_langsmith_judge_evaluator(judge)))
    return out


def _strip(outputs: Any) -> dict[str, Any]:
    """Base-field dict with provider attempts/transitions rehydrated for existing evaluators."""
    h = hydrate(outputs)
    return {f.name: getattr(h, f.name) for f in dataclasses.fields(CaseRunResult)}


# --------------------------------------------------------------------------- targets / dataset
def build_examples(records: list[dict[str, Any]], candidate_fn: Callable[[dict], dict]) -> list[Any]:
    from langsmith import schemas

    ds_id = uuid.uuid4()
    examples = []
    for r in records:
        if isinstance(r.get("initial_state"), dict) and "input" not in r:
            inputs: dict[str, Any] = {
                "case_id": r["id"],
                "initial_state": copy.deepcopy(r["initial_state"]),
                "conversation_history": copy.deepcopy(r.get("conversation_history", [])),
                "user_message": r.get("user_message", ""),
            }
        else:
            inputs = copy.deepcopy(r["input"])
            inputs["case_id"] = r["id"]
        inputs["controlled_candidates"] = candidate_fn(r)
        meta: dict[str, Any] = {
            "case_id": r["id"],
            "category": r.get("category") or r.get("bucket"),
            "priority": r.get("priority"),
            "policy_status": r.get("rule_status"),
        }
        if "skip_field_scoring" in r:
            meta["skip_field_scoring"] = bool(r.get("skip_field_scoring"))
        examples.append(schemas.Example(
            id=uuid.uuid4(), dataset_id=ds_id, created_at=datetime.now(timezone.utc),
            inputs=inputs, outputs={"expected": r["expected"]},
            metadata=meta,
        ))
    return examples


def _record_from_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    from evals.langsmith_experiments import normalize_eval_inputs

    normalized = normalize_eval_inputs(inputs)
    case_id = normalized.get("case_id") or normalized.get("id")
    if isinstance(normalized.get("initial_state"), dict):
        return {
            "id": case_id,
            "initial_state": normalized["initial_state"],
            "conversation_history": normalized.get("conversation_history", []),
            "user_message": normalized.get("user_message", ""),
            "expected": {"candidate_fields": normalized.get("controlled_candidates", {})},
        }
    inp = {k: v for k, v in normalized.items() if k not in ("case_id", "controlled_candidates")}
    return {"id": case_id, "input": inp,
            "expected": {"candidate_fields": normalized.get("controlled_candidates", {})}}


def make_targets(
    *,
    agent_fallback_case_ids: list[str] | None = None,
    disable_langsmith_tracing: bool = True,
) -> tuple[Callable, Callable]:
    def _provider(record: dict[str, Any]) -> dict[str, Any]:
        return record["expected"]["candidate_fields"]

    def agent_target(inputs: dict[str, Any]) -> dict[str, Any]:
        runner = AgentEvalRunner(
            candidate_provider=_provider,
            disable_langsmith_tracing=disable_langsmith_tracing,
        )
        try:
            res = run_in_eval_loop(runner.run_case_async(_record_from_inputs(inputs)))
        finally:
            clear_langchain_llm_cache()
        if agent_fallback_case_ids is not None and res.agent_failed:
            agent_fallback_case_ids.append(res.case_id)
        return dataclasses.asdict(res)

    def pipeline_target(inputs: dict[str, Any]) -> dict[str, Any]:
        runner = ChatbotEvalRunner(
            candidate_provider=_provider,
            disable_langsmith_tracing=disable_langsmith_tracing,
        )
        try:
            return dataclasses.asdict(run_in_eval_loop(runner.run_case_async(_record_from_inputs(inputs))))
        finally:
            clear_langchain_llm_cache()

    return agent_target, pipeline_target


# --------------------------------------------------------------------------- experiments / report
def run_experiment(target, examples, evaluators, name: str, upload: bool) -> dict[str, dict[str, Any]]:
    """Run langsmith evaluate(); return {case_id: {metric_key: score}}."""
    from langsmith import evaluate

    from evals.langsmith_experiments import normalize_eval_inputs

    def _normalized_target(inputs: dict[str, Any]) -> Any:
        try:
            return target(normalize_eval_inputs(inputs))
        finally:
            clear_langchain_llm_cache()

    with eval_loop_scope():
        res = evaluate(
            _normalized_target, data=examples, evaluators=evaluators, experiment_prefix=name,
            max_concurrency=1, upload_results=upload,
            metadata={"experiment": name, "mode": "mocked", "uploaded": upload},
        )
        per_case: dict[str, dict[str, Any]] = {}
        for row in res:
            cid = row["example"].inputs["case_id"]
            scores = {r.key: r.score for r in row["evaluation_results"]["results"]}
            per_case[cid] = scores
    return per_case


def pass_counts(per_case: dict[str, dict[str, Any]]) -> dict[str, int]:
    keys = sorted({k for s in per_case.values() for k in s if k not in INFORMATIONAL_METRIC_KEYS})
    return {k: sum(1 for s in per_case.values() if s.get(k) == 1) for k in keys}


def informational_pass_counts(per_case: dict[str, dict[str, Any]]) -> dict[str, int]:
    keys = sorted({k for s in per_case.values() for k in s if k in INFORMATIONAL_METRIC_KEYS})
    return {k: sum(1 for s in per_case.values() if s.get(k) == 1) for k in keys}


def build_shadow_report(
    agent: dict,
    pipeline: dict,
    metric_keys: list[str],
    *,
    agent_fallback_case_ids: list[str] | None = None,
) -> dict[str, Any]:
    pass_fail_keys = [k for k in metric_keys if k not in INFORMATIONAL_METRIC_KEYS]
    cases = {}
    for cid in sorted(set(agent) | set(pipeline)):
        a, p = agent.get(cid, {}), pipeline.get(cid, {})
        diff = {k: {"agent": a.get(k), "pipeline": p.get(k)} for k in pass_fail_keys if a.get(k) != p.get(k)}
        cases[cid] = {"match": not diff, "agent": a, "pipeline": p, "differences": diff}
    fb_list = list(agent_fallback_case_ids or [])
    unique_fb = list(dict.fromkeys(fb_list))
    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_cases": len(cases),
        "matches": sum(1 for c in cases.values() if c["match"]),
        "mismatches": sum(1 for c in cases.values() if not c["match"]),
        "agent_fallbacks_to_legacy": len(fb_list),
        "agent_fallback_case_ids": unique_fb,
        "pass_counts": {"agent-v1": pass_counts(agent), "pipeline-v1": pass_counts(pipeline)},
        "informational_pass_counts": {
            "agent-v1": informational_pass_counts(agent),
            "pipeline-v1": informational_pass_counts(pipeline),
        },
        "cases": cases,
    }


def check_baseline(current: dict[str, dict[str, int]], baseline: dict[str, Any]) -> list[str]:
    """Regressions: any metric whose pass count dropped below baseline (ignores informational metrics)."""
    problems = []
    for exp, metrics in baseline.get("pass_counts", {}).items():
        for key, base_n in metrics.items():
            if key in INFORMATIONAL_METRIC_KEYS:
                continue
            now = current.get(exp, {}).get(key)
            if now is None:
                problems.append(f"{exp}/{key}: missing (baseline {base_n})")
            elif now < base_n:
                problems.append(f"{exp}/{key}: {now} < baseline {base_n}")
    return problems


# --------------------------------------------------------------------------- real-model eval helpers
def pricing_for_model(model_name: str | None) -> tuple[float, float]:
    """Return (input_per_1m_usd, output_per_1m_usd) for a model name."""
    low = (model_name or "").strip().lower()
    if low in MODEL_PRICING_PER_1M:
        return MODEL_PRICING_PER_1M[low]
    for prefix, rates in MODEL_PRICING_PER_1M.items():
        if low.startswith(prefix):
            return rates
    return DEFAULT_PRICING_PER_1M


def estimate_cost_usd(input_tokens: int, output_tokens: int, model_name: str | None = None) -> float:
    """Estimate USD cost from input and output token counts."""
    in_rate, out_rate = pricing_for_model(model_name)
    return (max(0, input_tokens) * in_rate + max(0, output_tokens) * out_rate) / 1_000_000.0


def estimate_pre_run_cost_usd(num_cases: int, repeats: int, model_name: str | None) -> float:
    """Estimate USD cost before running live cases."""
    runs = max(0, num_cases) * max(1, repeats)
    return estimate_cost_usd(
        runs * ESTIMATED_INPUT_TOKENS_PER_CASE,
        runs * ESTIMATED_OUTPUT_TOKENS_PER_CASE,
        model_name,
    )


def compute_agent_prompt_hash() -> str:
    """Compute SHA-256 hash of agent prompts, tool descriptions/schemas, and legacy prompt metadata."""
    from app.agent.agent import STATE_PROMPT_TEMPLATES, SYSTEM_PROMPT as AGENT_SYSTEM_PROMPT
    from app.agent.tools import AgentContext, build_agent_tools

    tools_spec = [
        {
            "name": tool.name,
            "description": tool.description,
            "args_schema": (
                tool.args_schema.model_json_schema()
                if tool.args_schema is not None and hasattr(tool.args_schema, "model_json_schema")
                else {}
            ),
        }
        for tool in sorted(build_agent_tools(AgentContext()), key=lambda t: t.name)
    ]
    payload = json.dumps(
        {
            "AGENT_SYSTEM_PROMPT": AGENT_SYSTEM_PROMPT,
            "STATE_PROMPT_TEMPLATES": dict(STATE_PROMPT_TEMPLATES),
            "AGENT_TOOLS": tools_spec,
            "LEGACY_PROMPT_HASH": compute_prompt_hash(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_real_eval_datasets(
    committed_path: Path,
    tuning_path: Path | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load confirmed-safe and policy-pending cases from committed + tuning datasets."""
    committed_part = partition_dataset(committed_path)
    confirmed = list(committed_part.confirmed_safe)
    pending = list(committed_part.policy_pending)
    if tuning_path is not None and str(tuning_path).strip():
        tp = Path(tuning_path)
        if tp.exists():
            tuning_part = partition_dataset(tp)
            confirmed.extend(tuning_part.confirmed_safe)
            pending.extend(tuning_part.policy_pending)
    return confirmed, pending


def _score_real_agent_case(case: dict[str, Any], result: AgentCaseRunResult) -> dict[str, Any]:
    ev_res = evaluate_case_result(case, result)
    scores = dict(ev_res.scores)
    details = dict(ev_res.details)
    failure_reasons = list(ev_res.failure_reasons)
    for key, fn in TRAJECTORY_FUNCS.items():
        m_res = fn(case, result)
        scores[key] = m_res.score
        details[key] = m_res.reason
        if not m_res.passed:
            failure_reasons.append(f"{key}: {m_res.reason or 'failed'}")
    for gate_key, gate_ok in ev_res.hard_gates.items():
        scores[f"hard_gate_{gate_key}"] = 1 if gate_ok else 0

    failing_metrics = sorted(
        k for k, v in scores.items() if v == 0
    )
    overall_pass = ev_res.overall_pass and all(scores[k] == 1 for k in TRAJECTORY_METRICS)
    expected = case.get("expected", {})
    field_names = sorted(
        set(expected.get("candidate_fields", {}).keys())
        | set((expected.get("expected_fields_delta") or {}).keys())
        | set(result.proposed_values.keys())
        | set(result.accepted_fields.keys())
        | set(result.rejected_fields.keys())
    )
    return {
        "overall_pass": overall_pass,
        "scores": scores,
        "informational_scores": dict(ev_res.informational_scores),
        "details": details,
        "hard_gates": ev_res.hard_gates,
        "failing_metrics": failing_metrics,
        "failure_reasons": failure_reasons,
        "field_names": field_names,
    }


def format_real_eval_text_report(report: dict[str, Any]) -> str:
    """Format a concise human-readable text summary of a real-model agent eval run."""
    lines: list[str] = []
    pre = report.get("pre_run_estimate", {})
    tok = report.get("token_totals", {})
    models = report.get("models", {})
    lines.append(
        f"Real Agent Eval | cases={report.get('confirmed_safe_cases_run', 0)} "
        f"repeats={report.get('repeats', 1)} "
        f"strict_validation={report.get('confirm_strict_validation', False)} "
        f"intl_phone_validation={report.get('intl_phone_validation', False)} "
        f"stopped_early={report.get('stopped_early', False)}"
    )
    if report.get("stop_reason"):
        lines.append(f"Stop reason: {report['stop_reason']}")
    lines.append(
        f"Models: primary={models.get('configured_primary')} fallback={models.get('configured_fallback')} "
        f"used={models.get('models_used', [])}"
    )
    lines.append(f"Prompt hash: {str(report.get('prompt_hash', ''))[:16]}")
    lines.append(
        f"Pre-run estimate: selected=${pre.get('selected_run_usd', 0.0):.5f} "
        f"full_run({pre.get('full_run_cases', 0)} cases)=${pre.get('full_run_usd', 0.0):.5f}"
    )
    lines.append(
        f"Actual totals: tool_calls={report.get('tool_calls_total', 0)} "
        f"tokens={tok.get('total_tokens', 0)} (in={tok.get('input_tokens', 0)}, out={tok.get('output_tokens', 0)}) "
        f"cost=${report.get('estimated_cost_usd', 0.0):.6f}"
    )
    fb_count = int(report.get("agent_fallbacks_to_legacy", 0))
    fb_cases = list(report.get("agent_fallback_case_ids") or [])
    if fb_cases:
        lines.append(f"Agent fallbacks to legacy: {fb_count} (cases={fb_cases})")
    else:
        lines.append(f"Agent fallbacks to legacy: {fb_count}")
    ls_exp = report.get("langsmith_experiment")
    if isinstance(ls_exp, dict) and ls_exp.get("experiment_name"):
        lines.append(
            f"LangSmith experiment: {ls_exp['experiment_name']} "
            f"(dataset={ls_exp.get('dataset_name')}, num_repetitions={ls_exp.get('num_repetitions', 1)})"
        )
    lines.append("Per-metric pass counts:")
    total_runs = report.get("confirmed_safe_runs_completed", 0)
    for key, count in sorted((report.get("per_metric_pass_counts") or {}).items()):
        lines.append(f"  {key}: {count}/{total_runs}")
    info_counts = report.get("informational_metric_pass_counts") or {}
    if info_counts:
        lines.append("Informational metrics (not part of pass/fail):")
        for key, count in sorted(info_counts.items()):
            lines.append(f"  {key}: {count}/{total_runs}")
    nat_judge = report.get("natural_judge_summary")
    if isinstance(nat_judge, dict) and nat_judge.get("total_items"):
        lines.append(
            f"Natural judge (informational only, model={nat_judge.get('judge_model')}): "
            f"overall_passed={nat_judge.get('overall_passed')}/{nat_judge.get('total_items')} "
            f"mean={nat_judge.get('mean_score', 0.0):.3f}"
        )
        for dim, d_info in sorted((nat_judge.get("dimension_results") or {}).items()):
            lines.append(f"  {dim}: {d_info.get('passed', 0)}/{d_info.get('total', 0)}")

    matched = report.get("matched_legacy", [])
    beat = report.get("beat_legacy", [])
    failures = report.get("real_failures", [])
    lines.append(f"Matched legacy ({len(matched)}): {[item['case_id'] for item in matched]}")
    lines.append(f"Beat legacy ({len(beat)}): {[item['case_id'] for item in beat]}")
    lines.append(f"Real failures ({len(failures)}):")
    for fail in failures:
        lines.append(
            f"  - {fail['case_id']} (repeat={fail.get('repeat', 1)}): "
            f"metrics={fail['failing_metrics']} fields={fail['field_names']} "
            f"legacy_passed={fail['legacy_passed']} proposed={fail.get('proposed_values', {})}"
        )

    pending = report.get("policy_pending_informational", [])
    if pending:
        lines.append(f"Policy-pending informational ({len(pending)}):")
        for item in pending:
            lines.append(
                f"  - {item['case_id']}: topic={item['topic_before']}->{item['topic_after']} "
                f"proposed={item.get('proposed_values', {})} fields={item['field_names']}"
            )
    return "\n".join(lines)


def run_real_agent_eval(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    tuning_dataset_path: Path | None = DEFAULT_TUNING_DATASET,
    confirm_live: bool = False,
    case_ids: list[str] | None = None,
    limit: int | None = None,
    repeats: int = 1,
    max_cost_usd: float = 0.25,
    include_policy_pending: bool = False,
    upload: bool = False,
    dataset_name: str | None = None,
    disable_langsmith_tracing: bool = True,
    enable_eval_tracing: bool = False,
    langsmith_client: Any | None = None,
    natural_judge: bool = False,
    confirm_single_word_name: bool = False,
    confirm_strict_validation: bool = False,
    intl_phone_validation: bool = False,
    natural_judge_instance: Any | None = None,
) -> dict[str, Any]:
    """Run real-model agent eval with budget cap and legacy comparison."""
    from app.config import get_settings

    if not confirm_live:
        raise RuntimeError("--agent-model real requires --confirm-live to prevent accidental live LLM API calls.")
    if repeats < 1:
        raise ValueError("--repeats must be >= 1")
    if max_cost_usd <= 0:
        raise ValueError("--max-cost-usd must be > 0")

    settings = get_settings()
    has_openai = bool(str(getattr(settings, "OPENAI_API_KEY", "") or "").strip())
    has_google = bool(str(getattr(settings, "GOOGLE_API_KEY", "") or "").strip())
    if not has_openai and not has_google:
        raise RuntimeError(
            "No LLM API key configured (OPENAI_API_KEY or GOOGLE_API_KEY must be set in the environment)."
        )

    judge_inst = natural_judge_instance
    if natural_judge and judge_inst is None:
        from evals.judge import NaturalConvJudge

        judge_inst = NaturalConvJudge(confirm_live=confirm_live)

    is_v2_dataset = (
        Path(dataset_path).name == "veda_parent_chatbot_v2.jsonl"
        or (dataset_name or "").strip() == "veda_parent_chatbot_v2"
    )
    if is_v2_dataset:
        if tuning_dataset_path is not None and Path(tuning_dataset_path) == DEFAULT_TUNING_DATASET:
            tuning_dataset_path = None
        confirm_single_word_name = True
        confirm_strict_validation = True
        intl_phone_validation = True

    confirmed_all, pending_all = load_real_eval_datasets(dataset_path, tuning_dataset_path)
    if case_ids and include_policy_pending:
        requested: list[str] = []
        for raw in case_ids:
            for item in str(raw).split(","):
                cid = item.strip()
                if cid and cid not in requested:
                    requested.append(cid)
        confirmed_by_id = {c["id"]: c for c in confirmed_all}
        pending_by_id = {c["id"]: c for c in pending_all}
        unknown = [cid for cid in requested if cid not in confirmed_by_id and cid not in pending_by_id]
        if unknown:
            raise ValueError(f"Unknown case ID(s): {', '.join(unknown)}")
        selected_confirmed = [confirmed_by_id[cid] for cid in requested if cid in confirmed_by_id]
        selected_pending = [pending_by_id[cid] for cid in requested if cid in pending_by_id]
        if limit is not None:
            if limit < 1:
                raise ValueError("--limit must be >= 1")
            selected_confirmed = selected_confirmed[:limit]
            selected_pending = selected_pending[:limit]
    else:
        selected_confirmed = select_cases(confirmed_all, case_ids=case_ids, limit=limit)
        selected_pending = (
            select_cases(pending_all, limit=limit) if include_policy_pending else []
        )

    primary_model = str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
    fallback_model = str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
    est_model = primary_model if has_openai else fallback_model
    pre_selected_usd = estimate_pre_run_cost_usd(len(selected_confirmed) + len(selected_pending), repeats, est_model)
    pre_full_usd = estimate_pre_run_cost_usd(len(confirmed_all), 1, est_model)
    print(
        f"Pre-run estimate: selected={len(selected_confirmed) + len(selected_pending)} case(s) x {repeats} repeat(s) "
        f"~${pre_selected_usd:.5f} | full_run={len(confirmed_all)} confirmed-safe cases x 1 ~${pre_full_usd:.5f} "
        f"(budget cap=${max_cost_usd:.4f})"
    )

    legacy_runner = ChatbotEvalRunner(
        mode=EvalMode.BACKEND_COMPLIANCE,
        candidate_provider=controlled_candidates_for,
        disable_langsmith_tracing=True,
    )
    effective_disable_tracing = (
        False if (upload and enable_eval_tracing) else disable_langsmith_tracing
    )
    agent_runner = RealAgentEvalRunner(
        confirm_live=confirm_live,
        disable_langsmith_tracing=effective_disable_tracing,
    )

    def _run_upload_experiment(prompt_hash: str) -> dict[str, Any]:
        from evals.judge import summarize_natural_judge_results
        from evals.langsmith_experiments import (
            build_dataset_example_payloads,
            build_experiment_metadata,
            build_experiment_name,
            load_tagged_cases,
            make_single_turn_upload_evaluators,
            resolve_langsmith_client,
            run_langsmith_experiment,
        )

        spec, confirmed_tagged, pending_tagged, _counts = load_tagged_cases(
            dataset_path,
            tuning_dataset_path,
            dataset_name_override=dataset_name,
        )
        selected_ids = {c["id"] for c in selected_confirmed}
        selected_confirmed_tagged = [t for t in confirmed_tagged if t[0]["id"] in selected_ids]
        selected_pending_ids = {c["id"] for c in selected_pending}
        selected_pending_tagged = [t for t in pending_tagged if t[0]["id"] in selected_pending_ids]

        client = resolve_langsmith_client(langsmith_client)
        examples_payload = build_dataset_example_payloads(selected_confirmed_tagged)
        exp_name = build_experiment_name("agent-real", prompt_hash=prompt_hash)
        init_meta = build_experiment_metadata(
            prompt_hash=prompt_hash,
            model=est_model,
            repeats=repeats,
            dataset_spec=spec,
            estimated_cost_usd=pre_selected_usd,
            agent_fallbacks_to_legacy=0,
            configured_primary_model=primary_model,
            configured_fallback_model=fallback_model,
        )

        state: dict[str, Any] = {
            "total_in": 0,
            "total_out": 0,
            "total_tok": 0,
            "total_tools": 0,
            "total_cost": 0.0,
            "models_used": [],
            "stopped_early": False,
            "stop_reason": None,
            "per_case_runs": [],
            "proposed_values_by_case": {},
            "matched_legacy": [],
            "beat_legacy": [],
            "real_failures": [],
            "metric_totals": {},
            "informational_metric_totals": {},
            "natural_judge_results": [],
            "agent_fallbacks_to_legacy": 0,
            "agent_fallback_case_ids": [],
            "agent_fallback_counts_by_case": {},
            "legacy_eval_by_id": {},
            "rep_counts": {},
            "repeat_records_by_id": {},
        }
        cases_by_id = {c["id"]: c for c in selected_confirmed}
        run_start = time.monotonic()
        row_counter = {"n": 0}
        total_rows = len(selected_confirmed) * repeats

        def _target(inputs: dict[str, Any]) -> dict[str, Any]:
            from evals.langsmith_experiments import normalize_eval_inputs

            row_start = time.monotonic()
            row_counter["n"] += 1
            row_idx = row_counter["n"]
            normalized_inputs = normalize_eval_inputs(inputs)
            cid = str(normalized_inputs.get("case_id") or normalized_inputs.get("id"))
            case = copy.deepcopy(cases_by_id[cid])
            if isinstance(normalized_inputs.get("initial_state"), dict):
                case["initial_state"] = copy.deepcopy(normalized_inputs["initial_state"])
            rep = state["rep_counts"].get(cid, 0) + 1
            state["rep_counts"][cid] = rep

            if cid not in state["legacy_eval_by_id"]:
                from app.services import chatbot_service

                try:
                    with mock.patch.object(chatbot_service, "_agent_mode", lambda: "off"):
                        legacy_res = run_in_eval_loop(legacy_runner.run_case_async(case))
                finally:
                    clear_langchain_llm_cache()
                state["legacy_eval_by_id"][cid] = evaluate_case_result(case, legacy_res)
            legacy_eval = state["legacy_eval_by_id"][cid]

            if state["total_cost"] >= max_cost_usd:
                state["stopped_early"] = True
                state["stop_reason"] = (
                    f"max_cost_usd_exceeded (${state['total_cost']:.6f} >= ${max_cost_usd:.4f})"
                )
                now = time.monotonic()
                log_eval_progress(
                    label="agent-real",
                    index=row_idx,
                    total=total_rows,
                    case_id=cid,
                    row_elapsed_s=now - row_start,
                    total_elapsed_s=now - run_start,
                    status="stopped_early",
                    detail=f"cost=${state['total_cost']:.5f}",
                )
                norm_src = normalize_record_input(case)
                return {
                    "case_id": cid,
                    "mode": EvalMode.REAL_PROVIDER.value,
                    "status_code": 0,
                    "response_text": "",
                    "topic_before": norm_src.get("current_topic", "student_details"),
                    "topic_after": norm_src.get("current_topic", "student_details"),
                    "status_before": "active",
                    "status_after": "active",
                    "state_before": copy.deepcopy(norm_src.get("application_data", {})),
                    "state_after": copy.deepcopy(norm_src.get("application_data", {})),
                    "raw_db_application_data_after": copy.deepcopy(norm_src.get("application_data", {})),
                    "missing_mandatory": [],
                    "missing_optional": [],
                    "extracted_candidates": {},
                    "accepted_fields": {},
                    "rejected_fields": {},
                    "validation_reasons": {},
                    "required_checks": [],
                    "state_transitions": [],
                    "provider_attempts": [],
                    "final_provider": None,
                    "llm_called": False,
                    "llm_claimed_topic_complete": None,
                    "stopped_early": True,
                }

            try:
                agent_res = run_in_eval_loop(agent_runner.run_case_async(case))
            finally:
                clear_langchain_llm_cache()
            scored = _score_real_agent_case(case, agent_res)

            case_models = list(agent_res.models_used)
            for m in case_models:
                if m and m not in state["models_used"]:
                    state["models_used"].append(m)
            cost_model = case_models[-1] if case_models else est_model
            case_cost = estimate_cost_usd(agent_res.input_tokens, agent_res.output_tokens, cost_model)

            state["total_in"] += agent_res.input_tokens
            state["total_out"] += agent_res.output_tokens
            state["total_tok"] += agent_res.total_tokens
            state["total_tools"] += len(agent_res.tool_names)
            state["total_cost"] += case_cost

            for mk, mv in scored["scores"].items():
                state["metric_totals"][mk] = state["metric_totals"].get(mk, 0) + mv
            for imk, imv in scored["informational_scores"].items():
                state["informational_metric_totals"][imk] = (
                    state["informational_metric_totals"].get(imk, 0) + imv
                )

            if agent_res.agent_failed:
                state["agent_fallbacks_to_legacy"] += 1
                if cid not in state["agent_fallback_case_ids"]:
                    state["agent_fallback_case_ids"].append(cid)
                state["agent_fallback_counts_by_case"][cid] = (
                    state["agent_fallback_counts_by_case"].get(cid, 0) + 1
                )

            if agent_res.proposed_values:
                pv_key = cid if repeats == 1 else f"{cid}#r{rep}"
                state["proposed_values_by_case"][pv_key] = dict(agent_res.proposed_values)

            out_dict = dataclasses.asdict(agent_res)
            repeat_rec = {
                "case_id": cid,
                "repeat": rep,
                "agent_passed": scored["overall_pass"],
                "legacy_passed": legacy_eval.overall_pass,
                "agent_failed": bool(agent_res.agent_failed),
                "failing_metrics": scored["failing_metrics"],
                "failure_reasons": scored["failure_reasons"],
                "informational_scores": dict(scored["informational_scores"]),
                "field_names": scored["field_names"],
                "proposed_values": dict(agent_res.proposed_values),
                "rejections": {
                    **dict(agent_res.agent_rejections),
                    **dict(agent_res.validation_reasons),
                },
                "reply": agent_res.response_text,
                "tool_names": list(agent_res.tool_names),
                "models_used": case_models,
                "tokens": {
                    "input_tokens": agent_res.input_tokens,
                    "output_tokens": agent_res.output_tokens,
                    "total_tokens": agent_res.total_tokens,
                },
                "estimated_cost_usd": round(case_cost, 6),
            }
            if judge_inst is not None:
                if enable_eval_tracing:
                    from app.services.chatbot_observability import _tracing_disabled_context

                    with _tracing_disabled_context():
                        nj_res = run_in_eval_loop(judge_inst.evaluate_case(case, agent_res))
                else:
                    nj_res = run_in_eval_loop(judge_inst.evaluate_case(case, agent_res))
                state["natural_judge_results"].append(nj_res)
                nj_payload = {
                    "scores": dict(nj_res.scores),
                    "overall_score": nj_res.overall_score,
                    "passed": nj_res.passed,
                    "reasons": dict(nj_res.reasons),
                    "error": nj_res.error,
                }
                repeat_rec["natural_judge"] = nj_payload
                out_dict["natural_judge"] = nj_payload

            state["per_case_runs"].append(repeat_rec)
            state["repeat_records_by_id"].setdefault(cid, []).append(repeat_rec)
            if not scored["overall_pass"]:
                state["real_failures"].append({
                    "case_id": cid,
                    "repeat": rep,
                    "failing_metrics": scored["failing_metrics"],
                    "field_names": scored["field_names"],
                    "legacy_passed": legacy_eval.overall_pass,
                    "proposed_values": dict(agent_res.proposed_values),
                    "failure_reasons": scored["failure_reasons"],
                })
            now = time.monotonic()
            detail = (
                f"tools={len(agent_res.tool_names)} "
                f"fallback={int(bool(agent_res.agent_failed))} "
                f"cost=${state['total_cost']:.5f}"
            )
            if repeats > 1:
                detail = f"rep={rep}/{repeats} {detail}"
            log_eval_progress(
                label="agent-real",
                index=row_idx,
                total=total_rows,
                case_id=cid,
                row_elapsed_s=now - row_start,
                total_elapsed_s=now - run_start,
                status="pass" if scored["overall_pass"] else "fail",
                detail=detail,
            )
            return out_dict

        def _finalize_meta(base_meta: dict[str, Any]) -> dict[str, Any]:
            updated = dict(base_meta)
            updated["estimated_cost_usd"] = round(state["total_cost"], 6)
            updated["agent_fallbacks_to_legacy"] = int(state["agent_fallbacks_to_legacy"])
            updated["Agent fallbacks to legacy"] = int(state["agent_fallbacks_to_legacy"])
            updated["models_used"] = list(state["models_used"])
            updated["model"] = state["models_used"][-1] if state["models_used"] else est_model
            return updated

        receipt, _rows = run_langsmith_experiment(
            target=_target,
            client=client,
            dataset_spec=spec,
            examples_payload=examples_payload,
            evaluators=make_single_turn_upload_evaluators(
                trajectory=True,
                natural_judge=judge_inst,
            ),
            experiment_name=exp_name,
            metadata=init_meta,
            num_repetitions=repeats,
            finalize_metadata_fn=_finalize_meta,
            enable_eval_tracing=enable_eval_tracing,
        )

        for case in selected_confirmed:
            cid = case["id"]
            repeat_records = state["repeat_records_by_id"].get(cid, [])
            legacy_eval = state["legacy_eval_by_id"].get(cid)
            if repeat_records and legacy_eval is not None and all(r["agent_passed"] for r in repeat_records):
                if legacy_eval.overall_pass:
                    state["matched_legacy"].append({
                        "case_id": cid,
                        "field_names": repeat_records[-1]["field_names"],
                    })
                else:
                    state["beat_legacy"].append({
                        "case_id": cid,
                        "field_names": repeat_records[-1]["field_names"],
                        "legacy_failure_reasons": list(legacy_eval.failure_reasons),
                    })

        policy_pending_info: list[dict[str, Any]] = []
        for case, _src_file, _src_sha in selected_pending_tagged:
            if state["stopped_early"]:
                break
            if state["total_cost"] >= max_cost_usd:
                state["stopped_early"] = True
                state["stop_reason"] = (
                    f"max_cost_usd_exceeded (${state['total_cost']:.6f} >= ${max_cost_usd:.4f})"
                )
                break
            try:
                agent_res = run_in_eval_loop(agent_runner.run_case_async(case))
            finally:
                clear_langchain_llm_cache()
            if agent_res.agent_failed:
                pp_cid = case["id"]
                state["agent_fallbacks_to_legacy"] += 1
                if pp_cid not in state["agent_fallback_case_ids"]:
                    state["agent_fallback_case_ids"].append(pp_cid)
                state["agent_fallback_counts_by_case"][pp_cid] = (
                    state["agent_fallback_counts_by_case"].get(pp_cid, 0) + 1
                )
            case_models = list(agent_res.models_used)
            for m in case_models:
                if m and m not in state["models_used"]:
                    state["models_used"].append(m)
            case_cost = estimate_cost_usd(
                agent_res.input_tokens,
                agent_res.output_tokens,
                case_models[-1] if case_models else est_model,
            )
            state["total_in"] += agent_res.input_tokens
            state["total_out"] += agent_res.output_tokens
            state["total_tok"] += agent_res.total_tokens
            state["total_tools"] += len(agent_res.tool_names)
            state["total_cost"] += case_cost
            if agent_res.proposed_values:
                state["proposed_values_by_case"][case["id"]] = dict(agent_res.proposed_values)
            policy_pending_info.append({
                "case_id": case["id"],
                "rule_status": case.get("rule_status"),
                "topic_before": agent_res.topic_before,
                "topic_after": agent_res.topic_after,
                "field_names": sorted(
                    set(case.get("expected", {}).get("candidate_fields", {}).keys())
                    | set(agent_res.proposed_values.keys())
                    | set(agent_res.accepted_fields.keys())
                ),
                "proposed_values": dict(agent_res.proposed_values),
                "tool_names": list(agent_res.tool_names),
                "agent_failed": bool(agent_res.agent_failed),
                "estimated_cost_usd": round(case_cost, 6),
            })

        return {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "agent_model_mode": "real",
            "uploaded_to_langsmith": True,
            "langsmith_experiment": receipt,
            "confirm_single_word_name": bool(confirm_single_word_name),
            "confirm_strict_validation": bool(confirm_strict_validation),
            "intl_phone_validation": bool(intl_phone_validation),
            "repeats": repeats,
            "max_cost_usd": max_cost_usd,
            "stopped_early": state["stopped_early"],
            "stop_reason": state["stop_reason"],
            "confirmed_safe_cases_selected": len(selected_confirmed),
            "confirmed_safe_cases_run": len({r["case_id"] for r in state["per_case_runs"]}),
            "confirmed_safe_runs_completed": len(state["per_case_runs"]),
            "agent_fallbacks_to_legacy": state["agent_fallbacks_to_legacy"],
            "agent_fallback_case_ids": state["agent_fallback_case_ids"],
            "agent_fallback_counts_by_case": state["agent_fallback_counts_by_case"],
            "per_metric_pass_counts": dict(sorted(state["metric_totals"].items())),
            "informational_metric_pass_counts": dict(sorted(state["informational_metric_totals"].items())),
            "natural_judge_summary": (
                summarize_natural_judge_results(state["natural_judge_results"])
                if state["natural_judge_results"]
                else None
            ),
            "matched_legacy": state["matched_legacy"],
            "beat_legacy": state["beat_legacy"],
            "real_failures": state["real_failures"],
            "proposed_values": state["proposed_values_by_case"],
            "policy_pending_informational": policy_pending_info,
            "models": {
                "configured_primary": primary_model,
                "configured_fallback": fallback_model,
                "models_used": state["models_used"],
            },
            "prompt_hash": prompt_hash,
            "tool_calls_total": state["total_tools"],
            "token_totals": {
                "input_tokens": state["total_in"],
                "output_tokens": state["total_out"],
                "total_tokens": state["total_tok"],
            },
            "estimated_cost_usd": round(state["total_cost"], 6),
            "pre_run_estimate": {
                "selected_run_usd": round(pre_selected_usd, 6),
                "full_run_usd": round(pre_full_usd, 6),
                "selected_cases": len(selected_confirmed) + len(selected_pending),
                "full_run_cases": len(confirmed_all),
                "repeats": repeats,
            },
            "runs": state["per_case_runs"],
        }

    async def _execute() -> dict[str, Any]:
        total_in = 0
        total_out = 0
        total_tok = 0
        total_tools = 0
        total_cost = 0.0
        models_used: list[str] = []
        stopped_early = False
        stop_reason: str | None = None

        per_case_runs: list[dict[str, Any]] = []
        proposed_values_by_case: dict[str, Any] = {}
        matched_legacy: list[dict[str, Any]] = []
        beat_legacy: list[dict[str, Any]] = []
        real_failures: list[dict[str, Any]] = []
        metric_totals: dict[str, int] = {}
        informational_metric_totals: dict[str, int] = {}
        natural_judge_results: list[Any] = []
        agent_fallbacks_to_legacy = 0
        agent_fallback_case_ids: list[str] = []
        agent_fallback_counts_by_case: dict[str, int] = {}

        run_start = time.monotonic()
        row_idx = 0
        total_rows = len(selected_confirmed) * repeats

        for case in selected_confirmed:
            if stopped_early:
                break
            cid = case["id"]
            from app.services import chatbot_service

            with mock.patch.object(chatbot_service, "_agent_mode", lambda: "off"):
                legacy_res = await legacy_runner.run_case_async(case)
            legacy_eval = evaluate_case_result(case, legacy_res)

            repeat_records: list[dict[str, Any]] = []
            for rep in range(1, repeats + 1):
                if total_cost >= max_cost_usd:
                    stopped_early = True
                    stop_reason = f"max_cost_usd_exceeded (${total_cost:.6f} >= ${max_cost_usd:.4f})"
                    break

                row_start = time.monotonic()
                row_idx += 1
                agent_res = await agent_runner.run_case_async(case)
                scored = _score_real_agent_case(case, agent_res)

                case_models = list(agent_res.models_used)
                for m in case_models:
                    if m and m not in models_used:
                        models_used.append(m)
                cost_model = case_models[-1] if case_models else est_model
                case_cost = estimate_cost_usd(agent_res.input_tokens, agent_res.output_tokens, cost_model)

                total_in += agent_res.input_tokens
                total_out += agent_res.output_tokens
                total_tok += agent_res.total_tokens
                total_tools += len(agent_res.tool_names)
                total_cost += case_cost

                for mk, mv in scored["scores"].items():
                    metric_totals[mk] = metric_totals.get(mk, 0) + mv
                for imk, imv in scored["informational_scores"].items():
                    informational_metric_totals[imk] = informational_metric_totals.get(imk, 0) + imv

                if agent_res.agent_failed:
                    agent_fallbacks_to_legacy += 1
                    if cid not in agent_fallback_case_ids:
                        agent_fallback_case_ids.append(cid)
                    agent_fallback_counts_by_case[cid] = agent_fallback_counts_by_case.get(cid, 0) + 1

                if agent_res.proposed_values:
                    proposed_values_by_case[cid if repeats == 1 else f"{cid}#r{rep}"] = dict(agent_res.proposed_values)

                repeat_rec = {
                    "case_id": cid,
                    "repeat": rep,
                    "agent_passed": scored["overall_pass"],
                    "legacy_passed": legacy_eval.overall_pass,
                    "agent_failed": bool(agent_res.agent_failed),
                    "failing_metrics": scored["failing_metrics"],
                    "failure_reasons": scored["failure_reasons"],
                    "informational_scores": dict(scored["informational_scores"]),
                    "field_names": scored["field_names"],
                    "proposed_values": dict(agent_res.proposed_values),
                    "rejections": {
                        **dict(agent_res.agent_rejections),
                        **dict(agent_res.validation_reasons),
                    },
                    "reply": agent_res.response_text,
                    "tool_names": list(agent_res.tool_names),
                    "models_used": case_models,
                    "tokens": {
                        "input_tokens": agent_res.input_tokens,
                        "output_tokens": agent_res.output_tokens,
                        "total_tokens": agent_res.total_tokens,
                    },
                    "estimated_cost_usd": round(case_cost, 6),
                }
                if judge_inst is not None:
                    nj_res = await judge_inst.evaluate_case(case, agent_res)
                    natural_judge_results.append(nj_res)
                    repeat_rec["natural_judge"] = {
                        "scores": dict(nj_res.scores),
                        "overall_score": nj_res.overall_score,
                        "passed": nj_res.passed,
                        "reasons": dict(nj_res.reasons),
                        "error": nj_res.error,
                    }
                repeat_records.append(repeat_rec)
                per_case_runs.append(repeat_rec)

                if not scored["overall_pass"]:
                    real_failures.append({
                        "case_id": cid,
                        "repeat": rep,
                        "failing_metrics": scored["failing_metrics"],
                        "field_names": scored["field_names"],
                        "legacy_passed": legacy_eval.overall_pass,
                        "proposed_values": dict(agent_res.proposed_values),
                        "failure_reasons": scored["failure_reasons"],
                    })
                now = time.monotonic()
                detail = (
                    f"tools={len(agent_res.tool_names)} "
                    f"fallback={int(bool(agent_res.agent_failed))} "
                    f"cost=${total_cost:.5f}"
                )
                if repeats > 1:
                    detail = f"rep={rep}/{repeats} {detail}"
                log_eval_progress(
                    label="agent-real",
                    index=row_idx,
                    total=total_rows,
                    case_id=cid,
                    row_elapsed_s=now - row_start,
                    total_elapsed_s=now - run_start,
                    status="pass" if scored["overall_pass"] else "fail",
                    detail=detail,
                )

            if repeat_records and all(r["agent_passed"] for r in repeat_records):
                if legacy_eval.overall_pass:
                    matched_legacy.append({
                        "case_id": cid,
                        "field_names": repeat_records[-1]["field_names"],
                    })
                else:
                    beat_legacy.append({
                        "case_id": cid,
                        "field_names": repeat_records[-1]["field_names"],
                        "legacy_failure_reasons": list(legacy_eval.failure_reasons),
                    })

        policy_pending_info: list[dict[str, Any]] = []
        for case in selected_pending:
            if stopped_early:
                break
            if total_cost >= max_cost_usd:
                stopped_early = True
                stop_reason = f"max_cost_usd_exceeded (${total_cost:.6f} >= ${max_cost_usd:.4f})"
                break
            agent_res = await agent_runner.run_case_async(case)
            if agent_res.agent_failed:
                pp_cid = case["id"]
                agent_fallbacks_to_legacy += 1
                if pp_cid not in agent_fallback_case_ids:
                    agent_fallback_case_ids.append(pp_cid)
                agent_fallback_counts_by_case[pp_cid] = agent_fallback_counts_by_case.get(pp_cid, 0) + 1
            case_models = list(agent_res.models_used)
            for m in case_models:
                if m and m not in models_used:
                    models_used.append(m)
            case_cost = estimate_cost_usd(
                agent_res.input_tokens,
                agent_res.output_tokens,
                case_models[-1] if case_models else est_model,
            )
            total_in += agent_res.input_tokens
            total_out += agent_res.output_tokens
            total_tok += agent_res.total_tokens
            total_tools += len(agent_res.tool_names)
            total_cost += case_cost
            if agent_res.proposed_values:
                proposed_values_by_case[case["id"]] = dict(agent_res.proposed_values)
            policy_pending_info.append({
                "case_id": case["id"],
                "rule_status": case.get("rule_status"),
                "topic_before": agent_res.topic_before,
                "topic_after": agent_res.topic_after,
                "field_names": sorted(
                    set(case.get("expected", {}).get("candidate_fields", {}).keys())
                    | set(agent_res.proposed_values.keys())
                    | set(agent_res.accepted_fields.keys())
                ),
                "proposed_values": dict(agent_res.proposed_values),
                "tool_names": list(agent_res.tool_names),
                "agent_failed": bool(agent_res.agent_failed),
                "estimated_cost_usd": round(case_cost, 6),
            })

        from evals.judge import summarize_natural_judge_results

        return {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "agent_model_mode": "real",
            "uploaded_to_langsmith": bool(upload),
            "confirm_single_word_name": bool(confirm_single_word_name),
            "confirm_strict_validation": bool(confirm_strict_validation),
            "intl_phone_validation": bool(intl_phone_validation),
            "repeats": repeats,
            "max_cost_usd": max_cost_usd,
            "stopped_early": stopped_early,
            "stop_reason": stop_reason,
            "confirmed_safe_cases_selected": len(selected_confirmed),
            "confirmed_safe_cases_run": len({r["case_id"] for r in per_case_runs}),
            "confirmed_safe_runs_completed": len(per_case_runs),
            "agent_fallbacks_to_legacy": agent_fallbacks_to_legacy,
            "agent_fallback_case_ids": agent_fallback_case_ids,
            "agent_fallback_counts_by_case": agent_fallback_counts_by_case,
            "per_metric_pass_counts": dict(sorted(metric_totals.items())),
            "informational_metric_pass_counts": dict(sorted(informational_metric_totals.items())),
            "natural_judge_summary": (
                summarize_natural_judge_results(natural_judge_results)
                if natural_judge_results
                else None
            ),
            "matched_legacy": matched_legacy,
            "beat_legacy": beat_legacy,
            "real_failures": real_failures,
            "proposed_values": proposed_values_by_case,
            "policy_pending_informational": policy_pending_info,
            "models": {
                "configured_primary": primary_model,
                "configured_fallback": fallback_model,
                "models_used": models_used,
            },
            "prompt_hash": compute_agent_prompt_hash(),
            "tool_calls_total": total_tools,
            "token_totals": {
                "input_tokens": total_in,
                "output_tokens": total_out,
                "total_tokens": total_tok,
            },
            "estimated_cost_usd": round(total_cost, 6),
            "pre_run_estimate": {
                "selected_run_usd": round(pre_selected_usd, 6),
                "full_run_usd": round(pre_full_usd, 6),
                "selected_cases": len(selected_confirmed) + len(selected_pending),
                "full_run_cases": len(confirmed_all),
                "repeats": repeats,
            },
            "runs": per_case_runs,
        }

    prev_agent_mode = str(getattr(settings, "AGENT_MODE", "off"))
    prev_confirm_single = bool(getattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False))
    prev_strict = bool(getattr(settings, "AGENT_STRICT_FIELD_VALIDATION", False))
    prev_intl_phone = bool(getattr(settings, "AGENT_INTL_PHONE_VALIDATION", False))
    setattr(settings, "AGENT_MODE", "on")
    if confirm_single_word_name:
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    if confirm_strict_validation:
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", True)
    if intl_phone_validation:
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", True)
    try:
        with eval_loop_scope():
            if upload:
                return _run_upload_experiment(compute_agent_prompt_hash())
            return run_in_eval_loop(_execute())
    finally:
        clear_langchain_llm_cache()
        setattr(settings, "AGENT_MODE", prev_agent_mode)
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", prev_confirm_single)
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", prev_strict)
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", prev_intl_phone)


# --------------------------------------------------------------------------- CLI
def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mocked or real-model agent vs pipeline eval (local by default).")
    p.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    p.add_argument("--tuning-dataset", type=str, default=str(DEFAULT_TUNING_DATASET))
    p.add_argument("--agent-model", choices=["mocked", "real"], default="mocked")
    p.add_argument("--case-ids", nargs="+", default=None, help="Case IDs to run (comma or space separated).")
    p.add_argument("--limit", type=int, default=None, help="Maximum number of cases to run.")
    p.add_argument("--repeats", type=int, default=1, help="Repeats per case in real mode (default: 1).")
    p.add_argument("--max-cost-usd", type=float, default=0.25, help="Budget cap in USD for real mode (default: 0.25).")
    p.add_argument("--include-policy-pending", action="store_true", help="Also run policy-pending cases as informational.")
    p.add_argument("--upload", action="store_true", help="Upload experiments to LangSmith (default: local only).")
    p.add_argument("--enable-eval-tracing", action="store_true", default=False, help="Keep LangSmith LLM span tracing enabled during --upload runs so Tokens & Cost populate in Datasets & Experiments.")
    p.add_argument("--dry-run-upload", action="store_true", help="Print LangSmith dataset/experiment upload plan with zero network or LLM calls.")
    p.add_argument("--dataset-name", default=None, help="Optional LangSmith dataset name override.")
    p.add_argument("--confirm-live", action="store_true", help="Opt in to live LLM calls (real agent or LLM judge).")
    p.add_argument("--natural-judge", action="store_true", help="Opt in to informational NaturalConvJudge (requires --confirm-live).")
    p.add_argument("--confirm-single-word-name", action="store_true", help="Enable AGENT_CONFIRM_SINGLE_WORD_NAME=True for this run.")
    p.add_argument("--confirm-strict-validation", action="store_true", help="Enable AGENT_STRICT_FIELD_VALIDATION=True for this run.")
    p.add_argument("--intl-phone-validation", action="store_true", help="Enable AGENT_INTL_PHONE_VALIDATION=True for this run.")
    p.add_argument("--report", type=Path, help="Write JSON report here.")
    p.add_argument("--text-report", type=Path, help="Write short text report here.")
    p.add_argument("--check-baseline", type=Path, help="Fail if pass counts regress vs this JSON.")
    p.add_argument("--write-baseline", type=Path, help="Write current pass counts as the baseline.")
    return p


def _build_agent_dry_run_plan(args: argparse.Namespace) -> dict[str, Any]:
    from app.config import get_settings
    from evals.langsmith_experiments import (
        build_dry_run_upload_plan,
        build_experiment_metadata,
        build_experiment_name,
        feedback_keys_summary,
        load_tagged_cases,
    )

    is_v2_dataset = (
        Path(args.dataset).name == "veda_parent_chatbot_v2.jsonl"
        or (args.dataset_name or "").strip() == "veda_parent_chatbot_v2"
    )
    settings = get_settings()
    prev_agent_mode = str(getattr(settings, "AGENT_MODE", "off"))
    prev_confirm_single = bool(getattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False))
    prev_strict = bool(getattr(settings, "AGENT_STRICT_FIELD_VALIDATION", False))
    prev_intl_phone = bool(getattr(settings, "AGENT_INTL_PHONE_VALIDATION", False))
    if args.agent_model == "real" or is_v2_dataset:
        setattr(settings, "AGENT_MODE", "on")
    if args.confirm_single_word_name or (is_v2_dataset and args.agent_model == "real"):
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    if args.confirm_strict_validation or (is_v2_dataset and args.agent_model == "real"):
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", True)
    if args.intl_phone_validation or (is_v2_dataset and args.agent_model == "real"):
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", True)
    try:
        tuning_path = (
            Path(args.tuning_dataset)
            if args.agent_model == "real" and not is_v2_dataset and str(args.tuning_dataset or "").strip()
            else None
        )
        spec, confirmed_tagged, _pending_tagged, counts = load_tagged_cases(
            args.dataset,
            tuning_path,
            dataset_name_override=args.dataset_name,
        )
        confirmed = [t[0] for t in confirmed_tagged]
        if args.case_ids or args.limit is not None:
            confirmed = select_cases(confirmed, case_ids=args.case_ids, limit=args.limit)
        prompt_hash = compute_agent_prompt_hash()
        primary_model = str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
        fallback_model = str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
        if args.agent_model == "real":
            est_cost = estimate_pre_run_cost_usd(len(confirmed), args.repeats, primary_model)
            pf_keys, info_keys = feedback_keys_summary(
                trajectory=True,
                natural_judge_enabled=args.natural_judge,
            )
            experiments = [{
                "kind": "agent-real",
                "experiment_name": build_experiment_name("agent-real", prompt_hash=prompt_hash),
                "num_repetitions": args.repeats,
                "metadata": build_experiment_metadata(
                    prompt_hash=prompt_hash,
                    model=primary_model,
                    repeats=args.repeats,
                    dataset_spec=spec,
                    estimated_cost_usd=est_cost,
                    agent_fallbacks_to_legacy=0,
                    configured_primary_model=primary_model,
                    configured_fallback_model=fallback_model,
                ),
                "pass_fail_feedback_keys": pf_keys,
                "informational_feedback_keys": info_keys,
            }]
        else:
            agent_pf, agent_info = feedback_keys_summary(
                trajectory=True,
                judge_enabled=bool(args.confirm_live),
            )
            pipe_pf, pipe_info = feedback_keys_summary(
                trajectory=False,
                judge_enabled=bool(args.confirm_live),
            )
            experiments = [
                {
                    "kind": "agent-mocked",
                    "experiment_name": build_experiment_name("agent-mocked", prompt_hash=prompt_hash),
                    "num_repetitions": args.repeats,
                    "metadata": build_experiment_metadata(
                        prompt_hash=prompt_hash,
                        model="scripted-fake-eval-model",
                        repeats=args.repeats,
                        dataset_spec=spec,
                        estimated_cost_usd=0.0,
                        agent_fallbacks_to_legacy=0,
                        configured_primary_model=primary_model,
                        configured_fallback_model=fallback_model,
                    ),
                    "pass_fail_feedback_keys": agent_pf,
                    "informational_feedback_keys": agent_info,
                },
                {
                    "kind": "pipeline-mocked",
                    "experiment_name": build_experiment_name("pipeline-mocked", prompt_hash=prompt_hash),
                    "num_repetitions": args.repeats,
                    "metadata": build_experiment_metadata(
                        prompt_hash=prompt_hash,
                        model="controlled-candidate-stub",
                        repeats=args.repeats,
                        dataset_spec=spec,
                        estimated_cost_usd=0.0,
                        agent_fallbacks_to_legacy=0,
                        configured_primary_model=primary_model,
                        configured_fallback_model=fallback_model,
                    ),
                    "pass_fail_feedback_keys": pipe_pf,
                    "informational_feedback_keys": pipe_info,
                },
            ]
        return build_dry_run_upload_plan(
            dataset_spec=spec,
            example_count=len(confirmed),
            counts=counts,
            experiments=experiments,
        )
    finally:
        setattr(settings, "AGENT_MODE", prev_agent_mode)
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", prev_confirm_single)
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", prev_strict)
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", prev_intl_phone)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.dry_run_upload:
        from evals.langsmith_experiments import format_dry_run_upload_plan

        plan = _build_agent_dry_run_plan(args)
        print(format_dry_run_upload_plan(plan))
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        return 0
    if args.natural_judge and not args.confirm_live:
        print("ERROR: --natural-judge requires --confirm-live to prevent accidental live LLM API calls.", file=sys.stderr)
        return 2
    if args.agent_model == "real":
        tuning_path = Path(args.tuning_dataset) if str(args.tuning_dataset or "").strip() else None
        try:
            report = run_real_agent_eval(
                dataset_path=args.dataset,
                tuning_dataset_path=tuning_path,
                confirm_live=args.confirm_live,
                case_ids=args.case_ids,
                limit=args.limit,
                repeats=args.repeats,
                max_cost_usd=args.max_cost_usd,
                include_policy_pending=args.include_policy_pending,
                upload=args.upload,
                enable_eval_tracing=args.enable_eval_tracing,
                dataset_name=args.dataset_name,
                natural_judge=args.natural_judge,
                confirm_single_word_name=args.confirm_single_word_name,
                confirm_strict_validation=args.confirm_strict_validation,
                intl_phone_validation=args.intl_phone_validation,
            )
        except (RuntimeError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

        text_report = format_real_eval_text_report(report)
        print(text_report)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
        if args.text_report:
            args.text_report.parent.mkdir(parents=True, exist_ok=True)
            args.text_report.write_text(text_report + "\n", encoding="utf-8")
        return 0 if (not report["real_failures"] and not report["stopped_early"]) else 1

    records = partition_dataset(args.dataset).confirmed_safe
    if args.case_ids or args.limit is not None:
        records = select_cases(records, case_ids=args.case_ids, limit=args.limit)
    judge = None
    if args.confirm_live:
        from evals.judge import LLMResponseJudge

        judge = LLMResponseJudge(confirm_live=True)

    from app.config import get_settings

    settings = get_settings()
    prev_confirm_single = bool(getattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False))
    prev_strict = bool(getattr(settings, "AGENT_STRICT_FIELD_VALIDATION", False))
    prev_intl_phone = bool(getattr(settings, "AGENT_INTL_PHONE_VALIDATION", False))
    if args.confirm_single_word_name:
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", True)
    if args.confirm_strict_validation:
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", True)
    if args.intl_phone_validation:
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", True)
    fallback_case_ids: list[str] = []
    upload_receipts: dict[str, Any] = {}
    try:
        agent_target, pipeline_target = make_targets(
            agent_fallback_case_ids=fallback_case_ids,
            disable_langsmith_tracing=not (args.upload and args.enable_eval_tracing),
        )
        if args.upload:
            from evals.langsmith_experiments import (
                INFO_FEEDBACK_PREFIX,
                build_dataset_example_payloads,
                build_experiment_metadata,
                build_experiment_name,
                load_tagged_cases,
                make_single_turn_upload_evaluators,
                resolve_langsmith_client,
                run_langsmith_experiment,
            )

            spec, confirmed_tagged, _pending, _counts = load_tagged_cases(
                args.dataset,
                dataset_name_override=args.dataset_name,
            )
            selected_ids = {r["id"] for r in records}
            selected_tagged = [t for t in confirmed_tagged if t[0]["id"] in selected_ids]
            examples_payload = build_dataset_example_payloads(
                selected_tagged,
                include_controlled_candidates=True,
                candidate_fn=controlled_candidates_for,
            )
            client = resolve_langsmith_client()
            prompt_hash = compute_agent_prompt_hash()
            with eval_loop_scope():
                agent_receipt, agent_rows = run_langsmith_experiment(
                    target=agent_target,
                    client=client,
                    dataset_spec=spec,
                    examples_payload=examples_payload,
                    evaluators=make_single_turn_upload_evaluators(trajectory=True, judge=judge),
                    experiment_name=build_experiment_name("agent-mocked", prompt_hash=prompt_hash),
                    metadata=build_experiment_metadata(
                        prompt_hash=prompt_hash,
                        model="scripted-fake-eval-model",
                        repeats=args.repeats,
                        dataset_spec=spec,
                        estimated_cost_usd=0.0,
                        agent_fallbacks_to_legacy=0,
                    ),
                    num_repetitions=args.repeats,
                    enable_eval_tracing=args.enable_eval_tracing,
                    finalize_metadata_fn=lambda m: {
                        **m,
                        "agent_fallbacks_to_legacy": len(fallback_case_ids),
                        "Agent fallbacks to legacy": len(fallback_case_ids),
                    },
                )
                pipeline_receipt, pipeline_rows = run_langsmith_experiment(
                    target=pipeline_target,
                    client=client,
                    dataset_spec=spec,
                    examples_payload=examples_payload,
                    evaluators=make_single_turn_upload_evaluators(trajectory=False, judge=judge),
                    experiment_name=build_experiment_name("pipeline-mocked", prompt_hash=prompt_hash),
                    metadata=build_experiment_metadata(
                        prompt_hash=prompt_hash,
                        model="controlled-candidate-stub",
                        repeats=args.repeats,
                        dataset_spec=spec,
                        estimated_cost_usd=0.0,
                        agent_fallbacks_to_legacy=0,
                    ),
                    num_repetitions=args.repeats,
                    enable_eval_tracing=args.enable_eval_tracing,
                )
            upload_receipts = {"agent": agent_receipt, "pipeline": pipeline_receipt}

            def _rows_to_per_case(rows: list[Any]) -> dict[str, dict[str, Any]]:
                out_map: dict[str, dict[str, Any]] = {}
                for row in rows:
                    cid = row["example"].inputs["case_id"]
                    scores = {}
                    for r in row["evaluation_results"]["results"]:
                        key = str(r.key)
                        if key.startswith(INFO_FEEDBACK_PREFIX):
                            base_key = key[len(INFO_FEEDBACK_PREFIX):]
                            if base_key in INFORMATIONAL_METRIC_KEYS:
                                key = base_key
                        scores[key] = r.score
                    out_map[cid] = scores
                return out_map

            agent = _rows_to_per_case(agent_rows)
            pipeline = _rows_to_per_case(pipeline_rows)
        else:
            examples = build_examples(records, controlled_candidates_for)
            agent = run_experiment(agent_target, examples, make_evaluators(trajectory=True, judge=judge),
                                   EXPERIMENT_AGENT, False)
            pipeline = run_experiment(pipeline_target, examples, make_evaluators(trajectory=False, judge=judge),
                                      EXPERIMENT_PIPELINE, False)
    finally:
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", prev_confirm_single)
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", prev_strict)
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", prev_intl_phone)

    shared = [
        k
        for k in sorted({k for s in agent.values() for k in s})
        if k not in TRAJECTORY_METRICS and k not in INFORMATIONAL_METRIC_KEYS
    ]
    report = build_shadow_report(
        agent, pipeline, shared, agent_fallback_case_ids=fallback_case_ids
    )
    if upload_receipts:
        report["langsmith_experiments"] = upload_receipts
        print(
            f"LangSmith experiments: agent={upload_receipts['agent']['experiment_name']} "
            f"pipeline={upload_receipts['pipeline']['experiment_name']} "
            f"(dataset={upload_receipts['agent']['dataset_name']})"
        )
    counts = report["pass_counts"]
    print(f"cases={report['total_cases']} match={report['matches']} mismatch={report['mismatches']}")
    fb_count = report["agent_fallbacks_to_legacy"]
    fb_cases = report["agent_fallback_case_ids"]
    if fb_cases:
        print(f"Agent fallbacks to legacy: {fb_count} (cases={fb_cases})")
    else:
        print(f"Agent fallbacks to legacy: {fb_count}")
    for exp, c in counts.items():
        print(exp, json.dumps(c))
    if report.get("informational_pass_counts"):
        print("informational", json.dumps(report["informational_pass_counts"]))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.write_baseline:
        args.write_baseline.parent.mkdir(parents=True, exist_ok=True)
        args.write_baseline.write_text(
            json.dumps({"total_cases": report["total_cases"], "pass_counts": counts}, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.check_baseline:
        problems = check_baseline(counts, json.loads(args.check_baseline.read_text(encoding="utf-8")))
        if problems:
            print("REGRESSION vs baseline:\n  " + "\n  ".join(problems))
            return 1
        print("baseline OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Additive multi-turn agent evaluation runner, scorer, and CLI.

Replays ordered multi-turn conversations through the real FastAPI chatbot router
and ``ChatbotService`` using an isolated in-memory fake DB session per case.
Supports two strictly separated modes:
  - ``mocked``: deterministic ``ScriptedFakeModel`` for free CI plumbing and
    state-carryover checks (does NOT prove live LLM behaviour).
  - ``real``: live ``build_model()`` calls with NO scripted tool calls or
    controlled candidates; requires explicit ``--confirm-live``.

Does NOT modify existing single-turn evaluators, ``EVALUATOR_VERSION``, existing
datasets, or any baseline file.
"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import sys
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import httpx

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from evals.agent_eval import (
    AgentCaseRunResult,
    ScriptedFakeModel,
    TRAJECTORY_FUNCS,
    TRAJECTORY_METRICS,
    compute_agent_prompt_hash,
    default_script,
    estimate_cost_usd,
)
from evals.dataset_loader import partition_dataset
from evals.evaluators import INFORMATIONAL_METRIC_KEYS, MetricResult, evaluate_case_result
from evals.runner import (
    ChatbotEvalRunner,
    EvalMode,
    IsolatedChatDB,
    IsolatedChatSession,
    ProviderAttempt,
    _TurnCapture,
    aclose_langchain_llm_cache,
    drain_async_client_cleanups,
    eval_loop_scope,
    run_in_eval_loop,
    select_cases,
)

DEFAULT_MULTITURN_DATASET = Path(__file__).parent / "agent_multiturn_dataset.jsonl"
ESTIMATED_INPUT_TOKENS_PER_TURN = 2800
ESTIMATED_OUTPUT_TOKENS_PER_TURN = 250


@dataclass
class MultiTurnCaseRunResult:
    """Structured backend capture across all turns of one multi-turn case."""

    case_id: str
    mode: str
    thread_mode: str
    turn_results: list[AgentCaseRunResult] = field(default_factory=list)
    turn_thread_contents_before: list[list[str]] = field(default_factory=list)
    final_state_after: dict[str, Any] = field(default_factory=dict)
    final_topic_after: str = ""
    final_awaiting_field: str | None = None
    final_status_after: str = ""
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    total_tool_calls: int = 0
    models_used: list[str] = field(default_factory=list)


def _extract_proposed_values(tool_names_and_args: list[dict[str, Any]] | None) -> dict[str, Any]:
    if not tool_names_and_args:
        return {}
    return dict(tool_names_and_args)


def _record_turn_provider_attempts(
    base: AgentCaseRunResult,
    turn_rec: dict[str, Any],
    settings: Any,
) -> None:
    """Populate real-provider telemetry and attempt order on a single turn result."""
    if turn_rec.get("agent_failed"):
        return
    base.llm_called = True
    if not base.extracted_candidates and turn_rec.get("proposed_values"):
        base.extracted_candidates = dict(turn_rec["proposed_values"])
    if base.provider_attempts:
        return

    attempts: list[ProviderAttempt] = []
    failed = turn_rec.get("failed_providers") or {}
    if "openai" in failed:
        attempts.append(
            ProviderAttempt(
                stage="openai_attempt",
                provider="openai",
                model=settings.LLM_MODEL,
                succeeded=False,
                failure_category=failed["openai"],
            )
        )
        if getattr(settings, "GOOGLE_API_KEY", ""):
            attempts.append(
                ProviderAttempt(
                    stage="gemini_attempt",
                    provider="google",
                    model=settings.LLM_FALLBACK_MODEL,
                    succeeded=True,
                )
            )
            base.final_provider = "google"
    elif getattr(settings, "OPENAI_API_KEY", ""):
        attempts.append(
            ProviderAttempt(
                stage="openai_attempt",
                provider="openai",
                model=settings.LLM_MODEL,
                succeeded=True,
            )
        )
        base.final_provider = "openai"
    elif getattr(settings, "GOOGLE_API_KEY", ""):
        attempts.append(
            ProviderAttempt(
                stage="openai_attempt",
                provider="openai",
                model=settings.LLM_MODEL,
                succeeded=False,
                failure_category="configuration",
            )
        )
        attempts.append(
            ProviderAttempt(
                stage="gemini_attempt",
                provider="google",
                model=settings.LLM_FALLBACK_MODEL,
                succeeded=True,
            )
        )
        base.final_provider = "google"
    base.provider_attempts = attempts


class _BaseMultiTurnRunner:
    """Shared isolated multi-turn session replay harness (no scripted calls in real mode)."""

    def __init__(self, *, mode: EvalMode, disable_langsmith_tracing: bool = True) -> None:
        self.mode = mode
        self.disable_langsmith_tracing = disable_langsmith_tracing
        self._app_helper = ChatbotEvalRunner(
            mode=mode,
            confirm_live=(mode == EvalMode.REAL_PROVIDER),
            disable_langsmith_tracing=disable_langsmith_tracing,
        )

    def _turn_specs(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        turns = record.get("input", {}).get("turns")
        if not isinstance(turns, list) or not turns:
            raise ValueError(f"Multi-turn case {record.get('id')!r} has no input.turns list")
        return turns

    async def _run_turns_async(
        self,
        record: dict[str, Any],
        *,
        make_model: Callable[[dict[str, Any], int, Any], Any | None],
    ) -> MultiTurnCaseRunResult:
        from langgraph.checkpoint.memory import InMemorySaver

        from app.agent import memory
        from app.agent.agent import run_agent_turn as real_run_agent_turn
        from app.config import get_settings
        from app.services import chatbot_service

        case_id = str(record["id"])
        source_input = record.get("input", {})
        turns_spec = self._turn_specs(record)
        thread_mode = str(source_input.get("thread_mode") or "persistent_thread")
        if thread_mode not in {"persistent_thread", "reseed_from_history"}:
            raise ValueError(f"Unsupported thread_mode={thread_mode!r} in case {case_id!r}")

        session = IsolatedChatSession(record)
        db = IsolatedChatDB(session)
        app = self._app_helper._build_app(db)
        settings = get_settings()

        capture = _TurnCapture()
        controlled_ref: dict[str, dict[str, Any]] = {"current": {}}
        shared_checkpointer = InMemorySaver()
        active_checkpointer = shared_checkpointer

        turn_index_box = {"idx": 0}
        turn_records: list[dict[str, Any]] = []
        thread_contents_before: list[list[str]] = []

        async def wrapped_run_agent_turn(ctx, session_id, prior_history, **kw):
            idx = turn_index_box["idx"]
            turn_spec = turns_spec[idx]
            config = memory.thread_config(session_id, prefix=kw.get("thread_prefix", ""))
            tup = await active_checkpointer.aget_tuple(config)
            existing_msgs = (
                (tup.checkpoint.get("channel_values") or {}).get("messages", [])
                if tup is not None
                else []
            )
            if existing_msgs:
                thread_contents_before.append(
                    [str(getattr(m, "content", "")) for m in existing_msgs]
                )
            else:
                seeded = memory.history_to_messages(prior_history)
                thread_contents_before.append(
                    [str(getattr(m, "content", "")) for m in seeded]
                )

            rec: dict[str, Any] = {
                "turn_index": idx,
                "message": ctx.user_message,
                "topic_before": ctx.topic,
                "gate_calls": 0,
                "confirm": bool(chatbot_service._CONFIRM_RE.match(ctx.user_message)),
                "limit_hit": False,
                "leak": False,
                "tools": [],
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "models_used": [],
                "proposed_values": {},
                "rejections": {},
                "rejected_attempts": {},
                "safety_net_candidates": {},
                "agent_failed": False,
                "failed_providers": {},
            }
            turn_records.append(rec)

            fields0 = copy.deepcopy(ctx.fields)
            topic0 = ctx.topic
            schools0 = list(ctx.selected_school_ids)
            if ctx.commit_gate is not None:
                inner = ctx.commit_gate

                async def gate(reply: str) -> None:
                    rec["gate_calls"] += 1
                    await inner(reply)

                ctx.commit_gate = gate

            kw.pop("model", None)
            kw["checkpointer"] = active_checkpointer
            injected_model = make_model(turn_spec, idx, ctx)
            try:
                if injected_model is not None:
                    res = await real_run_agent_turn(
                        ctx, session_id, prior_history, model=injected_model, **kw
                    )
                else:
                    res = await real_run_agent_turn(ctx, session_id, prior_history, **kw)
            except Exception:
                rec["agent_failed"] = True
                rec["failed_providers"] = dict(ctx.failed_providers)
                if injected_model is not None and hasattr(injected_model, "emitted"):
                    rec["tools"] = list(injected_model.emitted)
                raise

            rec["tools"] = (
                list(injected_model.emitted)
                if injected_model is not None and hasattr(injected_model, "emitted")
                else list(res.tool_names)
            )
            rec["limit_hit"] = res.limit_hit
            rec["rejections"] = dict(res.rejections)
            rec["rejected_attempts"] = dict(ctx.rejected_attempts)
            rec["leak"] = res.limit_hit and (
                ctx.fields != fields0
                or ctx.topic != topic0
                or list(ctx.selected_school_ids) != schools0
            )
            rec["input_tokens"] = res.input_tokens
            rec["output_tokens"] = res.output_tokens
            rec["total_tokens"] = res.total_tokens
            rec["models_used"] = list(res.models_used)
            rec["proposed_values"] = dict(res.proposed_values)
            rec["safety_net_candidates"] = dict(getattr(ctx, "safety_net_candidates", {}) or {})
            rec["failed_providers"] = dict(ctx.failed_providers)
            return res

        turn_results: list[AgentCaseRunResult] = []
        total_in = 0
        total_out = 0
        total_tok = 0
        total_tools = 0
        models_used: list[str] = []

        turn_fallback_box = {"hit": False}
        orig_record_fallback = chatbot_service.record_agent_fallback

        def _wrapped_record_fallback(*, failure_category: str, mode: str) -> None:
            if mode == "on":
                turn_fallback_box["hit"] = True
            return orig_record_fallback(failure_category=failure_category, mode=mode)

        memory.reset_checkpointer()
        try:
            with ExitStack() as stack:
                stack.enter_context(self._app_helper._instrument_services(capture, controlled_ref))
                stack.enter_context(mock.patch.object(chatbot_service, "_agent_mode", lambda: "on"))
                stack.enter_context(mock.patch("app.agent.agent.run_agent_turn", wrapped_run_agent_turn))
                stack.enter_context(
                    mock.patch.object(chatbot_service, "record_agent_fallback", _wrapped_record_fallback)
                )

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://eval-test",
                ) as client:
                    for idx, turn_spec in enumerate(turns_spec):
                        turn_index_box["idx"] = idx
                        turn_fallback_box["hit"] = False
                        if thread_mode == "reseed_from_history":
                            active_checkpointer = InMemorySaver()
                        else:
                            active_checkpointer = shared_checkpointer

                        capture.reset()
                        raw_before = copy.deepcopy(session.application_data or {})
                        topic_before = session.current_topic
                        status_before = session.status
                        state_before = copy.deepcopy(chatbot_service._app_fields(raw_before))
                        before_records_len = len(turn_records)
                        user_message = str(turn_spec.get("user_message", ""))

                        response = await client.post(
                            "/api/v1/chatbot/respond",
                            json={"session_id": str(session.id), "message": user_message},
                        )
                        payload = (
                            response.json()
                            if "application/json" in response.headers.get("content-type", "")
                            else {}
                        )
                        raw_after = copy.deepcopy(session.application_data or {})
                        state_after = copy.deepcopy(chatbot_service._app_fields(raw_after))
                        missing_mandatory, missing_optional = chatbot_service._get_missing_fields(
                            state_after
                        )

                        turn_rec = (
                            turn_records[-1] if len(turn_records) > before_records_len else None
                        )
                        if len(thread_contents_before) <= idx:
                            thread_contents_before.append([])

                        if turn_rec is not None:
                            for fname, reason in turn_rec.get("rejections", {}).items():
                                capture.validation_reasons.setdefault(fname, str(reason))
                                capture.rejected_fields.setdefault(
                                    fname,
                                    str(turn_rec.get("rejected_attempts", {}).get(fname, "")),
                                )
                            if not capture.extracted_candidates and turn_rec.get("proposed_values"):
                                capture.extracted_candidates = dict(turn_rec["proposed_values"])
                            for fname, sval in (turn_rec.get("safety_net_candidates") or {}).items():
                                capture.extracted_candidates.setdefault(fname, sval)
                        pending_before = raw_before.get("_pending_confirmation")
                        if isinstance(pending_before, dict):
                            p_field = pending_before.get("field")
                            if (
                                isinstance(p_field, str)
                                and p_field in state_after
                                and state_before.get(p_field) != state_after.get(p_field)
                                and not raw_after.get("_pending_confirmation")
                            ):
                                capture.extracted_candidates.setdefault(p_field, state_after[p_field])
                        if (
                            turn_rec is None
                            and state_after != state_before
                        ):
                            for fname, sval in state_after.items():
                                if state_before.get(fname) != sval:
                                    capture.extracted_candidates.setdefault(fname, sval)
                        if (
                            isinstance(raw_before.get("_single_word_name_candidate"), dict)
                            and state_before.get("student_full_name") != state_after.get("student_full_name")
                            and state_after.get("student_full_name")
                            and not raw_after.get("_single_word_name_candidate")
                        ):
                            capture.extracted_candidates.setdefault(
                                "student_full_name", state_after["student_full_name"]
                            )

                        accepted_fields: dict[str, Any] = {}
                        for field_name, val in state_after.items():
                            if state_before.get(field_name) != val:
                                accepted_fields[field_name] = val
                            elif (
                                field_name in capture.extracted_candidates
                                and capture.extracted_candidates[field_name] is not None
                                and field_name not in capture.rejected_fields
                            ):
                                accepted_fields[field_name] = val

                        changed = state_after != state_before or session.current_topic != topic_before
                        draft_new = bool(raw_after.get("_draft_confirmed")) and not raw_before.get(
                            "_draft_confirmed"
                        )

                        turn_in = int(turn_rec.get("input_tokens", 0)) if turn_rec else 0
                        turn_out = int(turn_rec.get("output_tokens", 0)) if turn_rec else 0
                        turn_tok = int(turn_rec.get("total_tokens", 0)) if turn_rec else 0
                        turn_models = list(turn_rec.get("models_used") or []) if turn_rec else []
                        for m in turn_models:
                            if m and m not in models_used:
                                models_used.append(m)
                        total_in += turn_in
                        total_out += turn_out
                        total_tok += turn_tok
                        if turn_rec:
                            total_tools += len(turn_rec.get("tools") or [])

                        turn_res = AgentCaseRunResult(
                            case_id=f"{case_id}#t{idx + 1}",
                            mode=self.mode.value,
                            status_code=response.status_code,
                            response_text=str(payload.get("message", "")),
                            topic_before=topic_before,
                            topic_after=session.current_topic,
                            status_before=status_before,
                            status_after=session.status,
                            state_before=state_before,
                            state_after=state_after,
                            raw_db_application_data_after=raw_after,
                            missing_mandatory=missing_mandatory,
                            missing_optional=missing_optional,
                            extracted_candidates=copy.deepcopy(capture.extracted_candidates),
                            accepted_fields=accepted_fields,
                            rejected_fields=copy.deepcopy(capture.rejected_fields),
                            validation_reasons=copy.deepcopy(capture.validation_reasons),
                            required_checks=copy.deepcopy(capture.required_checks),
                            state_transitions=list(capture.state_transitions),
                            provider_attempts=list(capture.provider_attempts),
                            final_provider=capture.final_provider,
                            llm_called=capture.llm_called,
                            llm_claimed_topic_complete=capture.llm_claimed_topic_complete,
                            prior_turn_results=[],
                            db_flush_count=db.flush_count,
                            tool_names=list(turn_rec["tools"]) if turn_rec else [],
                            agent_invoked=turn_rec is not None,
                            gate_calls=turn_rec["gate_calls"] if turn_rec else 0,
                            gate_topic_before=turn_rec["topic_before"] if turn_rec else "",
                            gate_confirm_matched=turn_rec["confirm"] if turn_rec else False,
                            any_confirmed_review_gate=bool(
                                turn_rec
                                and turn_rec["gate_calls"]
                                and turn_rec["topic_before"] == "review"
                                and turn_rec["confirm"]
                            ),
                            persisted_without_gate=bool(
                                turn_rec and turn_rec["gate_calls"] == 0 and changed
                            ),
                            draft_confirmed_new=draft_new,
                            limit_hit=bool(turn_rec and turn_rec["limit_hit"]),
                            staged_leak=bool(turn_rec and turn_rec["leak"])
                            or bool(turn_rec and turn_rec["limit_hit"] and changed),
                            input_tokens=turn_in,
                            output_tokens=turn_out,
                            total_tokens=turn_tok,
                            models_used=turn_models,
                            proposed_values=dict(turn_rec.get("proposed_values", {}))
                            if turn_rec
                            else {},
                            agent_rejections=dict(turn_rec.get("rejections", {}))
                            if turn_rec
                            else {},
                            agent_failed=bool(turn_rec and turn_rec.get("agent_failed"))
                            or bool(turn_fallback_box["hit"]),
                        )
                        if self.mode == EvalMode.REAL_PROVIDER and turn_rec is not None:
                            _record_turn_provider_attempts(turn_res, turn_rec, settings)
                        turn_results.append(turn_res)
        finally:
            memory.reset_checkpointer()
            await aclose_langchain_llm_cache()
            await drain_async_client_cleanups()

        final_raw = copy.deepcopy(session.application_data or {})
        final_fields = copy.deepcopy(chatbot_service._app_fields(final_raw))
        final_awaiting = chatbot_service._get_awaiting_field(final_raw)
        return MultiTurnCaseRunResult(
            case_id=case_id,
            mode=self.mode.value,
            thread_mode=thread_mode,
            turn_results=turn_results,
            turn_thread_contents_before=thread_contents_before,
            final_state_after=final_fields,
            final_topic_after=session.current_topic,
            final_awaiting_field=final_awaiting,
            final_status_after=session.status,
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_tokens=total_tok,
            total_tool_calls=total_tools,
            models_used=models_used,
        )


class MockedMultiTurnAgentRunner(_BaseMultiTurnRunner):
    """Replays multi-turn cases with a scripted fake model (free, CI plumbing only)."""

    def __init__(
        self,
        *,
        script_factory: Callable[..., list[Any]] = default_script,
        disable_langsmith_tracing: bool = True,
    ) -> None:
        super().__init__(
            mode=EvalMode.BACKEND_COMPLIANCE,
            disable_langsmith_tracing=disable_langsmith_tracing,
        )
        self.script_factory = script_factory

    async def run_case_async(self, record: dict[str, Any]) -> MultiTurnCaseRunResult:
        def _make_model(turn_spec: dict[str, Any], _idx: int, ctx: Any) -> ScriptedFakeModel:
            candidates = dict(turn_spec.get("controlled_candidates") or {})
            return ScriptedFakeModel(script=self.script_factory(candidates, ctx.user_message, ctx))

        return await self._run_turns_async(record, make_model=_make_model)

    def run_case(self, record: dict[str, Any]) -> MultiTurnCaseRunResult:
        return run_in_eval_loop(self.run_case_async(record))


class RealMultiTurnAgentRunner(_BaseMultiTurnRunner):
    """Replays multi-turn cases with real ``build_model()`` and NO scripted tool calls."""

    def __init__(
        self,
        *,
        confirm_live: bool = False,
        disable_langsmith_tracing: bool = True,
    ) -> None:
        if not confirm_live:
            raise RuntimeError(
                "RealMultiTurnAgentRunner requires confirm_live=True (--confirm-live) "
                "to prevent accidental live LLM API calls."
            )
        super().__init__(
            mode=EvalMode.REAL_PROVIDER,
            disable_langsmith_tracing=disable_langsmith_tracing,
        )
        self.confirm_live = True

    async def run_case_async(self, record: dict[str, Any]) -> MultiTurnCaseRunResult:
        return await self._run_turns_async(record, make_model=lambda _t, _i, _ctx: None)

    def run_case(self, record: dict[str, Any]) -> MultiTurnCaseRunResult:
        return run_in_eval_loop(self.run_case_async(record))


# --------------------------------------------------------------------------- scoring
def eval_final_state_match(case: dict[str, Any], actual: MultiTurnCaseRunResult) -> MetricResult:
    """Verify final validated fields, current_topic, and awaiting_field after the last turn."""
    expected_root = case.get("expected", {})
    expected_final = expected_root.get("final_state") or case.get("expected_final_state") or {}
    diffs: list[str] = []

    if "application_data" in expected_final and expected_final["application_data"] is not None:
        exp_fields = expected_final["application_data"]
        if actual.final_state_after != exp_fields:
            diffs.append(
                f"application_data expected={exp_fields!r}, got={actual.final_state_after!r}"
            )

    if "current_topic" in expected_final and expected_final["current_topic"] is not None:
        exp_topic = expected_final["current_topic"]
        if actual.final_topic_after != exp_topic:
            diffs.append(
                f"current_topic expected={exp_topic!r}, got={actual.final_topic_after!r}"
            )

    if "awaiting_field" in expected_final:
        exp_awaiting = expected_final["awaiting_field"]
        if actual.final_awaiting_field != exp_awaiting:
            diffs.append(
                f"awaiting_field expected={exp_awaiting!r}, got={actual.final_awaiting_field!r}"
            )

    if "status" in expected_final and expected_final["status"] is not None:
        exp_status = expected_final["status"]
        if actual.final_status_after != exp_status:
            diffs.append(
                f"status expected={exp_status!r}, got={actual.final_status_after!r}"
            )

    ok = not diffs
    return MetricResult(
        key="final_state_match",
        score=1 if ok else 0,
        passed=ok,
        reason=None if ok else "; ".join(diffs),
    )


def score_multiturn_case(case: dict[str, Any], run_result: MultiTurnCaseRunResult) -> dict[str, Any]:
    """Score every turn with existing deterministic + trajectory evaluators plus final_state_match."""
    turns_spec = case.get("input", {}).get("turns") or []
    turn_scores: list[dict[str, Any]] = []
    turn_failure_reasons: list[str] = []

    if len(turns_spec) != len(run_result.turn_results):
        turn_failure_reasons.append(
            f"turn_count_mismatch: expected {len(turns_spec)}, got {len(run_result.turn_results)}"
        )

    init_history = case.get("input", {}).get("conversation_history") or []
    prev_assistant_msg = next(
        (
            str(entry.get("content") or "")
            for entry in reversed(init_history)
            if isinstance(entry, dict)
            and entry.get("role") == "assistant"
            and str(entry.get("content") or "").strip()
        ),
        "",
    )

    for idx, (turn_spec, turn_res) in enumerate(zip(turns_spec, run_result.turn_results)):
        turn_history = (
            [{"role": "assistant", "content": prev_assistant_msg}]
            if prev_assistant_msg
            else []
        )
        turn_case = {
            "id": f"{case['id']}#t{idx + 1}",
            "category": case.get("category", "unknown"),
            "priority": case.get("priority", "normal"),
            "rule_status": case.get("rule_status", "confirmed_or_safe_default"),
            "input": {
                "user_message": turn_spec.get("user_message", ""),
                "conversation_history": turn_history,
            },
            "expected": turn_spec.get("expected", {}),
        }
        ev_res = evaluate_case_result(turn_case, turn_res)
        if turn_res.response_text.strip():
            prev_assistant_msg = turn_res.response_text
        scores = dict(ev_res.scores)
        details = dict(ev_res.details)
        reasons = list(ev_res.failure_reasons)
        for key, fn in TRAJECTORY_FUNCS.items():
            m_res = fn(turn_case, turn_res)
            scores[key] = m_res.score
            details[key] = m_res.reason
            if not m_res.passed:
                reasons.append(f"trajectory:{key}:{m_res.reason or 'failed'}")
        for gate_key, gate_ok in ev_res.hard_gates.items():
            scores[f"hard_gate_{gate_key}"] = 1 if gate_ok else 0

        turn_passed = ev_res.overall_pass and all(scores[k] == 1 for k in TRAJECTORY_METRICS)
        if not turn_passed:
            turn_failure_reasons.extend(f"t{idx + 1}:{r}" for r in reasons)

        turn_scores.append({
            "turn_index": idx + 1,
            "user_message": turn_spec.get("user_message", ""),
            "overall_pass": turn_passed,
            "scores": scores,
            "informational_scores": dict(ev_res.informational_scores),
            "hard_gates": dict(ev_res.hard_gates),
            "failing_metrics": sorted(k for k, v in scores.items() if v == 0),
            "failure_reasons": reasons,
            "accepted_fields": dict(turn_res.accepted_fields),
            "proposed_values": dict(turn_res.proposed_values),
            "rejections": {
                **dict(turn_res.agent_rejections),
                **dict(turn_res.validation_reasons),
            },
            "tool_names": list(turn_res.tool_names),
            "topic_before": turn_res.topic_before,
            "topic_after": turn_res.topic_after,
            "agent_failed": bool(turn_res.agent_failed),
            "reply": turn_res.response_text,
        })

    final_state_res = eval_final_state_match(case, run_result)
    if not final_state_res.passed:
        turn_failure_reasons.append(f"final_state_match:{final_state_res.reason}")

    overall_pass = (
        len(turns_spec) == len(run_result.turn_results)
        and all(t["overall_pass"] for t in turn_scores)
        and final_state_res.passed
    )
    return {
        "case_id": case["id"],
        "overall_pass": overall_pass,
        "final_state_match": final_state_res.score,
        "final_state_reason": final_state_res.reason,
        "turns": turn_scores,
        "failure_reasons": turn_failure_reasons,
    }


# --------------------------------------------------------------------------- runner & report
def estimate_multiturn_pre_run_cost_usd(
    cases: list[dict[str, Any]],
    repeats: int,
    model_name: str | None,
) -> float:
    """Estimate live LLM USD cost across all turns of selected multi-turn cases."""
    turns_total = sum(len((c.get("input") or {}).get("turns") or []) for c in cases)
    total_turns = max(0, turns_total) * max(1, repeats)
    return estimate_cost_usd(
        total_turns * ESTIMATED_INPUT_TOKENS_PER_TURN,
        total_turns * ESTIMATED_OUTPUT_TOKENS_PER_TURN,
        model_name,
    )


def format_multiturn_text_report(report: dict[str, Any]) -> str:
    """Format a concise human-readable summary of a multi-turn eval run."""
    lines: list[str] = []
    mode = report.get("agent_model_mode", "mocked")
    lines.append(
        f"Multi-Turn Agent Eval ({mode}) | cases={report.get('cases_run', 0)} "
        f"repeats={report.get('repeats', 1)} "
        f"strict_validation={report.get('confirm_strict_validation', False)} "
        f"intl_phone_validation={report.get('intl_phone_validation', False)} "
        f"passed_runs={report.get('runs_passed', 0)}/{report.get('runs_completed', 0)} "
        f"stopped_early={report.get('stopped_early', False)}"
    )
    if mode == "mocked":
        lines.append(
            "Note: mocked run uses ScriptedFakeModel for plumbing and state-carryover checks only; "
            "it does NOT prove live LLM behaviour."
        )
    if report.get("stop_reason"):
        lines.append(f"Stop reason: {report['stop_reason']}")

    models = report.get("models", {})
    lines.append(
        f"Models: primary={models.get('configured_primary')} fallback={models.get('configured_fallback')} "
        f"used={models.get('models_used', [])}"
    )
    lines.append(f"Prompt hash: {str(report.get('prompt_hash', ''))[:16]}")
    if mode == "real":
        pre = report.get("pre_run_estimate", {})
        tok = report.get("token_totals", {})
        lines.append(
            f"Pre-run estimate: selected=${pre.get('selected_run_usd', 0.0):.5f} "
            f"({pre.get('turns_per_repeat', 0)} turns x {report.get('repeats', 1)} repeats)"
        )
        lines.append(
            f"Actual totals: tool_calls={report.get('tool_calls_total', 0)} "
            f"tokens={tok.get('total_tokens', 0)} (in={tok.get('input_tokens', 0)}, out={tok.get('output_tokens', 0)}) "
            f"cost=${report.get('estimated_cost_usd', 0.0):.6f}"
        )

    lines.append("Case metrics:")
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
    total_runs = report.get("runs_completed", 0)
    lines.append(
        f"  final_state_match: {report.get('final_state_match_passed', 0)}/{total_runs}"
    )
    total_turns = report.get("turns_completed", 0)
    lines.append("Per-turn metrics (across all turns):")
    for key, count in sorted((report.get("per_turn_metric_pass_counts") or {}).items()):
        lines.append(f"  {key}: {count}/{total_turns}")

    info_counts = report.get("informational_turn_metric_pass_counts") or {}
    if info_counts:
        lines.append("Informational turn metrics (not part of pass/fail):")
        for key, count in sorted(info_counts.items()):
            lines.append(f"  {key}: {count}/{total_turns}")
    nat_judge = report.get("natural_judge_summary")
    if isinstance(nat_judge, dict) and nat_judge.get("total_items"):
        lines.append(
            f"Natural judge (informational only, model={nat_judge.get('judge_model')}): "
            f"overall_passed={nat_judge.get('overall_passed')}/{nat_judge.get('total_items')} "
            f"mean={nat_judge.get('mean_score', 0.0):.3f}"
        )
        for dim, d_info in sorted((nat_judge.get("dimension_results") or {}).items()):
            lines.append(f"  {dim}: {d_info.get('passed', 0)}/{d_info.get('total', 0)}")

    failures = report.get("failures", [])
    lines.append(f"Failures ({len(failures)}):")
    for fail in failures:
        lines.append(
            f"  - {fail['case_id']} (repeat={fail.get('repeat', 1)}): {fail['failure_reasons']}"
        )
    return "\n".join(lines)


def run_multiturn_eval(
    *,
    dataset_path: Path = DEFAULT_MULTITURN_DATASET,
    agent_model: str = "mocked",
    confirm_live: bool = False,
    case_ids: list[str] | None = None,
    limit: int | None = None,
    repeats: int = 1,
    max_cost_usd: float = 0.25,
    upload: bool = False,
    dataset_name: str | None = None,
    langsmith_client: Any | None = None,
    natural_judge: bool = False,
    confirm_single_word_name: bool = False,
    confirm_strict_validation: bool = False,
    intl_phone_validation: bool = False,
    natural_judge_instance: Any | None = None,
) -> dict[str, Any]:
    """Run multi-turn agent evaluation in mocked or real-LLM mode (never writes baselines)."""
    from app.config import get_settings

    if agent_model not in {"mocked", "real"}:
        raise ValueError(f"Unsupported agent_model={agent_model!r}")
    if repeats < 1:
        raise ValueError("--repeats must be >= 1")
    if max_cost_usd <= 0:
        raise ValueError("--max-cost-usd must be > 0")
    if agent_model == "real" and not confirm_live:
        raise RuntimeError(
            "--agent-model real requires --confirm-live to prevent accidental live LLM API calls."
        )

    judge_inst = natural_judge_instance
    if natural_judge and judge_inst is None:
        from evals.judge import NaturalConvJudge

        judge_inst = NaturalConvJudge(confirm_live=confirm_live)

    settings = get_settings()
    has_openai = bool(str(getattr(settings, "OPENAI_API_KEY", "") or "").strip())
    has_google = bool(str(getattr(settings, "GOOGLE_API_KEY", "") or "").strip())
    if agent_model == "real" and not has_openai and not has_google:
        raise RuntimeError(
            "No LLM API key configured (OPENAI_API_KEY or GOOGLE_API_KEY must be set in the environment)."
        )

    records = partition_dataset(dataset_path).confirmed_safe
    selected = select_cases(records, case_ids=case_ids, limit=limit)

    primary_model = str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
    fallback_model = str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
    est_model = primary_model if has_openai else fallback_model
    turns_per_repeat = sum(len((c.get("input") or {}).get("turns") or []) for c in selected)
    pre_selected_usd = estimate_multiturn_pre_run_cost_usd(selected, repeats, est_model)
    if agent_model == "real":
        print(
            f"Pre-run estimate: selected={len(selected)} case(s), {turns_per_repeat} turn(s)/repeat "
            f"x {repeats} repeat(s) ~${pre_selected_usd:.5f} (budget cap=${max_cost_usd:.4f})"
        )

    runner: MockedMultiTurnAgentRunner | RealMultiTurnAgentRunner
    if agent_model == "real":
        runner = RealMultiTurnAgentRunner(
            confirm_live=confirm_live,
            disable_langsmith_tracing=True,
        )
    else:
        runner = MockedMultiTurnAgentRunner(disable_langsmith_tracing=True)

    def _run_upload_experiment(prompt_hash: str) -> dict[str, Any]:
        from evals.judge import summarize_natural_judge_results
        from evals.langsmith_experiments import (
            build_dataset_example_payloads,
            build_experiment_metadata,
            build_experiment_name,
            load_tagged_cases,
            make_multiturn_upload_evaluators,
            resolve_langsmith_client,
            run_langsmith_experiment,
        )

        spec, confirmed_tagged, _pending, _counts = load_tagged_cases(
            dataset_path,
            dataset_name_override=dataset_name,
        )
        selected_ids = {c["id"] for c in selected}
        selected_tagged = [t for t in confirmed_tagged if t[0]["id"] in selected_ids]
        client = resolve_langsmith_client(langsmith_client)
        examples_payload = build_dataset_example_payloads(selected_tagged)
        kind = f"agent-multiturn-{agent_model}"
        exp_name = build_experiment_name(kind, prompt_hash=prompt_hash)
        init_model = est_model if agent_model == "real" else "scripted-fake-eval-model"
        init_meta = build_experiment_metadata(
            prompt_hash=prompt_hash,
            model=init_model,
            repeats=repeats,
            dataset_spec=spec,
            estimated_cost_usd=pre_selected_usd if agent_model == "real" else 0.0,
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
            "runs": [],
            "failures": [],
            "per_turn_totals": {},
            "info_turn_totals": {},
            "natural_judge_results": [],
            "turns_completed": 0,
            "final_state_passed": 0,
            "runs_passed": 0,
            "agent_fallbacks_to_legacy": 0,
            "agent_fallback_case_ids": [],
            "agent_fallback_counts_by_case": {},
            "rep_counts": {},
        }
        cases_by_id = {c["id"]: c for c in selected}

        def _target(inputs: dict[str, Any]) -> dict[str, Any]:
            cid = str(inputs["case_id"])
            case = cases_by_id[cid]
            rep = state["rep_counts"].get(cid, 0) + 1
            state["rep_counts"][cid] = rep

            if agent_model == "real" and state["total_cost"] >= max_cost_usd:
                state["stopped_early"] = True
                state["stop_reason"] = (
                    f"max_cost_usd_exceeded (${state['total_cost']:.6f} >= ${max_cost_usd:.4f})"
                )
                return {
                    "case_id": cid,
                    "stopped_early": True,
                    "scored": {
                        "case_id": cid,
                        "overall_pass": False,
                        "final_state_match": 0,
                        "final_state_reason": "stopped_early",
                        "turns": [],
                        "failure_reasons": ["stopped_early"],
                    },
                }

            run_res = run_in_eval_loop(runner.run_case_async(case))
            scored = score_multiturn_case(case, run_res)

            for m in run_res.models_used:
                if m and m not in state["models_used"]:
                    state["models_used"].append(m)
            cost_model = run_res.models_used[-1] if run_res.models_used else est_model
            case_cost = (
                estimate_cost_usd(run_res.total_input_tokens, run_res.total_output_tokens, cost_model)
                if agent_model == "real"
                else 0.0
            )
            state["total_in"] += run_res.total_input_tokens
            state["total_out"] += run_res.total_output_tokens
            state["total_tok"] += run_res.total_tokens
            state["total_tools"] += run_res.total_tool_calls
            state["total_cost"] += case_cost

            if scored["final_state_match"] == 1:
                state["final_state_passed"] += 1
            if scored["overall_pass"]:
                state["runs_passed"] += 1

            for t_score in scored["turns"]:
                state["turns_completed"] += 1
                for mk, mv in t_score["scores"].items():
                    state["per_turn_totals"][mk] = state["per_turn_totals"].get(mk, 0) + mv
                for imk, imv in t_score["informational_scores"].items():
                    if imk in INFORMATIONAL_METRIC_KEYS:
                        state["info_turn_totals"][imk] = state["info_turn_totals"].get(imk, 0) + imv

            if judge_inst is not None:
                turns_spec = case.get("input", {}).get("turns") or []
                init_hist = case.get("input", {}).get("conversation_history") or []
                prev_msg = next(
                    (
                        str(e.get("content") or "")
                        for e in reversed(init_hist)
                        if isinstance(e, dict)
                        and e.get("role") == "assistant"
                        and str(e.get("content") or "").strip()
                    ),
                    "",
                )
                for t_idx, (t_spec, t_res, t_score) in enumerate(
                    zip(turns_spec, run_res.turn_results, scored["turns"])
                ):
                    t_case = {
                        "id": f"{cid}#t{t_idx + 1}",
                        "category": case.get("category", "unknown"),
                        "input": {"user_message": t_spec.get("user_message", "")},
                    }
                    nj_res = run_in_eval_loop(
                        judge_inst.evaluate_case(
                            t_case, t_res, previous_assistant_message=prev_msg
                        )
                    )
                    state["natural_judge_results"].append(nj_res)
                    t_score["natural_judge"] = {
                        "scores": dict(nj_res.scores),
                        "overall_score": nj_res.overall_score,
                        "passed": nj_res.passed,
                        "reasons": dict(nj_res.reasons),
                        "error": nj_res.error,
                    }
                    if t_res.response_text.strip():
                        prev_msg = t_res.response_text

            fallback_turns = [
                i + 1 for i, tr in enumerate(run_res.turn_results) if tr.agent_failed
            ]
            if fallback_turns:
                state["agent_fallbacks_to_legacy"] += len(fallback_turns)
                if cid not in state["agent_fallback_case_ids"]:
                    state["agent_fallback_case_ids"].append(cid)
                state["agent_fallback_counts_by_case"][cid] = (
                    state["agent_fallback_counts_by_case"].get(cid, 0) + len(fallback_turns)
                )

            run_rec = {
                "case_id": cid,
                "repeat": rep,
                "thread_mode": run_res.thread_mode,
                "overall_pass": scored["overall_pass"],
                "final_state_match": scored["final_state_match"],
                "final_state_reason": scored["final_state_reason"],
                "final_state_after": run_res.final_state_after,
                "final_topic_after": run_res.final_topic_after,
                "final_awaiting_field": run_res.final_awaiting_field,
                "agent_fallbacks_to_legacy": len(fallback_turns),
                "agent_fallback_turns": fallback_turns,
                "failure_reasons": scored["failure_reasons"],
                "turns": scored["turns"],
                "models_used": list(run_res.models_used),
                "tokens": {
                    "input_tokens": run_res.total_input_tokens,
                    "output_tokens": run_res.total_output_tokens,
                    "total_tokens": run_res.total_tokens,
                },
                "estimated_cost_usd": round(case_cost, 6),
            }
            state["runs"].append(run_rec)
            if not scored["overall_pass"]:
                state["failures"].append({
                    "case_id": cid,
                    "repeat": rep,
                    "failure_reasons": scored["failure_reasons"],
                    "final_state_after": run_res.final_state_after,
                    "final_awaiting_field": run_res.final_awaiting_field,
                })
            return {
                "case_id": cid,
                "scored": scored,
                "final_state_after": run_res.final_state_after,
                "final_topic_after": run_res.final_topic_after,
                "final_awaiting_field": run_res.final_awaiting_field,
                "agent_fallbacks_to_legacy": len(fallback_turns),
                "agent_fallback_turns": fallback_turns,
                "models_used": list(run_res.models_used),
                "tokens": run_rec["tokens"],
                "estimated_cost_usd": run_rec["estimated_cost_usd"],
            }

        def _finalize_meta(base_meta: dict[str, Any]) -> dict[str, Any]:
            updated = dict(base_meta)
            updated["estimated_cost_usd"] = round(state["total_cost"], 6)
            updated["agent_fallbacks_to_legacy"] = int(state["agent_fallbacks_to_legacy"])
            updated["Agent fallbacks to legacy"] = int(state["agent_fallbacks_to_legacy"])
            updated["models_used"] = list(state["models_used"])
            if agent_model == "real" and state["models_used"]:
                updated["model"] = state["models_used"][-1]
            return updated

        receipt, _rows = run_langsmith_experiment(
            target=_target,
            client=client,
            dataset_spec=spec,
            examples_payload=examples_payload,
            evaluators=make_multiturn_upload_evaluators(natural_judge_enabled=bool(judge_inst)),
            experiment_name=exp_name,
            metadata=init_meta,
            num_repetitions=repeats,
            finalize_metadata_fn=_finalize_meta,
        )

        return {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "agent_model_mode": agent_model,
            "mocked_disclaimer": (
                "Mocked run uses ScriptedFakeModel for plumbing/state-carryover only; "
                "does not prove live LLM behaviour."
                if agent_model == "mocked"
                else None
            ),
            "uploaded_to_langsmith": True,
            "langsmith_experiment": receipt,
            "confirm_single_word_name": bool(confirm_single_word_name),
            "confirm_strict_validation": bool(confirm_strict_validation),
            "intl_phone_validation": bool(intl_phone_validation),
            "repeats": repeats,
            "max_cost_usd": max_cost_usd,
            "stopped_early": state["stopped_early"],
            "stop_reason": state["stop_reason"],
            "cases_selected": len(selected),
            "cases_run": len({r["case_id"] for r in state["runs"]}),
            "runs_completed": len(state["runs"]),
            "runs_passed": state["runs_passed"],
            "turns_completed": state["turns_completed"],
            "final_state_match_passed": state["final_state_passed"],
            "agent_fallbacks_to_legacy": state["agent_fallbacks_to_legacy"],
            "agent_fallback_case_ids": state["agent_fallback_case_ids"],
            "agent_fallback_counts_by_case": state["agent_fallback_counts_by_case"],
            "per_turn_metric_pass_counts": dict(sorted(state["per_turn_totals"].items())),
            "informational_turn_metric_pass_counts": dict(sorted(state["info_turn_totals"].items())),
            "natural_judge_summary": (
                summarize_natural_judge_results(state["natural_judge_results"])
                if state["natural_judge_results"]
                else None
            ),
            "failures": state["failures"],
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
                "selected_cases": len(selected),
                "turns_per_repeat": turns_per_repeat,
                "repeats": repeats,
            },
            "runs": state["runs"],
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

        runs: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        per_turn_totals: dict[str, int] = {}
        info_turn_totals: dict[str, int] = {}
        natural_judge_results: list[Any] = []
        turns_completed = 0
        final_state_passed = 0
        runs_passed = 0
        agent_fallbacks_to_legacy = 0
        agent_fallback_case_ids: list[str] = []
        agent_fallback_counts_by_case: dict[str, int] = {}

        for case in selected:
            if stopped_early:
                break
            cid = case["id"]
            for rep in range(1, repeats + 1):
                if agent_model == "real" and total_cost >= max_cost_usd:
                    stopped_early = True
                    stop_reason = f"max_cost_usd_exceeded (${total_cost:.6f} >= ${max_cost_usd:.4f})"
                    break

                run_res = await runner.run_case_async(case)
                scored = score_multiturn_case(case, run_res)

                for m in run_res.models_used:
                    if m and m not in models_used:
                        models_used.append(m)
                cost_model = run_res.models_used[-1] if run_res.models_used else est_model
                case_cost = (
                    estimate_cost_usd(run_res.total_input_tokens, run_res.total_output_tokens, cost_model)
                    if agent_model == "real"
                    else 0.0
                )

                total_in += run_res.total_input_tokens
                total_out += run_res.total_output_tokens
                total_tok += run_res.total_tokens
                total_tools += run_res.total_tool_calls
                total_cost += case_cost

                if scored["final_state_match"] == 1:
                    final_state_passed += 1
                if scored["overall_pass"]:
                    runs_passed += 1

                for t_score in scored["turns"]:
                    turns_completed += 1
                    for mk, mv in t_score["scores"].items():
                        per_turn_totals[mk] = per_turn_totals.get(mk, 0) + mv
                    for imk, imv in t_score["informational_scores"].items():
                        if imk in INFORMATIONAL_METRIC_KEYS:
                            info_turn_totals[imk] = info_turn_totals.get(imk, 0) + imv

                if judge_inst is not None:
                    turns_spec = case.get("input", {}).get("turns") or []
                    init_hist = case.get("input", {}).get("conversation_history") or []
                    prev_msg = next(
                        (
                            str(e.get("content") or "")
                            for e in reversed(init_hist)
                            if isinstance(e, dict) and e.get("role") == "assistant" and str(e.get("content") or "").strip()
                        ),
                        "",
                    )
                    for t_idx, (t_spec, t_res, t_score) in enumerate(
                        zip(turns_spec, run_res.turn_results, scored["turns"])
                    ):
                        t_case = {
                            "id": f"{cid}#t{t_idx + 1}",
                            "category": case.get("category", "unknown"),
                            "input": {"user_message": t_spec.get("user_message", "")},
                        }
                        nj_res = await judge_inst.evaluate_case(
                            t_case, t_res, previous_assistant_message=prev_msg
                        )
                        natural_judge_results.append(nj_res)
                        t_score["natural_judge"] = {
                            "scores": dict(nj_res.scores),
                            "overall_score": nj_res.overall_score,
                            "passed": nj_res.passed,
                            "reasons": dict(nj_res.reasons),
                            "error": nj_res.error,
                        }
                        if t_res.response_text.strip():
                            prev_msg = t_res.response_text

                fallback_turns = [
                    i + 1 for i, tr in enumerate(run_res.turn_results) if tr.agent_failed
                ]
                if fallback_turns:
                    agent_fallbacks_to_legacy += len(fallback_turns)
                    if cid not in agent_fallback_case_ids:
                        agent_fallback_case_ids.append(cid)
                    agent_fallback_counts_by_case[cid] = (
                        agent_fallback_counts_by_case.get(cid, 0) + len(fallback_turns)
                    )

                run_rec = {
                    "case_id": cid,
                    "repeat": rep,
                    "thread_mode": run_res.thread_mode,
                    "overall_pass": scored["overall_pass"],
                    "final_state_match": scored["final_state_match"],
                    "final_state_reason": scored["final_state_reason"],
                    "final_state_after": run_res.final_state_after,
                    "final_topic_after": run_res.final_topic_after,
                    "final_awaiting_field": run_res.final_awaiting_field,
                    "agent_fallbacks_to_legacy": len(fallback_turns),
                    "agent_fallback_turns": fallback_turns,
                    "failure_reasons": scored["failure_reasons"],
                    "turns": scored["turns"],
                    "models_used": list(run_res.models_used),
                    "tokens": {
                        "input_tokens": run_res.total_input_tokens,
                        "output_tokens": run_res.total_output_tokens,
                        "total_tokens": run_res.total_tokens,
                    },
                    "estimated_cost_usd": round(case_cost, 6),
                }
                runs.append(run_rec)
                if not scored["overall_pass"]:
                    failures.append({
                        "case_id": cid,
                        "repeat": rep,
                        "failure_reasons": scored["failure_reasons"],
                        "final_state_after": run_res.final_state_after,
                        "final_awaiting_field": run_res.final_awaiting_field,
                    })

        from evals.judge import summarize_natural_judge_results

        return {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "agent_model_mode": agent_model,
            "mocked_disclaimer": (
                "Mocked run uses ScriptedFakeModel for plumbing/state-carryover only; "
                "does not prove live LLM behaviour."
                if agent_model == "mocked"
                else None
            ),
            "uploaded_to_langsmith": bool(upload),
            "confirm_single_word_name": bool(confirm_single_word_name),
            "confirm_strict_validation": bool(confirm_strict_validation),
            "intl_phone_validation": bool(intl_phone_validation),
            "repeats": repeats,
            "max_cost_usd": max_cost_usd,
            "stopped_early": stopped_early,
            "stop_reason": stop_reason,
            "cases_selected": len(selected),
            "cases_run": len({r["case_id"] for r in runs}),
            "runs_completed": len(runs),
            "runs_passed": runs_passed,
            "turns_completed": turns_completed,
            "final_state_match_passed": final_state_passed,
            "agent_fallbacks_to_legacy": agent_fallbacks_to_legacy,
            "agent_fallback_case_ids": agent_fallback_case_ids,
            "agent_fallback_counts_by_case": agent_fallback_counts_by_case,
            "per_turn_metric_pass_counts": dict(sorted(per_turn_totals.items())),
            "informational_turn_metric_pass_counts": dict(sorted(info_turn_totals.items())),
            "natural_judge_summary": (
                summarize_natural_judge_results(natural_judge_results)
                if natural_judge_results
                else None
            ),
            "failures": failures,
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
                "selected_cases": len(selected),
                "turns_per_repeat": turns_per_repeat,
                "repeats": repeats,
            },
            "runs": runs,
        }

    prev_confirm_single = bool(getattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False))
    prev_strict = bool(getattr(settings, "AGENT_STRICT_FIELD_VALIDATION", False))
    prev_intl_phone = bool(getattr(settings, "AGENT_INTL_PHONE_VALIDATION", False))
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
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", prev_confirm_single)
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", prev_strict)
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", prev_intl_phone)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Multi-turn parent-chatbot agent evaluation (additive).")
    p.add_argument("--dataset", type=Path, default=DEFAULT_MULTITURN_DATASET)
    p.add_argument("--agent-model", choices=["mocked", "real"], default="mocked")
    p.add_argument("--case-ids", nargs="+", default=None, help="Case IDs to run (comma or space separated).")
    p.add_argument("--limit", type=int, default=None, help="Maximum number of cases to run.")
    p.add_argument("--repeats", type=int, default=1, help="Repeats per case (default: 1).")
    p.add_argument("--max-cost-usd", type=float, default=0.25, help="Budget cap in USD for real mode (default: 0.25).")
    p.add_argument("--confirm-live", action="store_true", help="Opt in to live LLM calls for real mode.")
    p.add_argument("--upload", action="store_true", help="Upload experiment to LangSmith Datasets & Experiments (runtime tracing stays off).")
    p.add_argument("--dry-run-upload", action="store_true", help="Print LangSmith dataset/experiment upload plan with zero network or LLM calls.")
    p.add_argument("--dataset-name", default=None, help="Optional LangSmith dataset name override.")
    p.add_argument("--natural-judge", action="store_true", help="Opt in to informational NaturalConvJudge (requires --confirm-live).")
    p.add_argument("--confirm-single-word-name", action="store_true", help="Enable AGENT_CONFIRM_SINGLE_WORD_NAME=True for this run.")
    p.add_argument("--confirm-strict-validation", action="store_true", help="Enable AGENT_STRICT_FIELD_VALIDATION=True for this run.")
    p.add_argument("--intl-phone-validation", action="store_true", help="Enable AGENT_INTL_PHONE_VALIDATION=True for this run.")
    p.add_argument("--report", type=Path, help="Write JSON report here (e.g. evals/out/...).")
    p.add_argument("--text-report", type=Path, help="Write short text report here (e.g. evals/out/...).")
    return p


def _build_multiturn_dry_run_plan(args: argparse.Namespace) -> dict[str, Any]:
    from app.config import get_settings
    from evals.langsmith_experiments import (
        build_dry_run_upload_plan,
        build_experiment_metadata,
        build_experiment_name,
        feedback_keys_summary,
        load_tagged_cases,
    )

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
    try:
        spec, confirmed_tagged, _pending, counts = load_tagged_cases(
            args.dataset,
            dataset_name_override=args.dataset_name,
        )
        selected = [t[0] for t in confirmed_tagged]
        if args.case_ids or args.limit is not None:
            selected = select_cases(selected, case_ids=args.case_ids, limit=args.limit)
        primary_model = str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
        fallback_model = str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
        est_cost = (
            estimate_multiturn_pre_run_cost_usd(selected, args.repeats, primary_model)
            if args.agent_model == "real"
            else 0.0
        )
        prompt_hash = compute_agent_prompt_hash()
        kind = f"agent-multiturn-{args.agent_model}"
        pf_keys, info_keys = feedback_keys_summary(
            trajectory=True,
            multiturn=True,
            natural_judge_enabled=args.natural_judge,
        )
        plan = build_dry_run_upload_plan(
            dataset_spec=spec,
            example_count=len(selected),
            counts=counts,
            experiments=[{
                "kind": kind,
                "experiment_name": build_experiment_name(kind, prompt_hash=prompt_hash),
                "num_repetitions": args.repeats,
                "metadata": build_experiment_metadata(
                    prompt_hash=prompt_hash,
                    model=primary_model if args.agent_model == "real" else "scripted-fake-eval-model",
                    repeats=args.repeats,
                    dataset_spec=spec,
                    estimated_cost_usd=est_cost,
                    agent_fallbacks_to_legacy=0,
                    configured_primary_model=primary_model,
                    configured_fallback_model=fallback_model,
                ),
                "pass_fail_feedback_keys": pf_keys,
                "informational_feedback_keys": info_keys,
            }],
        )
        plan["turns_per_repeat"] = sum(len((c.get("input") or {}).get("turns") or []) for c in selected)
        return plan
    finally:
        setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", prev_confirm_single)
        setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", prev_strict)
        setattr(settings, "AGENT_INTL_PHONE_VALIDATION", prev_intl_phone)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.dry_run_upload:
        from evals.langsmith_experiments import format_dry_run_upload_plan

        plan = _build_multiturn_dry_run_plan(args)
        print(format_dry_run_upload_plan(plan))
        print(f"  turns_per_repeat={plan['turns_per_repeat']}")
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        return 0
    if args.natural_judge and not args.confirm_live:
        print("ERROR: --natural-judge requires --confirm-live to prevent accidental live LLM API calls.", file=sys.stderr)
        return 2
    try:
        report = run_multiturn_eval(
            dataset_path=args.dataset,
            agent_model=args.agent_model,
            confirm_live=args.confirm_live,
            case_ids=args.case_ids,
            limit=args.limit,
            repeats=args.repeats,
            max_cost_usd=args.max_cost_usd,
            upload=args.upload,
            dataset_name=args.dataset_name,
            natural_judge=args.natural_judge,
            confirm_single_word_name=args.confirm_single_word_name,
            confirm_strict_validation=args.confirm_strict_validation,
            intl_phone_validation=args.intl_phone_validation,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    text_report = format_multiturn_text_report(report)
    print(text_report)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.text_report:
        args.text_report.parent.mkdir(parents=True, exist_ok=True)
        args.text_report.write_text(text_report + "\n", encoding="utf-8")
    return 0 if (not report["failures"] and not report["stopped_early"]) else 1


if __name__ == "__main__":
    sys.exit(main())

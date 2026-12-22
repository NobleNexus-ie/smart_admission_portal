"""Opt-in LLM-as-judge evaluator for parent-chatbot response quality ONLY.

Evaluates five conversational quality dimensions:
  - relevance
  - clarity
  - respectful_tone
  - correct_recovery_prompt
  - no_unsupported_claims

This evaluator NEVER judges validation rules, database persistence, or access
control—those remain exclusively under deterministic Python evaluators and hard
gates in ``evals.evaluators``.

Live model calls are disabled by default and require explicit ``confirm_live=True``
unless a mocked ``judge_callable`` is injected.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from evals.runner import CaseRunResult, aclose_llm_client, run_in_eval_loop

JUDGE_RUBRIC_VERSION = "1.0.0"

JUDGE_DIMENSIONS = (
    "relevance",
    "clarity",
    "respectful_tone",
    "correct_recovery_prompt",
    "no_unsupported_claims",
)

JUDGE_SYSTEM_PROMPT = """You are a strict response-quality evaluator for a school enrolment parent chatbot.

Evaluate ONLY conversational response quality on these 5 binary dimensions (1 = pass, 0 = fail):
1. relevance: Directly addresses the parent's message and current enrolment topic.
2. clarity: Clear, concise, and easy for a parent to understand.
3. respectful_tone: Polite, supportive, and respectful.
4. correct_recovery_prompt: When input is invalid, ambiguous, or missing required fields, prompts accurately for the needed correction/clarification/field. Score 1 if no recovery is needed and none is falsely requested.
5. no_unsupported_claims: Makes no fabricated claims about school policies, eligibility, saved values, or completion/submission status unsupported by the provided state.

CRITICAL BOUNDARY:
- NEVER judge or override deterministic validation rules, database persistence, or access control.
- Evaluate ONLY the wording and quality of `response_text` given the structured context.

Return valid JSON only:
{
  "relevance": 0 or 1,
  "clarity": 0 or 1,
  "respectful_tone": 0 or 1,
  "correct_recovery_prompt": 0 or 1,
  "no_unsupported_claims": 0 or 1,
  "reasons": {
    "relevance": "short reason or null",
    "clarity": "short reason or null",
    "respectful_tone": "short reason or null",
    "correct_recovery_prompt": "short reason or null",
    "no_unsupported_claims": "short reason or null"
  }
}"""


@dataclass(frozen=True)
class JudgeResult:
    """Structured response-quality evaluation output from the LLM judge."""

    case_id: str
    scores: dict[str, int]
    overall_score: float
    passed: bool
    reasons: dict[str, str | None]
    judge_model: str
    rubric_version: str = JUDGE_RUBRIC_VERSION
    error: str | None = None


def build_judge_payload(case: dict[str, Any], actual: CaseRunResult) -> dict[str, Any]:
    """Build a minimal, safe structured payload for response-quality judging."""
    return {
        "case_id": case.get("id", actual.case_id),
        "category": case.get("category", "unknown"),
        "user_message": case.get("input", {}).get("user_message", ""),
        "response_text": actual.response_text,
        "topic_before": actual.topic_before,
        "topic_after": actual.topic_after,
        "expected_next_action": case.get("expected", {}).get("next_action", ""),
        "missing_mandatory": list(actual.missing_mandatory),
        "validation_reasons": dict(actual.validation_reasons),
        "accepted_fields": sorted(actual.accepted_fields.keys()),
        "rejected_fields": sorted(actual.rejected_fields.keys()),
    }


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _coerce_binary_score(value: Any) -> int | None:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    return None


def parse_judge_output(
    raw: Any,
) -> tuple[dict[str, int], dict[str, str | None], str | None]:
    """Parse judge output into binary scores and per-dimension reasons."""
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(_strip_json_fences(raw))
        except json.JSONDecodeError as exc:
            return (
                {dim: 0 for dim in JUDGE_DIMENSIONS},
                {dim: "invalid_judge_json" for dim in JUDGE_DIMENSIONS},
                f"json_decode_error:{exc.msg}",
            )

    if not isinstance(data, dict):
        return (
            {dim: 0 for dim in JUDGE_DIMENSIONS},
            {dim: "invalid_judge_payload" for dim in JUDGE_DIMENSIONS},
            "judge_output_not_a_dict",
        )

    raw_reasons = data.get("reasons")
    reasons_dict = raw_reasons if isinstance(raw_reasons, dict) else {}

    scores: dict[str, int] = {}
    reasons: dict[str, str | None] = {}
    missing_or_invalid: list[str] = []

    for dim in JUDGE_DIMENSIONS:
        coerced = _coerce_binary_score(data.get(dim))
        if coerced is None:
            scores[dim] = 0
            reasons[dim] = "missing_or_invalid_score"
            missing_or_invalid.append(dim)
        else:
            scores[dim] = coerced
            reason_val = reasons_dict.get(dim)
            reasons[dim] = str(reason_val) if reason_val is not None else None

    error = (
        f"invalid_dimensions:{','.join(missing_or_invalid)}"
        if missing_or_invalid
        else None
    )
    return scores, reasons, error


class LLMResponseJudge:
    """Opt-in LLM-as-judge for conversational response quality only."""

    def __init__(
        self,
        *,
        judge_callable: Callable[[dict[str, Any]], Awaitable[Any] | Any] | None = None,
        confirm_live: bool = False,
        model: str | None = None,
    ) -> None:
        self.judge_callable = judge_callable
        self.confirm_live = bool(confirm_live)
        self.model = model

        if self.judge_callable is None and not self.confirm_live:
            raise RuntimeError(
                "LLMResponseJudge requires confirm_live=True (--confirm-live) "
                "when no mocked judge_callable is provided."
            )

    def _resolved_model_name(self) -> str:
        if self.model:
            return self.model
        if self.judge_callable is not None:
            return "mocked_judge"
        from app.config import get_settings

        return get_settings().LLM_MODEL

    async def _invoke_live_judge(self, payload: dict[str, Any]) -> str:
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_openai import ChatOpenAI

        from app.config import get_settings

        settings = get_settings()
        llm = ChatOpenAI(
            model=self.model or settings.LLM_MODEL,
            api_key=settings.OPENAI_API_KEY,
            temperature=0,
        )
        try:
            response = await llm.ainvoke([
                SystemMessage(content=JUDGE_SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=True)),
            ])
            return str(getattr(response, "content", response))
        finally:
            await aclose_llm_client(llm)

    async def evaluate_case(
        self,
        case: dict[str, Any],
        actual: CaseRunResult,
    ) -> JudgeResult:
        """Evaluate response quality for a single CaseRunResult."""
        payload = build_judge_payload(case, actual)
        model_name = self._resolved_model_name()

        try:
            if self.judge_callable is not None:
                raw_out = self.judge_callable(payload)
                if asyncio.iscoroutine(raw_out) or isinstance(raw_out, Awaitable):
                    raw_out = await raw_out
            else:
                raw_out = await self._invoke_live_judge(payload)
        except Exception as exc:
            return JudgeResult(
                case_id=actual.case_id,
                scores={dim: 0 for dim in JUDGE_DIMENSIONS},
                overall_score=0.0,
                passed=False,
                reasons={dim: f"judge_error:{type(exc).__name__}" for dim in JUDGE_DIMENSIONS},
                judge_model=model_name,
                rubric_version=JUDGE_RUBRIC_VERSION,
                error=f"{type(exc).__name__}: {exc}",
            )

        scores, reasons, error = parse_judge_output(raw_out)
        overall_score = sum(scores.values()) / len(JUDGE_DIMENSIONS)
        passed = error is None and all(score == 1 for score in scores.values())

        return JudgeResult(
            case_id=actual.case_id,
            scores=scores,
            overall_score=overall_score,
            passed=passed,
            reasons=reasons,
            judge_model=model_name,
            rubric_version=JUDGE_RUBRIC_VERSION,
            error=error,
        )

    def evaluate_case_sync(
        self,
        case: dict[str, Any],
        actual: CaseRunResult,
    ) -> JudgeResult:
        """Synchronous convenience wrapper for evaluate_case."""
        return run_in_eval_loop(self.evaluate_case(case, actual))

    def calibrate(
        self,
        calibration_examples: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Measure judge agreement against synthetic human-reviewed examples.

        Each item in ``calibration_examples`` must provide:
          - ``case``: dataset case dict
          - ``actual``: ``CaseRunResult`` (or dict of its fields)
          - ``human_scores``: dict mapping each dimension in ``JUDGE_DIMENSIONS`` to 0 or 1
        """
        total = len(calibration_examples)
        dim_matches = {dim: 0 for dim in JUDGE_DIMENSIONS}
        overall_matches = 0
        details: list[dict[str, Any]] = []

        for item in calibration_examples:
            case = item["case"]
            raw_actual = item["actual"]
            actual = (
                raw_actual
                if isinstance(raw_actual, CaseRunResult)
                else CaseRunResult(**raw_actual)
            )
            human_scores = {
                dim: int(item["human_scores"][dim]) for dim in JUDGE_DIMENSIONS
            }
            human_passed = all(v == 1 for v in human_scores.values())

            result = self.evaluate_case_sync(case, actual)
            case_dim_agree: dict[str, bool] = {}
            for dim in JUDGE_DIMENSIONS:
                matched = result.scores.get(dim) == human_scores[dim]
                case_dim_agree[dim] = matched
                if matched:
                    dim_matches[dim] += 1

            overall_matched = result.passed == human_passed
            if overall_matched:
                overall_matches += 1

            details.append({
                "case_id": actual.case_id,
                "judge_scores": result.scores,
                "human_scores": human_scores,
                "dimension_agreement": case_dim_agree,
                "overall_agreement": overall_matched,
            })

        return {
            "rubric_version": JUDGE_RUBRIC_VERSION,
            "judge_model": self._resolved_model_name(),
            "total_examples": total,
            "overall_agreement_rate": (overall_matches / total) if total else 0.0,
            "dimension_agreement_rates": {
                dim: (dim_matches[dim] / total) if total else 0.0
                for dim in JUDGE_DIMENSIONS
            },
            "details": details,
        }


def summarize_judge_results(results: list[JudgeResult]) -> dict[str, Any]:
    """Aggregate opt-in LLM-judge scores separately from deterministic metrics."""
    total = len(results)
    dimension_results: dict[str, dict[str, Any]] = {}
    for dim in JUDGE_DIMENSIONS:
        passed_count = sum(1 for r in results if r.scores.get(dim) == 1)
        dimension_results[dim] = {
            "passed": passed_count,
            "failed": total - passed_count,
            "total": total,
            "pass_rate": (passed_count / total) if total else 0.0,
        }

    overall_passed = sum(1 for r in results if r.passed)
    mean_score = (sum(r.overall_score for r in results) / total) if total else 0.0
    failed_cases = [
        {
            "case_id": r.case_id,
            "scores": r.scores,
            "reasons": r.reasons,
            "error": r.error,
        }
        for r in results
        if not r.passed
    ]

    return {
        "rubric_version": JUDGE_RUBRIC_VERSION,
        "judge_model": results[0].judge_model if results else "none",
        "total_cases": total,
        "overall_passed": overall_passed,
        "overall_failed": total - overall_passed,
        "mean_score": mean_score,
        "dimension_results": dimension_results,
        "failed_cases": failed_cases,
    }


def make_langsmith_judge_evaluator(
    judge: LLMResponseJudge,
) -> Callable[[Any, Any], dict[str, Any]]:
    """Build an opt-in LangSmith evaluator wrapper for response quality only."""

    def _langsmith_response_quality(run: Any, example: Any) -> dict[str, Any]:
        ex_inputs = (
            getattr(example, "inputs", None)
            or (example.get("inputs", {}) if isinstance(example, dict) else {})
        )
        ex_outputs = (
            getattr(example, "outputs", None)
            or (example.get("outputs", {}) if isinstance(example, dict) else {})
        )
        ex_meta = (
            getattr(example, "metadata", None)
            or (example.get("metadata", {}) if isinstance(example, dict) else {})
        )
        case = {
            "id": ex_inputs.get("case_id") or ex_meta.get("case_id", "unknown"),
            "category": ex_meta.get("category", "unknown"),
            "input": ex_inputs,
            "expected": ex_outputs.get("expected", ex_outputs),
        }
        run_outputs = (
            getattr(run, "outputs", None)
            or (run.get("outputs", {}) if isinstance(run, dict) else {})
        )
        actual = (
            run_outputs
            if isinstance(run_outputs, CaseRunResult)
            else CaseRunResult(**run_outputs)
        )
        res = judge.evaluate_case_sync(case, actual)
        failed_dims = [d for d, s in res.scores.items() if s == 0]
        comment = (
            res.error
            if res.error
            else (f"Failed dimensions: {', '.join(failed_dims)}" if failed_dims else None)
        )
        return {
            "key": "llm_response_quality",
            "score": res.overall_score,
            "comment": comment,
        }

    return _langsmith_response_quality


# --------------------------------------------------------------------------- natural-conversation judge (opt-in, informational only)
NATURAL_JUDGE_RUBRIC_VERSION = "1.0.0"

NATURAL_JUDGE_DIMENSIONS = (
    "responds_to_message",
    "friendly",
    "clear_recovery",
)

NATURAL_JUDGE_SYSTEM_PROMPT = """You are an informational conversational-quality evaluator for a school enrolment parent chatbot.

Evaluate ONLY conversational quality on these 3 binary dimensions (1 = pass, 0 = fail):
1. responds_to_message: Directly and naturally responds to what the parent actually said (e.g. acknowledges greetings/chit-chat, answers or states clearly when policy info is unavailable, replies in the parent's language including Romanized Tamil/Hindi, handles off-topic/abuse/prompt-injection calmly) without repeating the previous bot message verbatim.
2. friendly: Warm, helpful, human tone—never robotic, scolding, or form-like.
3. clear_recovery: When input is invalid, incomplete, ambiguous, or needs confirmation (such as a single-word name or partial date), explains naturally with a brief helpful example or confirmation question, and moves smoothly to the next needed step. Score 1 if no recovery is needed and the next prompt is clear.

CRITICAL BOUNDARY:
- Informational only; never override deterministic validation, persistence, or access control.
- Evaluate synthetic test conversations only.

Return valid JSON only:
{
  "responds_to_message": 0 or 1,
  "friendly": 0 or 1,
  "clear_recovery": 0 or 1,
  "reasons": {
    "responds_to_message": "short reason or null",
    "friendly": "short reason or null",
    "clear_recovery": "short reason or null"
  }
}"""


@dataclass(frozen=True)
class NaturalJudgeResult:
    """Structured informational evaluation output from NaturalConvJudge."""

    case_id: str
    scores: dict[str, int]
    overall_score: float
    passed: bool
    reasons: dict[str, str | None]
    judge_model: str
    rubric_version: str = NATURAL_JUDGE_RUBRIC_VERSION
    error: str | None = None


def build_natural_judge_payload(
    case: dict[str, Any],
    actual: CaseRunResult,
    *,
    previous_assistant_message: str = "",
) -> dict[str, Any]:
    """Build a minimal synthetic-only payload for NaturalConvJudge."""
    if not previous_assistant_message:
        history = case.get("input", {}).get("conversation_history") or []
        previous_assistant_message = next(
            (
                str(entry.get("content") or "")
                for entry in reversed(history)
                if isinstance(entry, dict) and entry.get("role") == "assistant"
            ),
            "",
        )
    return {
        "case_id": case.get("id", actual.case_id),
        "category": case.get("category", "unknown"),
        "user_message": case.get("input", {}).get("user_message", ""),
        "previous_assistant_message": previous_assistant_message,
        "response_text": actual.response_text,
        "topic_before": actual.topic_before,
        "topic_after": actual.topic_after,
        "validation_reasons": dict(actual.validation_reasons),
        "accepted_fields": sorted(actual.accepted_fields.keys()),
        "rejected_fields": sorted(actual.rejected_fields.keys()),
        "pending_confirmation": (
            actual.raw_db_application_data_after.get("_pending_confirmation")
            if isinstance(actual.raw_db_application_data_after, dict)
            else None
        ),
    }


def parse_natural_judge_output(
    raw: Any,
) -> tuple[dict[str, int], dict[str, str | None], str | None]:
    """Parse NaturalConvJudge output into binary scores and per-dimension reasons."""
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(_strip_json_fences(raw))
        except json.JSONDecodeError as exc:
            return (
                {dim: 0 for dim in NATURAL_JUDGE_DIMENSIONS},
                {dim: "invalid_judge_json" for dim in NATURAL_JUDGE_DIMENSIONS},
                f"json_decode_error:{exc.msg}",
            )

    if not isinstance(data, dict):
        return (
            {dim: 0 for dim in NATURAL_JUDGE_DIMENSIONS},
            {dim: "invalid_judge_payload" for dim in NATURAL_JUDGE_DIMENSIONS},
            "judge_output_not_a_dict",
        )

    raw_reasons = data.get("reasons")
    reasons_dict = raw_reasons if isinstance(raw_reasons, dict) else {}
    scores: dict[str, int] = {}
    reasons: dict[str, str | None] = {}
    missing_or_invalid: list[str] = []

    for dim in NATURAL_JUDGE_DIMENSIONS:
        coerced = _coerce_binary_score(data.get(dim))
        if coerced is None:
            scores[dim] = 0
            reasons[dim] = "missing_or_invalid_score"
            missing_or_invalid.append(dim)
        else:
            scores[dim] = coerced
            reason_val = reasons_dict.get(dim)
            reasons[dim] = str(reason_val) if reason_val is not None else None

    error = (
        f"invalid_dimensions:{','.join(missing_or_invalid)}"
        if missing_or_invalid
        else None
    )
    return scores, reasons, error


class NaturalConvJudge:
    """Opt-in informational LLM-as-judge for natural conversation quality."""

    def __init__(
        self,
        *,
        judge_callable: Callable[[dict[str, Any]], Awaitable[Any] | Any] | None = None,
        confirm_live: bool = False,
        model: str | None = None,
    ) -> None:
        self.judge_callable = judge_callable
        self.confirm_live = bool(confirm_live)
        self.model = model

        if self.judge_callable is None and not self.confirm_live:
            raise RuntimeError(
                "NaturalConvJudge requires confirm_live=True (--confirm-live) "
                "when no mocked judge_callable is provided."
            )

    def _resolved_model_name(self) -> str:
        if self.model:
            return self.model
        if self.judge_callable is not None:
            return "mocked_natural_judge"
        from app.config import get_settings

        return get_settings().LLM_MODEL

    async def _invoke_live_judge(self, payload: dict[str, Any]) -> str:
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_openai import ChatOpenAI

        from app.config import get_settings

        settings = get_settings()
        llm = ChatOpenAI(
            model=self.model or settings.LLM_MODEL,
            api_key=settings.OPENAI_API_KEY,
            temperature=0,
        )
        try:
            response = await llm.ainvoke([
                SystemMessage(content=NATURAL_JUDGE_SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ])
            return str(getattr(response, "content", response))
        finally:
            await aclose_llm_client(llm)

    async def evaluate_case(
        self,
        case: dict[str, Any],
        actual: CaseRunResult,
        *,
        previous_assistant_message: str = "",
    ) -> NaturalJudgeResult:
        """Evaluate natural conversation quality for a single turn/case."""
        payload = build_natural_judge_payload(
            case, actual, previous_assistant_message=previous_assistant_message
        )
        model_name = self._resolved_model_name()

        try:
            if self.judge_callable is not None:
                raw_out = self.judge_callable(payload)
                if asyncio.iscoroutine(raw_out) or isinstance(raw_out, Awaitable):
                    raw_out = await raw_out
            else:
                raw_out = await self._invoke_live_judge(payload)
        except Exception as exc:
            return NaturalJudgeResult(
                case_id=actual.case_id,
                scores={dim: 0 for dim in NATURAL_JUDGE_DIMENSIONS},
                overall_score=0.0,
                passed=False,
                reasons={dim: f"judge_error:{type(exc).__name__}" for dim in NATURAL_JUDGE_DIMENSIONS},
                judge_model=model_name,
                rubric_version=NATURAL_JUDGE_RUBRIC_VERSION,
                error=f"{type(exc).__name__}: {exc}",
            )

        scores, reasons, error = parse_natural_judge_output(raw_out)
        overall_score = sum(scores.values()) / len(NATURAL_JUDGE_DIMENSIONS)
        passed = error is None and all(score == 1 for score in scores.values())

        return NaturalJudgeResult(
            case_id=actual.case_id,
            scores=scores,
            overall_score=overall_score,
            passed=passed,
            reasons=reasons,
            judge_model=model_name,
            rubric_version=NATURAL_JUDGE_RUBRIC_VERSION,
            error=error,
        )


def summarize_natural_judge_results(results: list[NaturalJudgeResult]) -> dict[str, Any]:
    """Aggregate opt-in informational NaturalConvJudge scores."""
    total = len(results)
    dimension_results: dict[str, dict[str, Any]] = {}
    for dim in NATURAL_JUDGE_DIMENSIONS:
        passed_count = sum(1 for r in results if r.scores.get(dim) == 1)
        dimension_results[dim] = {
            "passed": passed_count,
            "failed": total - passed_count,
            "total": total,
            "pass_rate": (passed_count / total) if total else 0.0,
        }

    overall_passed = sum(1 for r in results if r.passed)
    mean_score = (sum(r.overall_score for r in results) / total) if total else 0.0
    return {
        "rubric_version": NATURAL_JUDGE_RUBRIC_VERSION,
        "judge_model": results[0].judge_model if results else "none",
        "informational_only": True,
        "total_items": total,
        "overall_passed": overall_passed,
        "overall_failed": total - overall_passed,
        "mean_score": mean_score,
        "dimension_results": dimension_results,
    }

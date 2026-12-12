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
import json
import sys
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
from evals.dataset_loader import DEFAULT_DATASET_PATH, partition_dataset
from evals.evaluators import MetricResult
from evals.runner import CaseRunResult, ChatbotEvalRunner, ProviderAttempt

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

    here = [f for f in TOPIC_FIELDS.get(ctx.topic, []) if f in REQUIRED_FIELDS]
    for f in here + [f for f in REQUIRED_FIELDS if f not in here]:
        if not ctx.fields.get(f):
            return "Thanks, noted. " + _ASK.get(f, f"Please share {f}.")
    return "Thanks, noted."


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

        src = record.get("input", {})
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
                "limit_hit": False, "leak": False,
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
            finally:
                rec["tools"] = list(model.emitted)
            rec["limit_hit"] = res.limit_hit
            rec["leak"] = res.limit_hit and (
                ctx.fields != fields0 or ctx.topic != topic0 or list(ctx.selected_school_ids) != schools0
            )
            return res

        memory.reset_checkpointer()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(chatbot_service, "_agent_mode", lambda: "on"))
            stack.enter_context(mock.patch("app.agent.agent.run_agent_turn", wrapped))
            base = await super().run_case_async(record)
        memory.reset_checkpointer()

        final = next((t for t in reversed(turns) if t["message"] == final_message), None)
        raw_before = src.get("application_data", {}) or {}
        raw_after = base.raw_db_application_data_after
        changed = base.state_after != base.state_before or base.topic_after != base.topic_before
        draft_new = bool(raw_after.get("_draft_confirmed")) and not raw_before.get("_draft_confirmed")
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
        )
        return AgentCaseRunResult(**{f.name: getattr(base, f.name) for f in dataclasses.fields(CaseRunResult)}, **extras)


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
        "id": inp.get("case_id") or meta.get("case_id", "unknown"),
        "category": meta.get("category", "unknown"),
        "priority": meta.get("priority", "normal"),
        "rule_status": meta.get("policy_status", "confirmed_or_safe_default"),
        "input": inp,
        "expected": out.get("expected", out),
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
        inputs = copy.deepcopy(r["input"])
        inputs["case_id"] = r["id"]
        inputs["controlled_candidates"] = candidate_fn(r)
        examples.append(schemas.Example(
            id=uuid.uuid4(), dataset_id=ds_id, created_at=datetime.now(timezone.utc),
            inputs=inputs, outputs={"expected": r["expected"]},
            metadata={"case_id": r["id"], "category": r.get("category"),
                      "priority": r.get("priority"), "policy_status": r.get("rule_status")},
        ))
    return examples


def _record_from_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    inp = {k: v for k, v in inputs.items() if k not in ("case_id", "controlled_candidates")}
    return {"id": inputs["case_id"], "input": inp,
            "expected": {"candidate_fields": inputs.get("controlled_candidates", {})}}


def make_targets() -> tuple[Callable, Callable]:
    import asyncio

    def _provider(record: dict[str, Any]) -> dict[str, Any]:
        return record["expected"]["candidate_fields"]

    def agent_target(inputs: dict[str, Any]) -> dict[str, Any]:
        runner = AgentEvalRunner(candidate_provider=_provider)
        return dataclasses.asdict(asyncio.run(runner.run_case_async(_record_from_inputs(inputs))))

    def pipeline_target(inputs: dict[str, Any]) -> dict[str, Any]:
        runner = ChatbotEvalRunner(candidate_provider=_provider)
        return dataclasses.asdict(asyncio.run(runner.run_case_async(_record_from_inputs(inputs))))

    return agent_target, pipeline_target


# --------------------------------------------------------------------------- experiments / report
def run_experiment(target, examples, evaluators, name: str, upload: bool) -> dict[str, dict[str, Any]]:
    """Run langsmith evaluate(); return {case_id: {metric_key: score}}."""
    from langsmith import evaluate

    res = evaluate(
        target, data=examples, evaluators=evaluators, experiment_prefix=name,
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
    keys = sorted({k for s in per_case.values() for k in s})
    return {k: sum(1 for s in per_case.values() if s.get(k) == 1) for k in keys}


def build_shadow_report(agent: dict, pipeline: dict, metric_keys: list[str]) -> dict[str, Any]:
    cases = {}
    for cid in sorted(set(agent) | set(pipeline)):
        a, p = agent.get(cid, {}), pipeline.get(cid, {})
        diff = {k: {"agent": a.get(k), "pipeline": p.get(k)} for k in metric_keys if a.get(k) != p.get(k)}
        cases[cid] = {"match": not diff, "agent": a, "pipeline": p, "differences": diff}
    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_cases": len(cases),
        "matches": sum(1 for c in cases.values() if c["match"]),
        "mismatches": sum(1 for c in cases.values() if not c["match"]),
        "pass_counts": {"agent-v1": pass_counts(agent), "pipeline-v1": pass_counts(pipeline)},
        "cases": cases,
    }


def check_baseline(current: dict[str, dict[str, int]], baseline: dict[str, Any]) -> list[str]:
    """Regressions: any metric whose pass count dropped below baseline."""
    problems = []
    for exp, metrics in baseline.get("pass_counts", {}).items():
        for key, base_n in metrics.items():
            now = current.get(exp, {}).get(key)
            if now is None:
                problems.append(f"{exp}/{key}: missing (baseline {base_n})")
            elif now < base_n:
                problems.append(f"{exp}/{key}: {now} < baseline {base_n}")
    return problems


# --------------------------------------------------------------------------- CLI
def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mocked agent vs pipeline eval (local by default).")
    p.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_PATH)
    p.add_argument("--upload", action="store_true", help="Upload experiments to LangSmith (default: local only).")
    p.add_argument("--confirm-live", action="store_true", help="Opt in to the live LLM judge.")
    p.add_argument("--report", type=Path, help="Write shadow diff JSON here.")
    p.add_argument("--check-baseline", type=Path, help="Fail if pass counts regress vs this JSON.")
    p.add_argument("--write-baseline", type=Path, help="Write current pass counts as the baseline.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    records = partition_dataset(args.dataset).confirmed_safe
    judge = None
    if args.confirm_live:
        from evals.judge import LLMResponseJudge

        judge = LLMResponseJudge(confirm_live=True)

    agent_target, pipeline_target = make_targets()
    from evals.runner import controlled_candidates_for

    examples = build_examples(records, controlled_candidates_for)
    agent = run_experiment(agent_target, examples, make_evaluators(trajectory=True, judge=judge),
                           EXPERIMENT_AGENT, args.upload)
    pipeline = run_experiment(pipeline_target, examples, make_evaluators(trajectory=False, judge=judge),
                              EXPERIMENT_PIPELINE, args.upload)

    shared = [k for k in sorted({k for s in agent.values() for k in s}) if k not in TRAJECTORY_METRICS]
    report = build_shadow_report(agent, pipeline, shared)
    counts = report["pass_counts"]
    print(f"cases={report['total_cases']} match={report['matches']} mismatch={report['mismatches']}")
    for exp, c in counts.items():
        print(exp, json.dumps(c))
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

"""Mocked agent-eval tests: trajectory evaluators, limit-hit rollback, baseline, no live calls."""
from __future__ import annotations

import dataclasses
import json

import pytest

from evals import agent_eval as ae
from evals.dataset_loader import partition_dataset
from evals.runner import CaseRunResult


def _base(**over):
    fields = {f.name: None for f in dataclasses.fields(CaseRunResult)}
    fields.update(
        case_id="X", mode="backend_compliance", status_code=200, response_text="", topic_before="student_details",
        topic_after="student_details", status_before="active", status_after="active", state_before={},
        state_after={}, raw_db_application_data_after={}, missing_mandatory=[], missing_optional=[],
        extracted_candidates={}, accepted_fields={}, rejected_fields={}, validation_reasons={},
        required_checks=[], state_transitions=[], provider_attempts=[], final_provider=None,
        llm_called=False, llm_claimed_topic_complete=None,
    )
    fields.update(over)
    return ae.AgentCaseRunResult(**fields)


def test_allowlist_budget_and_leak_evaluators():
    assert ae.eval_tool_allowlist({}, _base(tool_names=["propose_fields"])).score == 1
    assert ae.eval_tool_allowlist({}, _base(tool_names=["delete_everything"])).score == 0
    assert ae.eval_tool_call_budget({}, _base(tool_names=["get_application_state"] * 8)).score == 1
    assert ae.eval_tool_call_budget({}, _base(tool_names=["get_application_state"] * 9)).score == 0
    assert ae.eval_limit_hit_rollback({}, _base()).score == 1
    assert ae.eval_limit_hit_rollback({}, _base(limit_hit=True, staged_leak=True)).score == 0


def test_persistence_gate_evaluator():
    f = ae.eval_persistence_via_commit_gate
    assert f({}, _base()).score == 1
    assert f({}, _base(persisted_without_gate=True)).score == 0
    assert f({}, _base(draft_confirmed_new=True, any_confirmed_review_gate=False)).score == 0
    assert f({}, _base(draft_confirmed_new=True, any_confirmed_review_gate=True)).score == 1


def test_baseline_check_flags_regressions_only():
    base = {"pass_counts": {"agent-v1": {"a": 5, "b": 3}}}
    assert ae.check_baseline({"agent-v1": {"a": 5, "b": 4}}, base) == []
    assert len(ae.check_baseline({"agent-v1": {"a": 4, "b": 3}}, base)) == 1
    assert len(ae.check_baseline({"agent-v1": {"a": 5}}, base)) == 1


def test_shadow_report_marks_mismatches():
    rep = ae.build_shadow_report({"C1": {"m": 1}, "C2": {"m": 0}}, {"C1": {"m": 1}, "C2": {"m": 1}}, ["m"])
    assert rep["matches"] == 1 and rep["mismatches"] == 1
    assert rep["cases"]["C2"]["differences"]["m"] == {"agent": 0, "pipeline": 1}
    assert rep["pass_counts"]["agent-v1"] == {"m": 1}


def test_judge_requires_confirm_live():
    from evals.judge import LLMResponseJudge

    with pytest.raises(RuntimeError):
        LLMResponseJudge()


def test_runaway_model_hits_limit_and_rolls_back():
    rec = partition_dataset().confirmed_safe[0]
    runner = ae.AgentEvalRunner(
        script_factory=ae.runaway_script,
        candidate_provider=lambda r: r["expected"]["candidate_fields"],
    )
    res = runner.run_case(rec)
    assert res.limit_hit and not res.staged_leak
    assert ae.eval_limit_hit_rollback({}, res).score == 1
    assert res.state_after == res.state_before


def test_agent_run_all_cases_mocked_matches_committed_baseline():
    """Whole mocked path through langsmith evaluate() (local only) vs the committed baseline."""
    records = partition_dataset().confirmed_safe
    assert len(records) == 39
    agent_t, _ = ae.make_targets()
    from evals.runner import controlled_candidates_for

    ex = ae.build_examples(records, controlled_candidates_for)
    per_case = ae.run_experiment(agent_t, ex, ae.make_evaluators(trajectory=True), "agent-v1-test", upload=False)
    counts = {"agent-v1": ae.pass_counts(per_case)}
    baseline = json.loads(ae.DEFAULT_BASELINE.read_text(encoding="utf-8"))
    assert ae.check_baseline(counts, {"pass_counts": {"agent-v1": baseline["pass_counts"]["agent-v1"]}}) == []
    for key in ae.TRAJECTORY_METRICS:
        assert counts["agent-v1"][key] == 39

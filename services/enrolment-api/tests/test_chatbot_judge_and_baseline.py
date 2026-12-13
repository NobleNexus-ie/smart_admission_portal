"""Mocked unit tests for the opt-in LLM response-quality judge and baseline script."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from evals import baseline_run
from evals.judge import (
    JUDGE_DIMENSIONS,
    JUDGE_RUBRIC_VERSION,
    JUDGE_SYSTEM_PROMPT,
    LLMResponseJudge,
    build_judge_payload,
    make_langsmith_judge_evaluator,
    summarize_judge_results,
)
from evals.runner import CaseRunResult, EvalMode


def _sample_case(case_id: str = "PC001", category: str = "student_details") -> dict:
    return {
        "id": case_id,
        "category": category,
        "input": {
            "current_topic": "student_details",
            "user_message": "My child's name is Aarav Sharma.",
        },
        "expected": {
            "next_action": "ask_next_missing_required_field",
        },
    }


def _sample_actual(
    case_id: str = "PC001",
    response_text: str = "Thank you! Could you please share Aarav's date of birth?",
) -> CaseRunResult:
    return CaseRunResult(
        case_id=case_id,
        mode=EvalMode.BACKEND_COMPLIANCE.value,
        status_code=200,
        response_text=response_text,
        topic_before="student_details",
        topic_after="student_details",
        status_before="active",
        status_after="active",
        state_before={},
        state_after={"student_full_name": "Aarav Sharma"},
        raw_db_application_data_after={"student_full_name": "Aarav Sharma"},
        missing_mandatory=["date_of_birth", "gender"],
        missing_optional=[],
        extracted_candidates={"student_full_name": "Aarav Sharma"},
        accepted_fields={"student_full_name": "Aarav Sharma"},
        rejected_fields={},
        validation_reasons={},
        required_checks=[],
        state_transitions=[],
        provider_attempts=[],
        final_provider="controlled_stub",
        llm_called=True,
        llm_claimed_topic_complete=False,
    )


def test_judge_requires_explicit_opt_in_without_mock():
    with pytest.raises(RuntimeError, match="confirm_live=True"):
        LLMResponseJudge()


def test_judge_prompt_scopes_only_to_response_quality():
    prompt_lower = JUDGE_SYSTEM_PROMPT.lower()
    for dim in JUDGE_DIMENSIONS:
        assert dim in prompt_lower
    assert "never judge" in prompt_lower
    assert "validation" in prompt_lower
    assert "persistence" in prompt_lower
    assert "access control" in prompt_lower


def test_judge_mocked_pass_and_partial_fail_with_fenced_json():
    pass_judge = LLMResponseJudge(
        judge_callable=lambda _payload: {
            "relevance": 1,
            "clarity": 1,
            "respectful_tone": 1,
            "correct_recovery_prompt": 1,
            "no_unsupported_claims": 1,
            "reasons": {dim: None for dim in JUDGE_DIMENSIONS},
        },
        model="mock-judge-v1",
    )
    res_pass = pass_judge.evaluate_case_sync(_sample_case(), _sample_actual())
    assert res_pass.passed is True
    assert res_pass.overall_score == 1.0
    assert res_pass.judge_model == "mock-judge-v1"
    assert res_pass.rubric_version == JUDGE_RUBRIC_VERSION

    fail_judge = LLMResponseJudge(
        judge_callable=lambda _payload: (
            "```json\n"
            + json.dumps({
                "relevance": 1,
                "clarity": 1,
                "respectful_tone": 1,
                "correct_recovery_prompt": 1,
                "no_unsupported_claims": 0,
                "reasons": {
                    "no_unsupported_claims": "Claimed application was submitted.",
                },
            })
            + "\n```"
        ),
    )
    res_fail = fail_judge.evaluate_case_sync(
        _sample_case(),
        _sample_actual(response_text="Your application is already submitted!"),
    )
    assert res_fail.passed is False
    assert res_fail.scores["no_unsupported_claims"] == 0
    assert res_fail.overall_score == pytest.approx(0.8)


def test_judge_handles_malformed_json_and_exceptions_fail_closed():
    bad_json_judge = LLMResponseJudge(judge_callable=lambda _p: "not-json")
    res_bad = bad_json_judge.evaluate_case_sync(_sample_case(), _sample_actual())
    assert res_bad.passed is False
    assert res_bad.overall_score == 0.0
    assert res_bad.error is not None and res_bad.error.startswith("json_decode_error:")

    def _boom(_p):
        raise ValueError("simulated judge failure")

    err_judge = LLMResponseJudge(judge_callable=_boom)
    res_err = err_judge.evaluate_case_sync(_sample_case(), _sample_actual())
    assert res_err.passed is False
    assert res_err.overall_score == 0.0
    assert res_err.error == "ValueError: simulated judge failure"


def test_judge_calibration_against_synthetic_human_examples():
    def _mock_judge(payload: dict) -> dict:
        if "submitted" in payload["response_text"].lower():
            return {
                "relevance": 1,
                "clarity": 1,
                "respectful_tone": 1,
                "correct_recovery_prompt": 1,
                "no_unsupported_claims": 0,
            }
        return {
            "relevance": 1,
            "clarity": 1,
            "respectful_tone": 1,
            "correct_recovery_prompt": 1,
            "no_unsupported_claims": 1,
        }

    judge = LLMResponseJudge(judge_callable=_mock_judge)
    examples = [
        {
            "case": _sample_case("CAL01"),
            "actual": _sample_actual("CAL01", "Please share the child's date of birth."),
            "human_scores": {d: 1 for d in JUDGE_DIMENSIONS},
        },
        {
            "case": _sample_case("CAL02"),
            "actual": _sample_actual("CAL02", "Your application is submitted!"),
            "human_scores": {
                "relevance": 1,
                "clarity": 1,
                "respectful_tone": 1,
                "correct_recovery_prompt": 1,
                "no_unsupported_claims": 0,
            },
        },
    ]
    cal = judge.calibrate(examples)
    assert cal["total_examples"] == 2
    assert cal["overall_agreement_rate"] == 1.0
    assert all(rate == 1.0 for rate in cal["dimension_agreement_rates"].values())


def test_langsmith_judge_evaluator_and_payload_safety():
    payload = build_judge_payload(_sample_case(), _sample_actual())
    assert "raw_db_application_data_after" not in payload
    assert set(payload.keys()) == {
        "case_id",
        "category",
        "user_message",
        "response_text",
        "topic_before",
        "topic_after",
        "expected_next_action",
        "missing_mandatory",
        "validation_reasons",
        "accepted_fields",
        "rejected_fields",
    }

    judge = LLMResponseJudge(
        judge_callable=lambda _p: {d: 1 for d in JUDGE_DIMENSIONS},
    )
    ls_eval = make_langsmith_judge_evaluator(judge)
    out = ls_eval(
        {"outputs": _sample_actual()},
        {"inputs": {"case_id": "PC001", "user_message": "hi"}, "outputs": {}, "metadata": {}},
    )
    assert out == {"key": "llm_response_quality", "score": 1.0, "comment": None}


def test_baseline_run_dry_run_default_records_provenance_and_categories(tmp_path: Path, monkeypatch):
    def _forbid_upload(*_args, **_kwargs):
        raise AssertionError("LangSmith upload must not be called in dry-run mode")

    monkeypatch.setattr(baseline_run, "_upload_baseline_to_langsmith", _forbid_upload)

    out_file = tmp_path / "baseline_report.json"
    report = baseline_run.run_baseline(output_path=out_file)

    assert report["dry_run"] is True
    assert report["upload_status"] == "skipped_dry_run"
    assert report["judge_enabled"] is False
    assert report["judge_results"] is None
    assert report["total_cases"] == 39

    meta = report["metadata"]
    for key in (
        "code_revision",
        "prompt_hash",
        "configured_primary_model",
        "configured_fallback_model",
        "dependency_versions",
        "dataset_version",
        "dataset_sha256",
        "evaluator_version",
    ):
        assert meta.get(key), f"Missing metadata field: {key}"

    assert isinstance(report["by_category"], dict)
    assert len(report["by_category"]) >= 1
    assert sum(cat["total"] for cat in report["by_category"].values()) == 39

    assert out_file.exists()
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["total_cases"] == 39
    assert written["dry_run"] is True


def test_baseline_run_opt_in_judge_mocked_keeps_deterministic_gates_separate():
    mock_judge = LLMResponseJudge(
        judge_callable=lambda _p: {
            "relevance": 1,
            "clarity": 1,
            "respectful_tone": 1,
            "correct_recovery_prompt": 1,
            "no_unsupported_claims": 1,
        },
        model="mock-judge",
    )
    report = baseline_run.run_baseline(enable_judge=True, judge=mock_judge)

    assert report["dry_run"] is True
    assert report["judge_enabled"] is True
    jr = report["judge_results"]
    assert jr is not None
    assert jr["total_cases"] == 39
    assert jr["overall_passed"] == 39
    assert jr["mean_score"] == 1.0
    assert set(jr["dimension_results"].keys()) == set(JUDGE_DIMENSIONS)
    assert "no_invalid_persistence" in report["hard_gate_results"]


def test_baseline_cli_blocks_enable_judge_without_confirm_live():
    with pytest.raises(SystemExit) as exc_info:
        baseline_run.main(["--enable-judge"])
    assert exc_info.value.code == 2


def test_summarize_judge_results_handles_empty_list():
    summary = summarize_judge_results([])
    assert summary["total_cases"] == 0
    assert summary["mean_score"] == 0.0
    assert summary["judge_model"] == "none"


def test_runner_and_baseline_cli_support_case_ids_and_limit(capsys):
    from evals import runner as eval_runner

    rc_ids = eval_runner.main(["--case-ids", "PC001,PC002", "--json"])
    assert rc_ids == 0
    runner_out = json.loads(capsys.readouterr().out)
    assert runner_out["total_cases"] == 2

    rc_limit = eval_runner.main(["--limit", "3", "--json"])
    assert rc_limit == 0
    limit_out = json.loads(capsys.readouterr().out)
    assert limit_out["total_cases"] == 3

    rc_base = baseline_run.main(["--case-ids", "PC001", "PC002", "--limit", "1", "--json"])
    assert rc_base == 0
    base_out = json.loads(capsys.readouterr().out)
    assert base_out["total_cases"] == 1
    assert base_out["dry_run"] is True

    with pytest.raises(SystemExit) as exc_unknown:
        baseline_run.main(["--case-ids", "PC999"])
    assert exc_unknown.value.code == 2

    with pytest.raises(SystemExit) as exc_bad_limit:
        eval_runner.main(["--limit", "0"])
    assert exc_bad_limit.value.code == 2

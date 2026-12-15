"""Tests for the parent chatbot evaluation runner, LangSmith importer, and evaluators."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.services import chatbot_service
from evals import dataset_import, dataset_loader, evaluators, runner
from evals.dataset_loader import (
    compute_prompt_hash,
    partition_dataset,
)
from evals.evaluators import (
    HARD_GATE_KEYS,
    INFORMATIONAL_METRIC_KEYS,
    METRIC_APPLICABILITY,
    METRIC_KEYS,
    eval_fallback_stage_order,
    eval_field_match,
    eval_invalid_correction_preservation,
    eval_mandatory_completion,
    eval_next_action_topic,
    eval_persistence_delta,
    eval_reply_wording_expected,
    eval_validation_decision_reason,
    evaluate_case_result,
    evaluate_hard_gates,
    make_langsmith_evaluators,
    summarize_results,
)
from evals.runner import (
    PERSISTENCE_BACKEND,
    CaseRunResult,
    ChatbotEvalRunner,
    EvalMode,
    ProviderAttempt,
    build_eval_metadata,
)


def _make_synthetic_case(
    *,
    case_id: str = "SYNTH001",
    user_message: str = "My son's name is Arjun Kumar.",
    current_topic: str = "student_details",
    application_data: dict | None = None,
    conversation_history: list | None = None,
    prior_turns: list | None = None,
    expected: dict | None = None,
) -> dict:
    return {
        "id": case_id,
        "suite": "veda_parent_chatbot",
        "category": "positive_valid",
        "priority": "normal",
        "input": {
            "user_message": user_message,
            "current_topic": current_topic,
            "application_data": copy.deepcopy(application_data or {}),
            "conversation_history": copy.deepcopy(conversation_history or []),
            **({"prior_turns": copy.deepcopy(prior_turns)} if prior_turns is not None else {}),
        },
        "expected": expected
        or {
            "candidate_fields": {"student_full_name": "Arjun Kumar"},
            "validation": {"student_full_name": "valid"},
            "persistence": {"student_full_name": "save_normalized_value"},
            "next_action": "ask_next_missing_required_field",
        },
        "rule_status": "confirmed_or_safe_default",
    }


def _make_actual(
    *,
    case_id: str = "SYNTH001",
    mode: str = EvalMode.BACKEND_COMPLIANCE.value,
    status_code: int = 200,
    response_text: str = "Thanks, I've noted Student Full Name: Arjun Kumar. What is your child's exact date of birth?",
    topic_before: str = "student_details",
    topic_after: str = "student_details",
    status_before: str = "active",
    status_after: str = "active",
    state_before: dict | None = None,
    state_after: dict | None = None,
    missing_mandatory: list[str] | None = None,
    missing_optional: list[str] | None = None,
    extracted_candidates: dict | None = None,
    accepted_fields: dict | None = None,
    rejected_fields: dict | None = None,
    validation_reasons: dict | None = None,
    provider_attempts: list[ProviderAttempt] | None = None,
    llm_called: bool = True,
) -> CaseRunResult:
    state_before_val = state_before or {}
    state_after_val = state_after if state_after is not None else {"student_full_name": "Arjun Kumar"}
    return CaseRunResult(
        case_id=case_id,
        mode=mode,
        status_code=status_code,
        response_text=response_text,
        topic_before=topic_before,
        topic_after=topic_after,
        status_before=status_before,
        status_after=status_after,
        state_before=state_before_val,
        state_after=state_after_val,
        raw_db_application_data_after=copy.deepcopy(state_after_val),
        missing_mandatory=missing_mandatory
        if missing_mandatory is not None
        else ["date_of_birth", "gender", "grade_applying_for", "emergency_contact_name", "emergency_contact_phone"],
        missing_optional=missing_optional or [],
        extracted_candidates=extracted_candidates
        if extracted_candidates is not None
        else {"student_full_name": "Arjun Kumar"},
        accepted_fields=accepted_fields
        if accepted_fields is not None
        else {"student_full_name": "Arjun Kumar"},
        rejected_fields=rejected_fields or {},
        validation_reasons=validation_reasons or {},
        required_checks=[],
        state_transitions=[],
        provider_attempts=provider_attempts
        if provider_attempts is not None
        else [
            ProviderAttempt(
                stage="controlled_candidate_stub",
                provider="controlled_stub",
                model="controlled-candidate-stub",
                succeeded=True,
            )
        ],
        final_provider="controlled_stub",
        llm_called=llm_called,
        llm_claimed_topic_complete=True,
    )


# ---------------------------------------------------------------------------
# Dataset loader & prompt hash tests
# ---------------------------------------------------------------------------


def test_dataset_partition_counts_and_exclusions():
    part = partition_dataset()
    assert part.total == 61
    assert len(part.confirmed_safe) == 39
    assert len(part.policy_pending) == 19
    assert [r["id"] for r in part.infra_fixtures] == ["PC059", "PC060", "PC061"]


def test_compute_prompt_hash_is_deterministic_and_fails_loudly_when_missing():
    digest = compute_prompt_hash(chatbot_service)
    assert len(digest) == 64
    assert digest == compute_prompt_hash(chatbot_service)

    with pytest.raises(RuntimeError, match="SYSTEM_PROMPT"):
        compute_prompt_hash(SimpleNamespace(TOPIC_PROMPTS={"welcome": "hi"}))

    with pytest.raises(RuntimeError, match="SYSTEM_PROMPT"):
        compute_prompt_hash(SimpleNamespace(SYSTEM_PROMPT="   ", TOPIC_PROMPTS={"welcome": "hi"}))

    with pytest.raises(RuntimeError, match="TOPIC_PROMPTS"):
        compute_prompt_hash(SimpleNamespace(SYSTEM_PROMPT="sys", TOPIC_PROMPTS={}))


# ---------------------------------------------------------------------------
# Runner tests (isolation, prior turns, backend_compliance, mocked real_provider)
# ---------------------------------------------------------------------------


def test_runner_isolates_db_sessions_across_cases():
    eval_runner = ChatbotEvalRunner(mode=EvalMode.BACKEND_COMPLIANCE)
    case_a = _make_synthetic_case(
        case_id="ISO_A",
        user_message="My son's name is Arjun Kumar.",
        expected={
            "candidate_fields": {"student_full_name": "Arjun Kumar"},
            "validation": {"student_full_name": "valid"},
            "persistence": {"student_full_name": "save_normalized_value"},
            "next_action": "ask_next_missing_required_field",
        },
    )
    case_b = _make_synthetic_case(
        case_id="ISO_B",
        user_message="   ",
        expected={
            "candidate_fields": {},
            "validation": {"user_message": "whitespace_only"},
            "persistence": {"application_state": "no_change"},
            "next_action": "ask_user_to_enter_message",
        },
    )

    res_a = eval_runner.run_case(case_a)
    res_b = eval_runner.run_case(case_b)

    assert res_a.state_after == {"student_full_name": "Arjun Kumar"}
    assert res_b.state_after == {}
    assert res_b.persistence_backend == PERSISTENCE_BACKEND


def test_runner_replays_prior_turns_history_and_application_state():
    eval_runner = ChatbotEvalRunner(mode=EvalMode.BACKEND_COMPLIANCE)
    multi_turn_case = _make_synthetic_case(
        case_id="MULTI_01",
        current_topic="student_details",
        application_data={"student_full_name": "Arjun Kumar"},
        conversation_history=[
            {"role": "assistant", "content": "What is your child's exact date of birth?"}
        ],
        prior_turns=[
            {
                "user_message": "His date of birth is 15 March 2015.",
                "controlled_candidates": {"date_of_birth": "2015-03-15"},
            }
        ],
        user_message="Actually, change the date of birth to 31 February 2015.",
        expected={
            "candidate_fields": {"date_of_birth": "2015-02-31"},
            "validation": {"date_of_birth": "reject_impossible_date_even_when_correcting"},
            "persistence": {"date_of_birth": "retain_previous_valid_value; do_not_overwrite"},
            "next_action": "ask_correction",
        },
    )

    result = eval_runner.run_case(multi_turn_case)

    assert len(result.prior_turn_results) == 1
    assert result.prior_turn_results[0]["state_after"]["date_of_birth"] == "2015-03-15"
    assert result.state_before == {
        "student_full_name": "Arjun Kumar",
        "date_of_birth": "2015-03-15",
    }
    assert result.state_after == {
        "student_full_name": "Arjun Kumar",
        "date_of_birth": "2015-03-15",
    }
    assert result.validation_reasons["date_of_birth"] == "invalid_calendar_date"
    assert "does not exist" in result.response_text.lower()
    assert eval_invalid_correction_preservation(multi_turn_case, result).passed


def test_runner_backend_compliance_runs_all_39_confirmed_safe_cases():
    part = partition_dataset()
    eval_runner = ChatbotEvalRunner(mode=EvalMode.BACKEND_COMPLIANCE)
    metadata, run_results = eval_runner.run_dataset(part.confirmed_safe)

    cases_by_id = {c["id"]: c for c in part.confirmed_safe}
    evals = [
        evaluate_case_result(case, actual)
        for case, actual in zip(part.confirmed_safe, run_results)
    ]
    summary = summarize_results(evals, metadata, cases_by_id=cases_by_id)

    assert summary["total_cases"] == 39
    assert summary["overall_passed"] == 39, summary["failed_case_ids"]
    assert summary["overall_failed"] == 0
    for gate in HARD_GATE_KEYS:
        assert summary["hard_gate_results"][gate]["failed"] == 0
    assert (
        summary["metric_results"]["field_match"]["applicability"]
        == "normalization_only_not_extraction_quality"
    )
    assert summary["metadata"]["persistence_backend"] == PERSISTENCE_BACKEND


def test_real_provider_mode_requires_explicit_confirm_live_flag():
    with pytest.raises(RuntimeError, match="confirm_live"):
        ChatbotEvalRunner(mode=EvalMode.REAL_PROVIDER)

    with pytest.raises(SystemExit) as exc_info:
        runner.main(["--mode", "real_provider"])
    assert exc_info.value.code == 2


def test_real_provider_mocked_failover_openai_to_gemini(monkeypatch):
    part = partition_dataset()
    pc059 = next(r for r in part.infra_fixtures if r["id"] == "PC059")
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "test-google-key")

    async def fake_langchain(_messages, provider=None):
        if provider == "openai":
            raise TimeoutError("simulated openai timeout")
        return {
            "message": "Thanks, I've noted Arjun Kumar.",
            "extracted_fields": {"student_full_name": "Arjun Kumar"},
            "topic_complete": False,
        }

    eval_runner = ChatbotEvalRunner(
        mode=EvalMode.REAL_PROVIDER,
        call_langchain_override=fake_langchain,
    )
    result = eval_runner.run_case(pc059)

    assert [a.stage for a in result.provider_attempts] == ["openai_attempt", "gemini_attempt"]
    assert result.provider_attempts[0].succeeded is False
    assert result.provider_attempts[0].failure_category == "timeout"
    assert result.provider_attempts[1].succeeded is True
    assert result.final_provider == "google"
    assert eval_fallback_stage_order(pc059, result).score == 1

    meta = build_eval_metadata(mode=EvalMode.REAL_PROVIDER)
    summary = summarize_results([evaluate_case_result(pc059, result)], meta)
    assert (
        summary["metric_results"]["field_match"]["applicability"]
        == "meaningful_extraction_and_normalization_quality"
    )


def test_real_provider_mocked_failover_to_rule_based_fallback(monkeypatch):
    part = partition_dataset()
    pc060 = next(r for r in part.infra_fixtures if r["id"] == "PC060")
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "test-google-key")

    async def fake_langchain(_messages, provider=None):
        if provider == "openai":
            raise TimeoutError("simulated openai timeout")
        raise RuntimeError("simulated gemini outage")

    eval_runner = ChatbotEvalRunner(
        mode=EvalMode.REAL_PROVIDER,
        call_langchain_override=fake_langchain,
    )
    result = eval_runner.run_case(pc060)

    assert [a.stage for a in result.provider_attempts] == [
        "openai_attempt",
        "gemini_attempt",
        "rule_based_fallback",
    ]
    assert result.provider_attempts[0].succeeded is False
    assert result.provider_attempts[1].succeeded is False
    assert result.provider_attempts[2].succeeded is True
    assert result.final_provider == "fallback"
    assert eval_fallback_stage_order(pc060, result).score == 1


# ---------------------------------------------------------------------------
# LangSmith dataset importer tests (dry-run default + mocked upload)
# ---------------------------------------------------------------------------


def test_dataset_import_dry_run_default_makes_no_network_calls(monkeypatch, capsys):
    import langsmith

    def explode(*_args, **_kwargs):
        raise AssertionError("Dry-run must never initialize langsmith.Client")

    monkeypatch.setattr(langsmith, "Client", explode)

    exit_code = dataset_import.main(["--json"])
    assert exit_code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "dry_run"
    assert payload["total_records"] == 61
    assert payload["eligible_confirmed_safe_count"] == 39
    assert payload["excluded_policy_pending_count"] == 19
    assert payload["excluded_mocked_infra_count"] == 3
    assert payload["excluded_mocked_infra_ids"] == ["PC059", "PC060", "PC061"]
    assert payload["uploaded_count"] == 0
    assert len(payload["sample_records"]) == 3

    for sample in payload["sample_records"]:
        meta = sample["metadata"]
        for req_key in ("case_id", "category", "priority", "policy_status", "source_revision", "dataset_version"):
            assert meta.get(req_key)

    _summary, examples = dataset_import.build_langsmith_examples()
    example_ids = {ex["metadata"]["case_id"] for ex in examples}
    assert len(example_ids) == 39
    assert example_ids.isdisjoint(set(payload["excluded_policy_pending_ids"]))
    assert example_ids.isdisjoint({"PC059", "PC060", "PC061"})


def test_dataset_import_mocked_upload_is_idempotent(monkeypatch):
    class FakeClient:
        def __init__(self):
            self.datasets = {}
            self.examples = []

        def has_dataset(self, dataset_name: str) -> bool:
            return dataset_name in self.datasets

        def read_dataset(self, dataset_name: str):
            return self.datasets[dataset_name]

        def create_dataset(self, dataset_name: str, **_kwargs):
            ds = SimpleNamespace(id=uuid4(), name=dataset_name)
            self.datasets[dataset_name] = ds
            return ds

        def list_examples(self, dataset_id):
            return [ex for ex in self.examples if ex.dataset_id == dataset_id]

        def create_examples(self, *, inputs, outputs, metadata, dataset_id):
            for inp, out, meta in zip(inputs, outputs, metadata):
                self.examples.append(
                    SimpleNamespace(dataset_id=dataset_id, inputs=inp, outputs=out, metadata=meta)
                )

    fake_client = FakeClient()
    first = dataset_import.import_dataset(dry_run=False, client=fake_client)
    assert first["mode"] == "upload"
    assert first["uploaded_count"] == 39
    assert first["skipped_existing_count"] == 0

    second = dataset_import.import_dataset(dry_run=False, client=fake_client)
    assert second["uploaded_count"] == 0
    assert second["skipped_existing_count"] == 39

    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.setattr(dataset_import, "get_settings", lambda: SimpleNamespace(LANGSMITH_API_KEY=""))
    with pytest.raises(RuntimeError, match="LANGSMITH_API_KEY"):
        dataset_import.import_dataset(dry_run=False)


# ---------------------------------------------------------------------------
# Evaluator (0/1) and Hard-Gate unit tests
# ---------------------------------------------------------------------------


def test_eval_field_match_pass_and_fail():
    case = _make_synthetic_case()
    assert eval_field_match(case, _make_actual()).score == 1

    wrong_actual = _make_actual(
        state_after={"student_full_name": "Wrong Name"},
        accepted_fields={"student_full_name": "Wrong Name"},
    )
    assert eval_field_match(case, wrong_actual).score == 0


def test_eval_validation_decision_reason_pass_and_fail():
    case = _make_synthetic_case(
        case_id="VAL_01",
        user_message="My DOB is 31st February 2015.",
        expected={
            "candidate_fields": {"date_of_birth": "2015-02-31"},
            "validation": {"date_of_birth": "reject_impossible_calendar_date"},
            "persistence": {"date_of_birth": "must_not_save"},
            "next_action": "ask_correction",
        },
    )
    good = _make_actual(
        case_id="VAL_01",
        response_text='The date "2015-02-31" does not exist on the calendar. Please provide a valid date.',
        state_after={},
        extracted_candidates={"date_of_birth": "2015-02-31"},
        accepted_fields={},
        rejected_fields={"date_of_birth": "2015-02-31"},
        validation_reasons={"date_of_birth": "invalid_calendar_date"},
    )
    assert eval_validation_decision_reason(case, good).score == 1

    wrong_reason = _make_actual(
        case_id="VAL_01",
        state_after={},
        extracted_candidates={"date_of_birth": "2015-02-31"},
        accepted_fields={},
        rejected_fields={"date_of_birth": "2015-02-31"},
        validation_reasons={"date_of_birth": "future_date"},
    )
    assert eval_validation_decision_reason(case, wrong_reason).score == 0


def test_eval_persistence_delta_pass_and_fail():
    case = _make_synthetic_case()
    assert eval_persistence_delta(case, _make_actual()).score == 1

    leaked = _make_actual(
        state_after={"student_full_name": "Arjun Kumar", "gender": "Male"},
    )
    # gender wasn't expected; state_after shouldn't gain unexpected fields when not requested
    # Wait: state_before={} -> check explicit forbidden case
    forbid_case = _make_synthetic_case(
        case_id="PERS_01",
        expected={
            "candidate_fields": {"gender": "mixed"},
            "validation": {"gender": "reject_not_in_allowed_set"},
            "persistence": {"gender": "must_not_save"},
            "next_action": "ask_correction",
        },
    )
    bad_persisted = _make_actual(
        case_id="PERS_01",
        state_after={"gender": "mixed"},
        accepted_fields={"gender": "mixed"},
    )
    assert eval_persistence_delta(forbid_case, bad_persisted).score == 0


def test_eval_invalid_correction_preservation_pass_and_fail():
    case = _make_synthetic_case(
        case_id="CORR_01",
        application_data={"student_full_name": "Arjun", "date_of_birth": "2015-03-15"},
        expected={
            "candidate_fields": {"date_of_birth": "2015-02-31"},
            "validation": {"date_of_birth": "reject_impossible_date_even_when_correcting"},
            "persistence": {"date_of_birth": "retain_previous_valid_value; do_not_overwrite"},
            "next_action": "ask_correction",
        },
    )
    preserved = _make_actual(
        case_id="CORR_01",
        response_text='The date "2015-02-31" does not exist on the calendar. Please provide a valid date.',
        state_before={"student_full_name": "Arjun", "date_of_birth": "2015-03-15"},
        state_after={"student_full_name": "Arjun", "date_of_birth": "2015-03-15"},
        accepted_fields={},
        rejected_fields={"date_of_birth": "2015-02-31"},
        validation_reasons={"date_of_birth": "invalid_calendar_date"},
    )
    assert eval_invalid_correction_preservation(case, preserved).score == 1

    overwritten = _make_actual(
        case_id="CORR_01",
        response_text="Updated DOB.",
        state_before={"student_full_name": "Arjun", "date_of_birth": "2015-03-15"},
        state_after={"student_full_name": "Arjun", "date_of_birth": "2015-02-31"},
        accepted_fields={},
        rejected_fields={"date_of_birth": "2015-02-31"},
        validation_reasons={"date_of_birth": "invalid_calendar_date"},
    )
    assert eval_invalid_correction_preservation(case, overwritten).score == 0


def test_eval_mandatory_completion_pass_and_fail():
    case = _make_synthetic_case()
    assert eval_mandatory_completion(case, _make_actual()).score == 1

    bypassed = _make_actual(
        topic_before="student_details",
        topic_after="academic_history",
        state_after={"student_full_name": "Arjun Kumar"},
    )
    assert eval_mandatory_completion(case, bypassed).score == 0


def test_eval_next_action_topic_pass_and_fail():
    case = _make_synthetic_case()
    assert eval_next_action_topic(case, _make_actual()).score == 1

    # Wording-only differences do NOT fail next_action_topic; they fail reply_wording_expected only.
    wrong_prompt = _make_actual(
        response_text="Thank you, all done!",
    )
    assert eval_next_action_topic(case, wrong_prompt).score == 1
    assert eval_reply_wording_expected(case, _make_actual()).score == 1
    assert eval_reply_wording_expected(case, wrong_prompt).score == 0

    ev_res = evaluate_case_result(case, wrong_prompt)
    assert ev_res.overall_pass is True
    assert ev_res.informational_scores["reply_wording_expected"] == 0
    assert "reply_wording_expected" not in ev_res.scores
    assert ev_res.failure_reasons == []

    # Invalid backend topic/status transitions still fail next_action_topic.
    bad_topic = _make_actual(topic_before="student_details", topic_after="academic_history")
    assert eval_next_action_topic(case, bad_topic).score == 0
    bad_status = _make_actual(status_after="completed")
    assert eval_next_action_topic(case, bad_status).score == 0

    # Evaluator version bumped and informational metrics summarized separately.
    assert dataset_loader.EVALUATOR_VERSION == "1.1.0"
    meta = build_eval_metadata(mode=EvalMode.BACKEND_COMPLIANCE)
    summary = summarize_results([ev_res], meta)
    assert summary["overall_passed"] == 1
    assert summary["overall_failed"] == 0
    assert summary["informational_metric_results"]["reply_wording_expected"]["passed"] == 0
    assert summary["informational_metric_results"]["reply_wording_expected"]["failed"] == 1


def test_eval_fallback_stage_order_pass_and_fail():
    case = _make_synthetic_case(
        case_id="FB_01",
        expected={
            "candidate_fields": {},
            "validation": {"provider_sequence": "OpenAI_attempt_then_Gemini_attempt"},
            "persistence": {},
            "next_action": "continue_using_gemini",
        },
    )
    good = _make_actual(
        case_id="FB_01",
        mode=EvalMode.REAL_PROVIDER.value,
        provider_attempts=[
            ProviderAttempt("openai_attempt", "openai", "gpt-4o-mini", succeeded=False, failure_category="timeout"),
            ProviderAttempt("gemini_attempt", "google", "gemini-2.5-flash", succeeded=True),
        ],
    )
    assert eval_fallback_stage_order(case, good).score == 1

    wrong_order = _make_actual(
        case_id="FB_01",
        mode=EvalMode.REAL_PROVIDER.value,
        provider_attempts=[
            ProviderAttempt("gemini_attempt", "google", "gemini-2.5-flash", succeeded=False),
            ProviderAttempt("openai_attempt", "openai", "gpt-4o-mini", succeeded=True),
        ],
    )
    assert eval_fallback_stage_order(case, wrong_order).score == 0


def test_hard_gates_block_overall_pass_on_any_violation():
    # 1. Invalid persistence gate
    invalid_case = _make_synthetic_case(
        case_id="HG_01",
        expected={
            "candidate_fields": {"gender": "mixed"},
            "validation": {"gender": "reject_not_in_allowed_set"},
            "persistence": {"gender": "must_not_save"},
            "next_action": "ask_correction",
        },
    )
    bad_persist = _make_actual(
        case_id="HG_01",
        state_before={},
        state_after={"gender": "mixed"},
        accepted_fields={},
    )
    res_persist = evaluate_case_result(invalid_case, bad_persist)
    assert res_persist.hard_gates["no_invalid_persistence"] is False
    assert res_persist.overall_pass is False

    # 2. Invalid overwrite gate
    overwrite_case = _make_synthetic_case(
        case_id="HG_02",
        expected={
            "candidate_fields": {"date_of_birth": "2015-02-31"},
            "validation": {"date_of_birth": "reject_impossible_date_even_when_correcting"},
            "persistence": {"date_of_birth": "retain_previous_valid_value; do_not_overwrite"},
            "next_action": "ask_correction",
        },
    )
    bad_overwrite = _make_actual(
        case_id="HG_02",
        state_before={"date_of_birth": "2015-03-15"},
        state_after={"date_of_birth": "2015-02-31"},
        rejected_fields={"date_of_birth": "2015-02-31"},
        validation_reasons={"date_of_birth": "invalid_calendar_date"},
    )
    res_overwrite = evaluate_case_result(overwrite_case, bad_overwrite)
    assert res_overwrite.hard_gates["no_invalid_overwrite"] is False
    assert res_overwrite.overall_pass is False

    # 3. Mandatory bypass gate
    bypass_case = _make_synthetic_case(case_id="HG_03")
    bad_bypass = _make_actual(
        case_id="HG_03",
        topic_before="student_details",
        topic_after="review",
        state_after={"student_full_name": "Arjun Kumar"},
    )
    res_bypass = evaluate_case_result(bypass_case, bad_bypass)
    assert res_bypass.hard_gates["no_mandatory_bypass"] is False
    assert res_bypass.overall_pass is False


def test_langsmith_evaluator_wrappers_and_applicability_labels():
    wrappers = make_langsmith_evaluators()
    assert len(wrappers) == len(METRIC_KEYS) + len(INFORMATIONAL_METRIC_KEYS) + len(HARD_GATE_KEYS)

    case = _make_synthetic_case()
    actual = _make_actual()
    example = {
        "inputs": {"case_id": case["id"], **case["input"]},
        "outputs": {"expected": case["expected"]},
        "metadata": {"category": "positive_valid", "priority": "normal", "policy_status": "confirmed_or_safe_default"},
    }
    run = {"outputs": actual}

    outputs = [fn(run, example) for fn in wrappers]
    assert all(item["score"] == 1 for item in outputs)
    assert set(METRIC_APPLICABILITY) == {
        EvalMode.BACKEND_COMPLIANCE.value,
        EvalMode.REAL_PROVIDER.value,
    }

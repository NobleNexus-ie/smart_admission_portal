"""Mocked multi-turn agent-eval tests: plumbing, state carryover, final_state_match, no live calls.

Note: Mocked tests use ``ScriptedFakeModel`` to verify multi-turn harness plumbing,
thread carryover, validation, persistence, and scoring; they do NOT prove live LLM behaviour.
"""
from __future__ import annotations

import copy
import dataclasses

import pytest

from evals.dataset_loader import partition_dataset
from evals.evaluators import INFORMATIONAL_METRIC_KEYS
from evals.multiturn_eval import (
    DEFAULT_MULTITURN_DATASET,
    MockedMultiTurnAgentRunner,
    RealMultiTurnAgentRunner,
    estimate_multiturn_pre_run_cost_usd,
    eval_final_state_match,
    run_multiturn_eval,
    score_multiturn_case,
)


def test_multiturn_dataset_loads_with_existing_loader():
    part = partition_dataset(DEFAULT_MULTITURN_DATASET)
    assert part.total == 7
    assert len(part.confirmed_safe) == 7
    assert part.policy_pending == []
    assert part.infra_fixtures == []
    assert [c["id"] for c in part.confirmed_safe] == [
        "MT001a", "MT001b", "MT002", "MT003", "MT004", "MT005", "MT006",
    ]
    for case in part.confirmed_safe:
        turns = case["input"]["turns"]
        assert len(turns) >= 2
        for turn in turns:
            assert "user_message" in turn
            assert "expected" in turn
        assert "final_state" in case["expected"]


def test_multiturn_all_cases_mocked_pass():
    """Mocked run verifies harness plumbing and state carryover only, NOT live LLM behaviour."""
    cases = partition_dataset(DEFAULT_MULTITURN_DATASET).confirmed_safe
    runner = MockedMultiTurnAgentRunner()
    for case in cases:
        run_res = runner.run_case(case)
        scored = score_multiturn_case(case, run_res)
        assert scored["overall_pass"] is True, (
            f"{case['id']} failed: {scored['failure_reasons']}"
        )
        assert scored["final_state_match"] == 1
        assert len(scored["turns"]) == len(case["input"]["turns"])
        for t in scored["turns"]:
            assert t["overall_pass"] is True


def test_case_a_variants_normal_vs_shadow_thread_difference():
    cases = {
        c["id"]: c for c in partition_dataset(DEFAULT_MULTITURN_DATASET).confirmed_safe
    }
    runner = MockedMultiTurnAgentRunner()

    normal_res = runner.run_case(cases["MT001a"])
    shadow_res = runner.run_case(cases["MT001b"])

    assert normal_res.thread_mode == "reseed_from_history"
    assert shadow_res.thread_mode == "persistent_thread"

    # Normal variant reseeds Turn 2 from committed conversation_history (contains legacy hint).
    assert any(
        "spell out the month" in msg.lower()
        for msg in normal_res.turn_thread_contents_before[1]
    )
    # Shadow-style variant keeps only the agent thread (no legacy "spell out the month" suffix).
    assert all(
        "spell out the month" not in msg.lower()
        for msg in shadow_res.turn_thread_contents_before[1]
    )

    assert normal_res.final_state_after["date_of_birth"] == "2015-06-05"
    assert shadow_res.final_state_after["date_of_birth"] == "2015-06-05"
    assert normal_res.final_awaiting_field == "gender"
    assert shadow_res.final_awaiting_field == "gender"


def test_final_state_match_scores_zero_on_wrong_expected_state():
    """Plumbing test: deliberately wrong expected final state must score final_state_match == 0."""
    case = partition_dataset(DEFAULT_MULTITURN_DATASET).confirmed_safe[0]
    run_res = MockedMultiTurnAgentRunner().run_case(case)

    wrong_case = copy.deepcopy(case)
    wrong_case["expected"]["final_state"]["application_data"]["date_of_birth"] = "2015-01-01"
    wrong_case["expected"]["final_state"]["awaiting_field"] = "nationality"
    wrong_case["expected"]["final_state"]["current_topic"] = "academic_history"

    metric = eval_final_state_match(wrong_case, run_res)
    assert metric.score == 0
    assert metric.passed is False
    assert metric.reason is not None and "date_of_birth" in repr(metric.reason)

    scored = score_multiturn_case(wrong_case, run_res)
    assert scored["final_state_match"] == 0
    assert scored["overall_pass"] is False


def test_repeated_identical_turn_message_handled_by_turn_index():
    """Repeating the exact same user_message across turns runs cleanly by turn index."""
    repeated_case = {
        "id": "MT_REPEAT_TEST",
        "suite": "veda_agent_multiturn",
        "category": "multi_turn_clarification",
        "priority": "high",
        "rule_status": "confirmed_or_safe_default",
        "input": {
            "current_topic": "student_details",
            "application_data": {
                "student_full_name": "Tara Test",
                "_awaiting_field": "date_of_birth",
            },
            "conversation_history": [
                {"role": "assistant", "content": "What is your child's date of birth?"}
            ],
            "status": "active",
            "thread_mode": "persistent_thread",
            "turns": [
                {
                    "user_message": "05-06-2015",
                    "controlled_candidates": {"date_of_birth": "05-06-2015"},
                    "expected": {
                        "candidate_fields": {"date_of_birth": "ambiguous_day_month_order"},
                        "validation": {"date_of_birth": "ambiguous_day_month_order"},
                        "persistence": {"date_of_birth": "do_not_save"},
                        "next_action": "ask_clarification",
                    },
                },
                {
                    "user_message": "05-06-2015",
                    "controlled_candidates": {"date_of_birth": "05-06-2015"},
                    "expected": {
                        "candidate_fields": {"date_of_birth": "ambiguous_day_month_order"},
                        "validation": {"date_of_birth": "ambiguous_day_month_order"},
                        "persistence": {"date_of_birth": "do_not_save"},
                        "next_action": "ask_clarification",
                    },
                },
            ],
        },
        "expected": {
            "final_state": {
                "application_data": {"student_full_name": "Tara Test"},
                "current_topic": "student_details",
                "awaiting_field": "date_of_birth",
            }
        },
    }
    run_res = MockedMultiTurnAgentRunner().run_case(repeated_case)
    assert len(run_res.turn_results) == 2
    assert run_res.turn_results[0].agent_invoked is True
    assert run_res.turn_results[1].agent_invoked is True
    scored = score_multiturn_case(repeated_case, run_res)
    assert scored["overall_pass"] is True
    assert scored["final_state_match"] == 1


def test_real_runner_requires_confirm_live_and_no_scripted_model():
    with pytest.raises(RuntimeError, match="confirm_live"):
        RealMultiTurnAgentRunner()
    with pytest.raises(RuntimeError, match="confirm-live"):
        run_multiturn_eval(agent_model="real", confirm_live=False)
    assert not hasattr(RealMultiTurnAgentRunner, "script_factory")


def test_cost_estimate_scales_with_turns_and_repeats():
    cases = partition_dataset(DEFAULT_MULTITURN_DATASET).confirmed_safe
    c1 = estimate_multiturn_pre_run_cost_usd(cases, 1, "gpt-4o-mini")
    c5 = estimate_multiturn_pre_run_cost_usd(cases, 5, "gpt-4o-mini")
    assert c1 > 0
    assert c5 == pytest.approx(c1 * 5)


def test_informational_wording_excluded_from_pass_fail():
    case = copy.deepcopy(partition_dataset(DEFAULT_MULTITURN_DATASET).confirmed_safe[3])  # MT003
    run_res = MockedMultiTurnAgentRunner().run_case(case)
    # Force an adversarial reply wording on turn 1 that fails reply_wording_expected
    broken_turns = list(run_res.turn_results)
    broken_turns[0] = dataclasses.replace(broken_turns[0], response_text="Okay!")
    modified_res = dataclasses.replace(run_res, turn_results=broken_turns)

    scored = score_multiturn_case(case, modified_res)
    assert scored["turns"][0]["informational_scores"]["reply_wording_expected"] == 0
    for info_key in INFORMATIONAL_METRIC_KEYS:
        assert info_key not in scored["turns"][0]["scores"]
    assert scored["overall_pass"] is True


def test_run_multiturn_eval_mocked_report_summary():
    report = run_multiturn_eval(agent_model="mocked")
    assert report["agent_model_mode"] == "mocked"
    assert report["mocked_disclaimer"] is not None
    assert report["cases_run"] == 7
    assert report["runs_completed"] == 7
    assert report["runs_passed"] == 7
    assert report["final_state_match_passed"] == 7
    assert report["failures"] == []
    assert report["agent_fallbacks_to_legacy"] == 0
    assert report["agent_fallback_case_ids"] == []


def test_multiturn_eval_reports_agent_fallbacks_mocked(monkeypatch):
    from evals.multiturn_eval import format_multiturn_text_report
    from app.agent import agent as agent_mod

    clean_report = run_multiturn_eval(agent_model="mocked", case_ids=["MT001a"])
    assert clean_report["agent_fallbacks_to_legacy"] == 0
    assert clean_report["agent_fallback_case_ids"] == []
    assert "Agent fallbacks to legacy: 0" in format_multiturn_text_report(clean_report)

    orig_run_agent_turn = agent_mod.run_agent_turn

    async def fail_turn_one(ctx, session_id, prior_history, **kw):
        if ctx.user_message == "05-06-2015":
            raise RuntimeError("simulated turn 1 crash")
        return await orig_run_agent_turn(ctx, session_id, prior_history, **kw)

    monkeypatch.setattr(agent_mod, "run_agent_turn", fail_turn_one)
    fb_report = run_multiturn_eval(agent_model="mocked", case_ids=["MT001a"])
    assert fb_report["agent_fallbacks_to_legacy"] == 1
    assert fb_report["agent_fallback_case_ids"] == ["MT001a"]
    assert fb_report["agent_fallback_counts_by_case"] == {"MT001a": 1}
    assert fb_report["runs"][0]["agent_fallbacks_to_legacy"] == 1
    assert fb_report["runs"][0]["agent_fallback_turns"] == [1]
    assert fb_report["runs"][0]["turns"][0]["agent_failed"] is True
    assert fb_report["runs"][0]["turns"][1]["agent_failed"] is False
    txt = format_multiturn_text_report(fb_report)
    assert "Agent fallbacks to legacy: 1 (cases=['MT001a'])" in txt


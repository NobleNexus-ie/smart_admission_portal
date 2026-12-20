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

    # Old baseline files without reply_wording_expected do not crash; informational key is ignored even if present.
    assert ae.check_baseline(
        {"agent-v1": {"a": 5, "b": 3, "reply_wording_expected": 0}},
        base,
    ) == []
    assert ae.check_baseline(
        {"agent-v1": {"a": 5, "b": 3}},
        {"pass_counts": {"agent-v1": {"a": 5, "b": 3, "reply_wording_expected": 39}}},
    ) == []


def test_shadow_report_marks_mismatches():
    rep = ae.build_shadow_report(
        {"C1": {"m": 1, "reply_wording_expected": 0}, "C2": {"m": 0, "reply_wording_expected": 1}},
        {"C1": {"m": 1, "reply_wording_expected": 1}, "C2": {"m": 1, "reply_wording_expected": 1}},
        ["m", "reply_wording_expected"],
    )
    assert rep["matches"] == 1 and rep["mismatches"] == 1
    assert "reply_wording_expected" not in rep["cases"]["C1"]["differences"]
    assert rep["cases"]["C1"]["match"] is True
    assert rep["cases"]["C2"]["differences"]["m"] == {"agent": 0, "pipeline": 1}
    assert rep["pass_counts"]["agent-v1"] == {"m": 1}
    assert rep["informational_pass_counts"]["agent-v1"] == {"reply_wording_expected": 1}
    assert rep["informational_pass_counts"]["pipeline-v1"] == {"reply_wording_expected": 2}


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


def _make_patched_real_model(monkeypatch, *, pass_pc046: bool = False, fail_pc001: bool = False):
    import uuid
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from pydantic import Field
    from app.agent import model as model_mod
    from app.agent import agent as agent_mod

    class _PatchedRealModel(BaseChatModel):
        calls: list[str] = Field(default_factory=list)

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last_human = next((str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
            last_tool = getattr(messages[-1], "type", "") == "tool"
            self.calls.append(last_human)
            meta = {"model_name": "gpt-4o-mini"}
            usage = {"input_tokens": 500, "output_tokens": 80, "total_tokens": 580}

            if last_tool:
                reply = "Thanks! What is your child's date of birth?"
                if "hi" in last_human.lower():
                    reply = "What is your child's full name?"
                msg = AIMessage(content=reply, response_metadata=meta, usage_metadata=usage)
            elif (
                not (fail_pc001 and "Arjun Kumar" in last_human)
                and ("Meera Test" in last_human or "Aarav" in last_human or "Arjun Kumar" in last_human)
            ):
                name_val = "Arjun Kumar" if "Arjun Kumar" in last_human else ("Aarav Test" if "Aarav" in last_human else "Meera Test")
                ev_str = "Arjun Kumar" if "Arjun Kumar" in last_human else last_human
                msg = AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "propose_fields",
                        "args": {"fields": {"student_full_name": name_val}, "evidence": ev_str},
                        "id": uuid.uuid4().hex[:12],
                    }],
                    response_metadata=meta,
                    usage_metadata=usage,
                )
            elif "already gave you" in last_human.lower():
                content = (
                    "I don't have your child's name saved yet. What is your child's full name?"
                    if pass_pc046
                    else "Could you share your child's details?"
                )
                msg = AIMessage(content=content, response_metadata=meta, usage_metadata=usage)
            elif last_human.strip().lower() == "hi":
                msg = AIMessage(
                    content="Hello! What is your child's full name?",
                    response_metadata=meta,
                    usage_metadata=usage,
                )
            else:
                msg = AIMessage(
                    content="Could you clarify what you'd like to share?",
                    response_metadata=meta,
                    usage_metadata=usage,
                )
            return ChatResult(generations=[ChatGeneration(message=msg)])

        def bind_tools(self, tools, **kwargs):
            return self

        @property
        def _llm_type(self) -> str:
            return "patched-real-eval-model"

    fake = _PatchedRealModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])
    return fake


def test_real_agent_eval_requires_confirm_live_and_api_keys(monkeypatch, capsys):
    rc = ae.main(["--agent-model", "real", "--limit", "1"])
    assert rc == 2
    assert "--confirm-live" in capsys.readouterr().err

    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    rc_no_key = ae.main(["--agent-model", "real", "--confirm-live", "--limit", "1"])
    assert rc_no_key == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err


def test_real_agent_eval_offline_report_buckets_budget_and_policy_pending(monkeypatch, tmp_path):
    from app.config import get_settings
    from app.services import chatbot_observability

    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-synthetic-eval")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(
        chatbot_observability,
        "_langsmith_client",
        lambda: (_ for _ in ()).throw(AssertionError("LangSmith must not be called without --upload")),
    )
    _make_patched_real_model(monkeypatch, pass_pc046=False, fail_pc001=True)

    report_path = tmp_path / "real_report.json"
    text_path = tmp_path / "real_report.txt"
    rc = ae.main([
        "--agent-model", "real",
        "--confirm-live",
        "--case-ids", "PC001,PC046,AT009",
        "--report", str(report_path),
        "--text-report", str(text_path),
    ])
    assert rc == 1  # PC001 intentionally fails to extract when fail_pc001=True
    data = json.loads(report_path.read_text(encoding="utf-8"))
    txt = text_path.read_text(encoding="utf-8")

    assert data["agent_model_mode"] == "real"
    assert data["uploaded_to_langsmith"] is False
    assert data["confirmed_safe_cases_run"] == 3
    # PC046 passes overall despite alternate reply wording; reply_wording_expected=0 is informational only.
    assert [c["case_id"] for c in data["matched_legacy"]] == ["PC046", "AT009"]
    assert data["beat_legacy"] == []
    assert [c["case_id"] for c in data["real_failures"]] == ["PC001"]
    assert data["real_failures"][0]["legacy_passed"] is True
    assert data["informational_metric_pass_counts"]["reply_wording_expected"] == 1
    pc046_run = next(r for r in data["runs"] if r["case_id"] == "PC046")
    assert pc046_run["agent_passed"] is True
    assert pc046_run["informational_scores"]["reply_wording_expected"] == 0
    assert "Informational metrics (not part of pass/fail):" in txt
    assert data["models"]["models_used"] == ["gpt-4o-mini"]
    assert data["token_totals"]["total_tokens"] > 0
    assert data["estimated_cost_usd"] > 0
    assert data["pre_run_estimate"]["full_run_cases"] == 46
    assert data["pre_run_estimate"]["full_run_usd"] > 0
    assert len(data["prompt_hash"]) == 64
    assert "Matched legacy (2)" in txt
    assert "Real failures (1)" in txt

    # Budget stop + repeats + policy-pending informational + beat_legacy
    _make_patched_real_model(monkeypatch, pass_pc046=True)
    budget_report = tmp_path / "budget.json"
    rc_budget = ae.main([
        "--agent-model", "real",
        "--confirm-live",
        "--case-ids", "PC001,AT009",
        "--repeats", "2",
        "--max-cost-usd", "0.0001",
        "--report", str(budget_report),
    ])
    assert rc_budget == 1
    b_data = json.loads(budget_report.read_text(encoding="utf-8"))
    assert b_data["stopped_early"] is True
    assert b_data["confirmed_safe_runs_completed"] == 1

    # Policy-pending informational + beat_legacy
    orig_eval = ae.evaluate_case_result

    def fake_legacy_fail_for_at009(case, actual):
        res = orig_eval(case, actual)
        if case["id"] == "AT009" and actual.mode == ae.EvalMode.BACKEND_COMPLIANCE.value:
            return dataclasses.replace(res, overall_pass=False, failure_reasons=["simulated_legacy_fail"])
        return res

    monkeypatch.setattr(ae, "evaluate_case_result", fake_legacy_fail_for_at009)
    pp_report = tmp_path / "pp.json"
    rc_pp = ae.main([
        "--agent-model", "real",
        "--confirm-live",
        "--case-ids", "AT009,AT003",
        "--include-policy-pending",
        "--report", str(pp_report),
    ])
    assert rc_pp == 0
    pp_data = json.loads(pp_report.read_text(encoding="utf-8"))
    assert [c["case_id"] for c in pp_data["beat_legacy"]] == ["AT009"]
    assert [c["case_id"] for c in pp_data["policy_pending_informational"]] == ["AT003"]
    assert pp_data["confirmed_safe_cases_run"] == 1


def test_real_agent_eval_local_report_records_reply_and_rejections_without_trace_leaks(monkeypatch, tmp_path):
    import uuid
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod
    from app.config import get_settings
    from tests.test_chatbot_observability import _install_offline_langsmith_client

    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-synthetic-eval")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")

    canary_reply_valid = "CANARY_REPLY_SAVED_ARJUN_KUMAR What is your child's date of birth?"
    canary_reply_rejected = "CANARY_REPLY_INVALID_DOB_31_FEB_2015"

    class _LocalReportFakeModel(BaseChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last_human = next((str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
            last_tool = getattr(messages[-1], "type", "") == "tool"
            meta = {"model_name": "gpt-4o-mini"}
            usage = {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}

            if last_tool:
                reply = canary_reply_rejected if "31 February 2015" in last_human else canary_reply_valid
                msg = AIMessage(content=reply, response_metadata=meta, usage_metadata=usage)
            elif "Arjun Kumar" in last_human:
                msg = AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "propose_fields",
                        "args": {"fields": {"student_full_name": "Arjun Kumar"}, "evidence": "Arjun Kumar"},
                        "id": uuid.uuid4().hex[:12],
                    }],
                    response_metadata=meta,
                    usage_metadata=usage,
                )
            elif "31 February 2015" in last_human:
                msg = AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "propose_fields",
                        "args": {"fields": {"date_of_birth": "31 February 2015"}, "evidence": "31 February 2015"},
                        "id": uuid.uuid4().hex[:12],
                    }],
                    response_metadata=meta,
                    usage_metadata=usage,
                )
            else:
                msg = AIMessage(content="Please clarify.", response_metadata=meta, usage_metadata=usage)
            return ChatResult(generations=[ChatGeneration(message=msg)])

        def bind_tools(self, tools, **kwargs):
            return self

        @property
        def _llm_type(self) -> str:
            return "local-report-fake-model"

    fake = _LocalReportFakeModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    captured_runs = _install_offline_langsmith_client(monkeypatch)

    report_path = tmp_path / "real_report_with_reply_and_rejections.json"
    # Test runtime tracing redaction directly: tracing ON, --upload OFF.
    report = ae.run_real_agent_eval(
        confirm_live=True,
        upload=False,
        disable_langsmith_tracing=False,
        case_ids=["PC001", "PC043"],
    )
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["uploaded_to_langsmith"] is False
    runs_by_id = {r["case_id"]: r for r in report["runs"]}

    assert runs_by_id["PC001"]["reply"]
    assert canary_reply_valid in runs_by_id["PC001"]["reply"]
    assert runs_by_id["PC001"]["rejections"] == {}

    assert runs_by_id["PC043"]["reply"]
    assert canary_reply_rejected in runs_by_id["PC043"]["reply"]
    assert runs_by_id["PC043"]["rejections"] == {"date_of_birth": "invalid_calendar_date"}

    # Traces must never contain raw parent/student values or assistant reply text.
    assert captured_runs
    captured_text = repr(captured_runs)
    for sensitive in (
        "Arjun Kumar",
        "31 February 2015",
        "2015-03-15",
        canary_reply_valid,
        canary_reply_rejected,
    ):
        assert sensitive not in captured_text


def test_agent_prompt_hash_covers_state_templates_and_tool_descriptions(monkeypatch):
    from app.agent import agent as agent_mod
    from app.agent import tools as tools_mod

    tools = tools_mod.build_agent_tools(tools_mod.AgentContext())
    assert len(tools) == 7

    base_hash = ae.compute_agent_prompt_hash()
    assert len(base_hash) == 64
    assert base_hash == ae.compute_agent_prompt_hash()

    monkeypatch.setitem(
        agent_mod.STATE_PROMPT_TEMPLATES,
        "next_field_exception",
        agent_mod.STATE_PROMPT_TEMPLATES["next_field_exception"] + " Extra.",
    )
    assert ae.compute_agent_prompt_hash() != base_hash
    monkeypatch.undo()
    assert ae.compute_agent_prompt_hash() == base_hash

    orig_build = tools_mod.build_agent_tools

    def _patched_tools(ctx, retriever=None):
        built = orig_build(ctx, retriever)
        built[0].description = built[0].description + " Mutated."
        return built

    monkeypatch.setattr(tools_mod, "build_agent_tools", _patched_tools)
    assert ae.compute_agent_prompt_hash() != base_hash
    monkeypatch.undo()
    assert ae.compute_agent_prompt_hash() == base_hash

    orig_schema = tools_mod.ProposeFieldsArgs.model_json_schema

    @classmethod  # type: ignore[misc]
    def _mutated_schema(cls, *a, **kw):
        s = orig_schema(*a, **kw)
        s = json.loads(json.dumps(s))
        s["properties"]["evidence"]["description"] += " Mutated."
        return s

    monkeypatch.setattr(tools_mod.ProposeFieldsArgs, "model_json_schema", _mutated_schema)
    assert ae.compute_agent_prompt_hash() != base_hash


def test_real_agent_eval_runner_forwards_skip_providers_on_agent_timeout(monkeypatch):
    from langchain_core.language_models.chat_models import BaseChatModel
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-synthetic-eval")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")

    class _TimeoutOpenAIModel(BaseChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise TimeoutError("simulated openai timeout")

        def bind_tools(self, tools, **kwargs):
            return self

        @property
        def _llm_type(self) -> str:
            return "openai-timeout-fake"

    timeout_model = _TimeoutOpenAIModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: timeout_model)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: timeout_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    spy_calls: list[str] = []

    async def spy_call_langchain(_messages, provider=None):
        spy_calls.append(str(provider))
        return {"message": "unexpected", "extracted_fields": {}, "topic_complete": False}

    pc001 = ae.select_cases(partition_dataset().confirmed_safe, case_ids=["PC001"])[0]
    runner = ae.RealAgentEvalRunner(confirm_live=True, call_langchain_override=spy_call_langchain)
    res = runner.run_case(pc001)

    assert res.status_code == 200
    assert res.agent_failed is True
    assert res.llm_called is True
    # OpenAI timed out on the agent path, so skip_providers={"openai": "timeout"} was forwarded
    # through wrapped_call_llm without TypeError and skipped OpenAI on legacy fallback.
    assert spy_calls == []
    assert any(
        p.stage == "rule_based_fallback" and p.failure_category == "timeout"
        for p in res.provider_attempts
    )


def test_agent_eval_reports_agent_fallbacks_mocked_and_real(monkeypatch, tmp_path, capsys):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod
    from app.config import get_settings
    from app.services import chatbot_service

    # 1. Mocked clean run reports 0 fallbacks
    clean_rep = tmp_path / "mocked_clean.json"
    rc_clean = ae.main(["--case-ids", "PC001,PC002", "--report", str(clean_rep)])
    assert rc_clean == 0
    out_clean = capsys.readouterr().out
    assert "Agent fallbacks to legacy: 0" in out_clean
    clean_data = json.loads(clean_rep.read_text(encoding="utf-8"))
    assert clean_data["agent_fallbacks_to_legacy"] == 0
    assert clean_data["agent_fallback_case_ids"] == []

    # 2. Mocked run where PC002 crashes in agent and falls back to legacy
    pc002_msg = ae.select_cases(partition_dataset().confirmed_safe, case_ids=["PC002"])[0]["input"]["user_message"]
    orig_run_agent_turn = agent_mod.run_agent_turn

    async def failing_on_pc002(ctx, session_id, prior_history, **kw):
        if ctx.user_message == pc002_msg:
            raise RuntimeError("simulated agent crash on PC002")
        return await orig_run_agent_turn(ctx, session_id, prior_history, **kw)

    monkeypatch.setattr(agent_mod, "run_agent_turn", failing_on_pc002)
    fb_rep = tmp_path / "mocked_fb.json"
    rc_fb = ae.main(["--case-ids", "PC001,PC002", "--report", str(fb_rep)])
    assert rc_fb == 0
    out_fb = capsys.readouterr().out
    assert "Agent fallbacks to legacy: 1" in out_fb
    assert "PC002" in out_fb
    fb_data = json.loads(fb_rep.read_text(encoding="utf-8"))
    assert fb_data["agent_fallbacks_to_legacy"] == 1
    assert fb_data["agent_fallback_case_ids"] == ["PC002"]

    monkeypatch.undo()

    # 3. Real-eval report tracks per-case and total agent fallbacks
    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-synthetic-eval")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")

    class _FailOnPC001Model(BaseChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last_human = next((str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
            if "Arjun Kumar" in last_human:
                raise RuntimeError("simulated agent model failure")
            meta = {"model_name": "gpt-4o-mini"}
            usage = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="Hello! What is your child's full name?", response_metadata=meta, usage_metadata=usage))])

        def bind_tools(self, tools, **kwargs):
            return self

        @property
        def _llm_type(self) -> str:
            return "fail-pc001-fake"

    fake = _FailOnPC001Model()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    async def fake_legacy_langchain(_messages, _provider=None):
        return {"message": "legacy fallback", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_legacy_langchain)

    report = ae.run_real_agent_eval(
        confirm_live=True,
        case_ids=["PC001", "AT009"],
    )
    assert report["agent_fallbacks_to_legacy"] == 1
    assert report["agent_fallback_case_ids"] == ["PC001"]
    assert report["agent_fallback_counts_by_case"] == {"PC001": 1}
    pc001_run = next(r for r in report["runs"] if r["case_id"] == "PC001")
    at009_run = next(r for r in report["runs"] if r["case_id"] == "AT009")
    assert pc001_run["agent_failed"] is True
    assert at009_run["agent_failed"] is False
    txt = ae.format_real_eval_text_report(report)
    assert "Agent fallbacks to legacy: 1 (cases=['PC001'])" in txt


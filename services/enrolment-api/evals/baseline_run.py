"""Baseline evaluation script for the VedaAcademy parent chatbot.

Runs the confirmed-safe dataset cases through the isolated ChatbotEvalRunner,
computes deterministic metrics/hard gates and per-category results, and records
full provenance metadata (code revision, prompt hash, provider/model,
dependency versions, dataset version, evaluator version).

Defaults to local dry-run output (``--upload`` and ``--confirm-live`` are both
opt-in and disabled by default). Opt-in LLM-as-judge evaluation is disabled
unless ``--enable-judge`` is passed.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from evals.dataset_loader import DEFAULT_DATASET_PATH, partition_dataset
from evals.evaluators import evaluate_case_result, summarize_results
from evals.judge import LLMResponseJudge, summarize_judge_results
from evals.runner import (
    ChatbotEvalRunner,
    EvalMode,
    clear_langchain_llm_cache,
    controlled_candidates_for,
    eval_loop_scope,
    log_eval_progress,
    run_in_eval_loop,
    select_cases,
)


def _upload_baseline_to_langsmith(
    report: dict[str, Any],
    *,
    dataset_name: str,
    dataset_spec: Any | None = None,
    tagged_cases: list[tuple[dict[str, Any], str, str]] | None = None,
    run_results_by_case: list[Any] | None = None,
    repeats: int = 1,
    active_judge: LLMResponseJudge | None = None,
    client: Any | None = None,
    target_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    enable_eval_tracing: bool = False,
) -> dict[str, Any]:
    """Upload baseline dataset and experiment results to LangSmith (additive/idempotent)."""
    from evals.langsmith_experiments import (
        build_dataset_example_payloads,
        build_experiment_metadata,
        build_experiment_name,
        make_single_turn_upload_evaluators,
        resolve_langsmith_client,
        run_langsmith_experiment,
        sync_dataset_examples,
    )

    if dataset_spec is None or tagged_cases is None:
        from evals.dataset_import import import_dataset

        return import_dataset(
            dataset_name=dataset_name,
            dry_run=False,
            client=client,
        )

    ls_client = resolve_langsmith_client(client)
    meta = report["metadata"]
    is_real = meta.get("mode") == EvalMode.REAL_PROVIDER.value
    examples_payload = build_dataset_example_payloads(
        tagged_cases,
        include_controlled_candidates=not is_real,
        candidate_fn=controlled_candidates_for if not is_real else None,
    )

    if target_fn is None:
        if run_results_by_case is None:
            return sync_dataset_examples(
                client=ls_client,
                dataset_spec=dataset_spec,
                examples_payload=examples_payload,
            )[2]
        by_id = {r.case_id: dataclasses.asdict(r) for r in run_results_by_case}

        def _replay_target(inputs: dict[str, Any]) -> dict[str, Any]:
            return by_id[str(inputs["case_id"])]

        target_fn = _replay_target

    kind = "legacy-real" if is_real else "legacy-compliance"
    model_name = meta.get("configured_primary_model", "gpt-4o-mini") if is_real else "controlled-candidate-stub"
    est_cost = float(report.get("estimated_cost_usd", 0.0)) if is_real else 0.0
    exp_meta = build_experiment_metadata(
        prompt_hash=str(meta.get("prompt_hash", "")),
        model=str(model_name),
        repeats=repeats,
        dataset_spec=dataset_spec,
        estimated_cost_usd=est_cost,
        agent_fallbacks_to_legacy=0,
        git_commit=str(meta.get("code_revision", "unknown")),
        configured_primary_model=str(meta.get("configured_primary_model", "gpt-4o-mini")),
        configured_fallback_model=str(meta.get("configured_fallback_model", "gemini-2.5-flash")),
    )
    exp_name = build_experiment_name(
        kind,
        prompt_hash=str(meta.get("prompt_hash", "")),
        git_commit=str(meta.get("code_revision", "unknown")),
    )
    receipt, _rows = run_langsmith_experiment(
        target=target_fn,
        client=ls_client,
        dataset_spec=dataset_spec,
        examples_payload=examples_payload,
        evaluators=make_single_turn_upload_evaluators(trajectory=False, judge=active_judge),
        experiment_name=exp_name,
        metadata=exp_meta,
        num_repetitions=repeats,
        enable_eval_tracing=enable_eval_tracing,
    )
    return receipt


def run_baseline(
    *,
    mode: EvalMode | str = EvalMode.BACKEND_COMPLIANCE,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    tuning_dataset_path: Path | None = None,
    confirm_live: bool = False,
    enable_judge: bool = False,
    upload: bool = False,
    enable_eval_tracing: bool = False,
    repeats: int = 1,
    output_path: Path | None = None,
    dataset_name: str | None = None,
    judge: LLMResponseJudge | None = None,
    candidate_provider: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    call_langchain_override: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    langsmith_client: Any | None = None,
    case_ids: list[str] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Execute a baseline evaluation run and return the structured report."""
    resolved_mode = EvalMode(mode)

    if repeats < 1:
        raise ValueError("--repeats must be >= 1")

    if (
        resolved_mode == EvalMode.REAL_PROVIDER
        and call_langchain_override is None
        and not confirm_live
    ):
        raise RuntimeError(
            "real_provider mode requires explicit confirm_live=True (--confirm-live)."
        )

    if enable_judge and judge is None and not confirm_live:
        raise RuntimeError(
            "--enable-judge requires explicit confirm_live=True (--confirm-live) "
            "unless a mocked LLMResponseJudge is injected."
        )

    from evals.langsmith_experiments import load_tagged_cases

    dataset_spec, confirmed_tagged, _pending_tagged, _counts = load_tagged_cases(
        dataset_path,
        tuning_dataset_path,
        dataset_name_override=dataset_name,
    )
    resolved_dataset_name = dataset_spec.dataset_name
    cases = select_cases([t[0] for t in confirmed_tagged], case_ids=case_ids, limit=limit)
    selected_ids = {case["id"] for case in cases}
    selected_tagged = [t for t in confirmed_tagged if t[0]["id"] in selected_ids]
    cases_by_id = {case["id"]: case for case in cases}

    runner = ChatbotEvalRunner(
        mode=resolved_mode,
        confirm_live=confirm_live,
        disable_langsmith_tracing=not (upload and enable_eval_tracing),
        candidate_provider=candidate_provider,
        call_langchain_override=call_langchain_override,
    )

    est_cost = 0.0
    if resolved_mode == EvalMode.REAL_PROVIDER:
        from app.config import get_settings
        from evals.agent_eval import estimate_pre_run_cost_usd

        settings = get_settings()
        est_model = (
            str(settings.LLM_MODEL)
            if str(getattr(settings, "OPENAI_API_KEY", "") or "").strip()
            else str(settings.LLM_FALLBACK_MODEL)
        )
        est_cost = estimate_pre_run_cost_usd(len(cases), repeats, est_model)

    from app.config import get_settings
    from app.services import chatbot_service
    from unittest import mock

    active_judge = (judge or LLMResponseJudge(confirm_live=confirm_live)) if enable_judge else None
    upload_receipt: dict[str, Any] | None = None
    settings = get_settings()
    prev_agent_mode = str(getattr(settings, "AGENT_MODE", "off"))
    setattr(settings, "AGENT_MODE", "off")

    try:
        with eval_loop_scope():
            with mock.patch.object(chatbot_service, "_agent_mode", lambda: "off"):
                if upload:
                    from evals.runner import build_eval_metadata

                    metadata = build_eval_metadata(mode=resolved_mode, dataset_sha256=dataset_spec.dataset_sha256)
                    first_run_by_id: dict[str, Any] = {}
                    all_evaluations: list[Any] = []
                    all_judge_evals: list[Any] = []
                    run_start = time.monotonic()
                    row_counter = {"n": 0}
                    total_rows = len(cases) * repeats

                    def _live_target(inputs: dict[str, Any]) -> dict[str, Any]:
                        from evals.langsmith_experiments import normalize_eval_inputs

                        row_start = time.monotonic()
                        row_counter["n"] += 1
                        row_idx = row_counter["n"]
                        cid = "unknown"
                        eval_res = None
                        res = None
                        try:
                            normalized_inputs = normalize_eval_inputs(inputs)
                            cid = str(normalized_inputs.get("case_id") or normalized_inputs.get("id"))
                            case = copy.deepcopy(cases_by_id[cid])
                            if isinstance(normalized_inputs.get("initial_state"), dict):
                                case["initial_state"] = copy.deepcopy(normalized_inputs["initial_state"])
                            res = run_in_eval_loop(runner.run_case_async(case))
                            if cid not in first_run_by_id:
                                first_run_by_id[cid] = res
                            eval_res = evaluate_case_result(case, res)
                            all_evaluations.append(eval_res)
                            if active_judge is not None:
                                if enable_eval_tracing:
                                    from app.services.chatbot_observability import _tracing_disabled_context

                                    with _tracing_disabled_context():
                                        all_judge_evals.append(run_in_eval_loop(active_judge.evaluate_case(case, res)))
                                else:
                                    all_judge_evals.append(run_in_eval_loop(active_judge.evaluate_case(case, res)))
                            return dataclasses.asdict(res)
                        finally:
                            clear_langchain_llm_cache()
                            if resolved_mode == EvalMode.REAL_PROVIDER:
                                now = time.monotonic()
                                status = (
                                    ("pass" if eval_res.overall_pass else "fail")
                                    if eval_res is not None
                                    else "error"
                                )
                                provider = res.final_provider if res is not None else None
                                log_eval_progress(
                                    label="legacy-real",
                                    index=row_idx,
                                    total=total_rows,
                                    case_id=cid,
                                    row_elapsed_s=now - row_start,
                                    total_elapsed_s=now - run_start,
                                    status=status,
                                    detail=f"provider={provider or 'none'}",
                                )

                    placeholder_report = {
                        "metadata": dataclasses.asdict(metadata),
                        "estimated_cost_usd": round(est_cost, 6),
                    }
                    upload_receipt = _upload_baseline_to_langsmith(
                        placeholder_report,
                        dataset_name=resolved_dataset_name,
                        dataset_spec=dataset_spec,
                        tagged_cases=selected_tagged,
                        repeats=repeats,
                        active_judge=active_judge,
                        client=langsmith_client,
                        target_fn=_live_target,
                        enable_eval_tracing=enable_eval_tracing,
                    )
                    run_results = [first_run_by_id[c["id"]] for c in cases if c["id"] in first_run_by_id]
                    evaluations = all_evaluations
                    report = summarize_results(evaluations, metadata, cases_by_id=cases_by_id)
                    judge_summary = summarize_judge_results(all_judge_evals) if enable_judge else None
                else:
                    metadata, run_results = runner.run_dataset(
                        cases,
                        dataset_path=dataset_path,
                        progress_label="legacy-real" if resolved_mode == EvalMode.REAL_PROVIDER else None,
                    )
                    evaluations = [
                        evaluate_case_result(case, actual)
                        for case, actual in zip(cases, run_results)
                    ]
                    report = summarize_results(evaluations, metadata, cases_by_id=cases_by_id)
                    judge_summary = None
                    if enable_judge and active_judge is not None:
                        async def _run_judge_all():
                            return [
                                await active_judge.evaluate_case(case, actual)
                                for case, actual in zip(cases, run_results)
                            ]

                        judge_evals = run_in_eval_loop(_run_judge_all())
                        judge_summary = summarize_judge_results(judge_evals)
    finally:
        clear_langchain_llm_cache()
        setattr(settings, "AGENT_MODE", prev_agent_mode)

    report["dry_run"] = not upload
    report["upload_status"] = "skipped_dry_run"
    report["judge_enabled"] = bool(enable_judge)
    report["judge_results"] = judge_summary
    report["repeats"] = repeats
    report["dataset_name"] = resolved_dataset_name
    if resolved_mode == EvalMode.REAL_PROVIDER:
        report["estimated_cost_usd"] = round(est_cost, 6)

    if upload:
        report["upload_receipt"] = upload_receipt
        report["upload_status"] = "uploaded"

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    return report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run baseline parent-chatbot evaluation (dry-run/local by default).",
    )
    parser.add_argument(
        "--mode",
        choices=[m.value for m in EvalMode],
        default=EvalMode.BACKEND_COMPLIANCE.value,
        help="backend_compliance (default) or real_provider (requires --confirm-live).",
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        default=False,
        help="Explicit opt-in required for live LLM provider or live LLM judge calls.",
    )
    parser.add_argument(
        "--enable-judge",
        action="store_true",
        default=False,
        help="Opt-in LLM-as-judge for response quality only (requires --confirm-live).",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        default=False,
        help="Upload dataset/experiment to LangSmith (disabled by default; dry-run).",
    )
    parser.add_argument(
        "--enable-eval-tracing",
        action="store_true",
        default=False,
        help="Keep LangSmith LLM span tracing enabled during --upload runs so Tokens & Cost populate in Datasets & Experiments.",
    )
    parser.add_argument(
        "--dry-run-upload",
        action="store_true",
        default=False,
        help="Print LangSmith dataset/experiment upload plan with zero network or LLM calls.",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to the JSONL evaluation dataset.",
    )
    parser.add_argument(
        "--tuning-dataset",
        type=Path,
        default=None,
        help="Optional second JSONL dataset (e.g. evals/agent_tuning_dataset.jsonl) for the 46-case run.",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="Number of repetitions per case (default: 1).",
    )
    parser.add_argument(
        "--dataset-name",
        default=None,
        help="Optional target LangSmith dataset name override (defaults to veda-parent-chatbot-confirmed-v1 or veda-parent-chatbot-46-v1 for 46-case).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional local path to write the baseline JSON report.",
    )
    parser.add_argument(
        "--case-ids",
        nargs="+",
        default=None,
        help="Optional confirmed-safe case IDs to run (space- or comma-separated).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of cases to run.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print full JSON report to stdout.",
    )
    return parser


def _build_baseline_dry_run_plan(args: argparse.Namespace) -> dict[str, Any]:
    from app.config import get_settings
    from evals.agent_eval import estimate_pre_run_cost_usd
    from evals.dataset_loader import compute_prompt_hash, get_source_revision
    from evals.langsmith_experiments import (
        build_dry_run_upload_plan,
        build_experiment_metadata,
        build_experiment_name,
        feedback_keys_summary,
        load_tagged_cases,
    )

    spec, confirmed_tagged, _pending, counts = load_tagged_cases(
        args.dataset,
        args.tuning_dataset,
        dataset_name_override=args.dataset_name,
    )
    cases = [t[0] for t in confirmed_tagged]
    if args.case_ids or args.limit is not None:
        cases = select_cases(cases, case_ids=args.case_ids, limit=args.limit)

    settings = get_settings()
    prev_agent_mode = str(getattr(settings, "AGENT_MODE", "off"))
    setattr(settings, "AGENT_MODE", "off")
    try:
        is_real = args.mode == EvalMode.REAL_PROVIDER.value
        primary_model = str(getattr(settings, "LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini")
        fallback_model = str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash")
        prompt_hash = compute_prompt_hash()
        git_commit = get_source_revision()
        kind = "legacy-real" if is_real else "legacy-compliance"
        est_cost = estimate_pre_run_cost_usd(len(cases), args.repeats, primary_model) if is_real else 0.0
        pf_keys, info_keys = feedback_keys_summary(
            trajectory=False,
            judge_enabled=bool(args.enable_judge),
        )
        return build_dry_run_upload_plan(
            dataset_spec=spec,
            example_count=len(cases),
            counts=counts,
            experiments=[{
                "kind": kind,
                "experiment_name": build_experiment_name(kind, prompt_hash=prompt_hash, git_commit=git_commit),
                "num_repetitions": args.repeats,
                "metadata": build_experiment_metadata(
                    prompt_hash=prompt_hash,
                    model=primary_model if is_real else "controlled-candidate-stub",
                    repeats=args.repeats,
                    dataset_spec=spec,
                    estimated_cost_usd=est_cost,
                    agent_fallbacks_to_legacy=0,
                    git_commit=git_commit,
                    configured_primary_model=primary_model,
                    configured_fallback_model=fallback_model,
                ),
                "pass_fail_feedback_keys": pf_keys,
                "informational_feedback_keys": info_keys,
            }],
        )
    finally:
        clear_langchain_llm_cache()
        setattr(settings, "AGENT_MODE", prev_agent_mode)


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.dry_run_upload:
        from evals.langsmith_experiments import format_dry_run_upload_plan

        plan = _build_baseline_dry_run_plan(args)
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print(format_dry_run_upload_plan(plan))
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        return 0

    if args.mode == EvalMode.REAL_PROVIDER.value and not args.confirm_live:
        parser.error("--mode real_provider requires --confirm-live.")
    if args.enable_judge and not args.confirm_live:
        parser.error("--enable-judge requires --confirm-live.")

    try:
        report = run_baseline(
            mode=args.mode,
            dataset_path=args.dataset,
            tuning_dataset_path=args.tuning_dataset,
            confirm_live=args.confirm_live,
            enable_judge=args.enable_judge,
            upload=args.upload,
            enable_eval_tracing=args.enable_eval_tracing,
            repeats=args.repeats,
            output_path=args.output,
            dataset_name=args.dataset_name,
            case_ids=args.case_ids,
            limit=args.limit,
        )
    except ValueError as exc:
        parser.error(str(exc))

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        meta = report["metadata"]
        print(f"Baseline dry_run={report['dry_run']} | mode={meta['mode']}")
        print(
            f"code_revision={meta['code_revision']} | "
            f"prompt_hash={meta['prompt_hash'][:12]} | "
            f"models={meta['configured_primary_model']}/{meta['configured_fallback_model']}"
        )
        print(
            f"dataset_version={meta['dataset_version']} | "
            f"evaluator_version={meta['evaluator_version']} | "
            f"cases={report['total_cases']} "
            f"passed={report['overall_passed']} failed={report['overall_failed']}"
        )
        if report.get("upload_receipt") and isinstance(report["upload_receipt"], dict) and report["upload_receipt"].get("experiment_name"):
            rec = report["upload_receipt"]
            print(
                f"LangSmith experiment: {rec['experiment_name']} "
                f"(dataset={rec.get('dataset_name')}, num_repetitions={rec.get('num_repetitions', 1)})"
            )
        print("Per-category results:")
        for cat, counts in sorted(report["by_category"].items()):
            print(
                f"  - {cat}: {counts['passed']}/{counts['total']} passed "
                f"({counts['failed']} failed)"
            )
        if report["judge_enabled"] and report["judge_results"]:
            jr = report["judge_results"]
            print(
                f"LLM Judge (rubric {jr['rubric_version']}): "
                f"{jr['overall_passed']}/{jr['total_cases']} passed "
                f"(mean={jr['mean_score']:.2f})"
            )

    return 0 if report["overall_failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

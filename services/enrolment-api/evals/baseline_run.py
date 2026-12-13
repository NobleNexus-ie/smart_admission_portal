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
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from evals.dataset_loader import DEFAULT_DATASET_PATH, partition_dataset
from evals.evaluators import evaluate_case_result, summarize_results
from evals.judge import LLMResponseJudge, summarize_judge_results
from evals.runner import ChatbotEvalRunner, EvalMode, select_cases


def _upload_baseline_to_langsmith(
    report: dict[str, Any],
    *,
    dataset_name: str,
) -> dict[str, Any]:
    """Upload baseline dataset/summary metadata to LangSmith when explicitly requested."""
    from evals.dataset_import import import_dataset_to_langsmith

    return import_dataset_to_langsmith(
        dataset_name=dataset_name,
        upload=True,
    )


def run_baseline(
    *,
    mode: EvalMode | str = EvalMode.BACKEND_COMPLIANCE,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    confirm_live: bool = False,
    enable_judge: bool = False,
    upload: bool = False,
    output_path: Path | None = None,
    dataset_name: str = "veda-parent-chatbot-eval-v1",
    judge: LLMResponseJudge | None = None,
    candidate_provider: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    call_langchain_override: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    case_ids: list[str] | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Execute a baseline evaluation run and return the structured report."""
    resolved_mode = EvalMode(mode)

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

    partition = partition_dataset(dataset_path)
    cases = select_cases(partition.confirmed_safe, case_ids=case_ids, limit=limit)
    cases_by_id = {case["id"]: case for case in cases}

    runner = ChatbotEvalRunner(
        mode=resolved_mode,
        confirm_live=confirm_live,
        candidate_provider=candidate_provider,
        call_langchain_override=call_langchain_override,
    )
    metadata, run_results = runner.run_dataset(cases, dataset_path=dataset_path)
    evaluations = [
        evaluate_case_result(case, actual)
        for case, actual in zip(cases, run_results)
    ]
    report = summarize_results(evaluations, metadata, cases_by_id=cases_by_id)

    judge_summary: dict[str, Any] | None = None
    if enable_judge:
        active_judge = judge or LLMResponseJudge(confirm_live=confirm_live)

        async def _run_judge_all():
            return [
                await active_judge.evaluate_case(case, actual)
                for case, actual in zip(cases, run_results)
            ]

        judge_evals = asyncio.run(_run_judge_all())
        judge_summary = summarize_judge_results(judge_evals)

    report["dry_run"] = not upload
    report["upload_status"] = "skipped_dry_run"
    report["judge_enabled"] = bool(enable_judge)
    report["judge_results"] = judge_summary

    if upload:
        report["upload_receipt"] = _upload_baseline_to_langsmith(
            report, dataset_name=dataset_name
        )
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
        help="Upload dataset/baseline to LangSmith (disabled by default; dry-run).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to the JSONL evaluation dataset.",
    )
    parser.add_argument(
        "--dataset-name",
        default="veda-parent-chatbot-eval-v1",
        help="Target LangSmith dataset name when --upload is passed.",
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


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.mode == EvalMode.REAL_PROVIDER.value and not args.confirm_live:
        parser.error("--mode real_provider requires --confirm-live.")
    if args.enable_judge and not args.confirm_live:
        parser.error("--enable-judge requires --confirm-live.")

    try:
        report = run_baseline(
            mode=args.mode,
            dataset_path=args.dataset,
            confirm_live=args.confirm_live,
            enable_judge=args.enable_judge,
            upload=args.upload,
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

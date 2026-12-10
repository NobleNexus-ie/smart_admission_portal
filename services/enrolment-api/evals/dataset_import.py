"""Versioned LangSmith dataset importer for the 39 confirmed-safe chatbot cases.

Safety defaults:
  - Defaults to --dry-run (zero network calls; never touches LangSmith API).
  - Real upload runs ONLY when --upload is explicitly passed.
  - Excludes all 19 policy-pending cases and PC059-PC061 mocked infra fixtures.
  - Never reads or prints .env or secret key values.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.config import get_settings
from evals.dataset_loader import (
    BLOCKED_POLICY_TAG,
    DATASET_VERSION,
    DEFAULT_DATASET_PATH,
    get_source_revision,
    partition_dataset,
)

DEFAULT_LANGSMITH_DATASET_NAME = f"veda-parent-chatbot-confirmed-{DATASET_VERSION}"


def build_langsmith_examples(
    dataset_path: Path = DEFAULT_DATASET_PATH,
    *,
    dataset_version: str = DATASET_VERSION,
    source_revision: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build versioned LangSmith examples for the 39 confirmed-safe cases only."""
    partition = partition_dataset(dataset_path)
    resolved_revision = source_revision or get_source_revision()

    examples: list[dict[str, Any]] = []
    for record in partition.confirmed_safe:
        inp = record.get("input", {})
        examples.append({
            "inputs": {
                "case_id": record["id"],
                "user_message": inp.get("user_message", ""),
                "current_topic": inp.get("current_topic", "student_details"),
                "application_data": inp.get("application_data", {}),
                "conversation_history": inp.get("conversation_history", []),
            },
            "outputs": {
                "expected": record.get("expected", {}),
            },
            "metadata": {
                "case_id": record["id"],
                "category": record.get("category", "unknown"),
                "priority": record.get("priority", "normal"),
                "policy_status": record.get("rule_status", "confirmed_or_safe_default"),
                "source_revision": resolved_revision,
                "dataset_version": dataset_version,
                "dataset_sha256": partition.dataset_sha256[:12],
                "suite": record.get("suite", "veda_parent_chatbot"),
            },
        })

    summary = {
        "dataset_version": dataset_version,
        "dataset_sha256": partition.dataset_sha256,
        "source_revision": resolved_revision,
        "total_records": partition.total,
        "eligible_confirmed_safe_count": len(partition.confirmed_safe),
        "excluded_policy_pending_count": len(partition.policy_pending),
        "excluded_policy_pending_tag": BLOCKED_POLICY_TAG,
        "excluded_policy_pending_ids": [r["id"] for r in partition.policy_pending],
        "excluded_mocked_infra_count": len(partition.infra_fixtures),
        "excluded_mocked_infra_ids": [r["id"] for r in partition.infra_fixtures],
    }
    return summary, examples


def _resolve_langsmith_api_key() -> str:
    """Read LANGSMITH_API_KEY only from process env or settings (never read .env directly)."""
    env_key = os.environ.get("LANGSMITH_API_KEY", "").strip()
    if env_key:
        return env_key
    settings_key = str(get_settings().LANGSMITH_API_KEY or "").strip()
    return settings_key


def import_dataset(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    dataset_name: str = DEFAULT_LANGSMITH_DATASET_NAME,
    dataset_version: str = DATASET_VERSION,
    dry_run: bool = True,
    client: Any | None = None,
) -> dict[str, Any]:
    """Import confirmed-safe cases to LangSmith, or perform a zero-network dry-run."""
    summary, examples = build_langsmith_examples(
        dataset_path=dataset_path,
        dataset_version=dataset_version,
    )

    if dry_run:
        return {
            **summary,
            "mode": "dry_run",
            "dataset_name": dataset_name,
            "uploaded_count": 0,
            "skipped_existing_count": 0,
            "sample_records": examples[:3],
        }

    if client is None:
        api_key = _resolve_langsmith_api_key()
        if not api_key:
            raise RuntimeError(
                "LANGSMITH_API_KEY is not set in the environment/settings; cannot upload."
            )
        from langsmith import Client

        client = Client(api_key=api_key)

    dataset = None
    if hasattr(client, "has_dataset") and client.has_dataset(dataset_name=dataset_name):
        dataset = client.read_dataset(dataset_name=dataset_name)
    else:
        try:
            dataset = client.read_dataset(dataset_name=dataset_name)
        except Exception:
            dataset = None

    if dataset is None:
        dataset = client.create_dataset(
            dataset_name=dataset_name,
            description=(
                f"VedaAcademy Parent Chatbot confirmed-safe evaluation cases "
                f"({len(examples)} cases, {dataset_version}; excludes 19 policy-pending "
                f"cases and 3 mocked infra tests PC059-PC061)."
            ),
            metadata={
                "dataset_version": dataset_version,
                "source_revision": summary["source_revision"],
                "dataset_sha256": summary["dataset_sha256"],
                "eligible_count": len(examples),
            },
        )

    existing_case_ids: set[str] = set()
    for ex in client.list_examples(dataset_id=dataset.id):
        meta = getattr(ex, "metadata", None) or {}
        inputs = getattr(ex, "inputs", None) or {}
        cid = meta.get("case_id") or inputs.get("case_id")
        if cid:
            existing_case_ids.add(str(cid))

    pending_upload = [
        ex for ex in examples if ex["metadata"]["case_id"] not in existing_case_ids
    ]

    if pending_upload:
        client.create_examples(
            inputs=[ex["inputs"] for ex in pending_upload],
            outputs=[ex["outputs"] for ex in pending_upload],
            metadata=[ex["metadata"] for ex in pending_upload],
            dataset_id=dataset.id,
        )

    return {
        **summary,
        "mode": "upload",
        "dataset_name": dataset_name,
        "dataset_id": str(getattr(dataset, "id", "")),
        "uploaded_count": len(pending_upload),
        "skipped_existing_count": len(examples) - len(pending_upload),
        "sample_records": examples[:3],
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import confirmed-safe parent chatbot evaluation cases to LangSmith.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        default=True,
        help="Print counts and 3 sample records without network calls (default).",
    )
    mode_group.add_argument(
        "--upload",
        action="store_false",
        dest="dry_run",
        help="Explicitly upload the 39 confirmed-safe cases to LangSmith.",
    )
    parser.add_argument(
        "--dataset-path",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to the JSONL evaluation dataset.",
    )
    parser.add_argument(
        "--dataset-name",
        default=DEFAULT_LANGSMITH_DATASET_NAME,
        help="Target versioned LangSmith dataset name.",
    )
    parser.add_argument(
        "--version",
        default=DATASET_VERSION,
        help="Dataset version tag stored in example metadata.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output machine-readable JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    result = import_dataset(
        dataset_path=args.dataset_path,
        dataset_name=args.dataset_name,
        dataset_version=args.version,
        dry_run=args.dry_run,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Import mode: {result['mode']}")
        print(
            f"Target dataset: {result['dataset_name']} "
            f"(version={result['dataset_version']}, source_revision={result['source_revision']})"
        )
        print(
            f"Total records: {result['total_records']} | "
            f"Eligible confirmed-safe: {result['eligible_confirmed_safe_count']} | "
            f"Excluded policy-pending: {result['excluded_policy_pending_count']} | "
            f"Excluded mocked-infra: {result['excluded_mocked_infra_count']}"
        )
        print(f"Excluded policy-pending IDs ({result['excluded_policy_pending_tag']}): {result['excluded_policy_pending_ids']}")
        print(f"Excluded mocked-infra IDs: {result['excluded_mocked_infra_ids']}")
        if result["mode"] == "upload":
            print(
                f"Uploaded: {result['uploaded_count']} | "
                f"Skipped existing: {result['skipped_existing_count']}"
            )
        print("Sample records (3):")
        for idx, sample in enumerate(result["sample_records"], start=1):
            print(f"--- Sample {idx} ({sample['metadata']['case_id']}) ---")
            print(json.dumps(sample, indent=2))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Read-only dataset loading, partitioning, and provenance metadata."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DATASET_PATH = REPO_ROOT / "VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl"

CONFIRMED_SAFE_STATUS = "confirmed_or_safe_default"
INFRA_FIXTURE_STATUS = "integration_test_not_plain_dataset"
INFRA_FIXTURE_IDS = frozenset({"PC059", "PC060", "PC061"})
BLOCKED_POLICY_TAG = "blocked_pending_rule_confirmation"

DATASET_VERSION = "v1"
EVALUATOR_VERSION = "1.1.0"

TRACKED_DEPENDENCIES = (
    "fastapi",
    "pydantic",
    "sqlalchemy",
    "httpx",
    "langchain-core",
    "langchain-openai",
    "langchain-google-genai",
    "langsmith",
)


@dataclass(frozen=True)
class DatasetPartition:
    """Deterministic partition of the 61-case evaluation dataset."""

    total: int
    confirmed_safe: list[dict[str, Any]]
    policy_pending: list[dict[str, Any]]
    infra_fixtures: list[dict[str, Any]]
    dataset_sha256: str


def load_dataset_records(path: Path = DEFAULT_DATASET_PATH) -> list[dict[str, Any]]:
    """Load JSONL evaluation cases without modifying the source dataset."""
    dataset_path = Path(path)
    raw_text = dataset_path.read_text(encoding="utf-8")
    return [json.loads(line) for line in raw_text.splitlines() if line.strip()]


def is_v2_record(record: dict[str, Any]) -> bool:
    """Return True if a dataset record uses the v2 schema (initial_state / expected_fields_delta)."""
    if not isinstance(record, dict):
        return False
    if isinstance(record.get("initial_state"), dict):
        return True
    expected = record.get("expected")
    return isinstance(expected, dict) and "expected_fields_delta" in expected


def partition_dataset(path: Path = DEFAULT_DATASET_PATH) -> DatasetPartition:
    """Split dataset into confirmed-safe, policy-pending, and infra fixtures."""
    dataset_path = Path(path)
    raw_bytes = dataset_path.read_bytes()
    dataset_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    records = [
        json.loads(line)
        for line in raw_bytes.decode("utf-8").splitlines()
        if line.strip()
    ]

    confirmed_safe: list[dict[str, Any]] = []
    policy_pending: list[dict[str, Any]] = []
    infra_fixtures: list[dict[str, Any]] = []

    for record in records:
        case_id = record.get("id")
        rule_status = record.get("rule_status", "")
        if rule_status == CONFIRMED_SAFE_STATUS or (not rule_status and is_v2_record(record)):
            confirmed_safe.append(record)
        elif rule_status == INFRA_FIXTURE_STATUS or case_id in INFRA_FIXTURE_IDS:
            infra_fixtures.append(record)
        else:
            policy_pending.append(record)

    return DatasetPartition(
        total=len(records),
        confirmed_safe=confirmed_safe,
        policy_pending=policy_pending,
        infra_fixtures=infra_fixtures,
        dataset_sha256=dataset_sha256,
    )


def get_source_revision(repo_root: Path = REPO_ROOT) -> str:
    """Return the current git short commit SHA, or 'unknown' if unavailable."""
    try:
        completed = subprocess.run(
            ["git", "-c", f"safe.directory={repo_root}", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    except Exception:
        pass
    return "unknown"


def compute_prompt_hash(service_module: Any | None = None) -> str:
    """Compute a deterministic SHA-256 hash of SYSTEM_PROMPT and TOPIC_PROMPTS.

    Fails loudly if either prompt constant is missing or empty so prompt changes
    cannot go untracked in evaluation metadata.
    """
    if service_module is None:
        from app.services import chatbot_service as service_module

    system_prompt = getattr(service_module, "SYSTEM_PROMPT", None)
    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise RuntimeError(
            "chatbot_service.SYSTEM_PROMPT is missing or empty; cannot compute prompt_hash"
        )

    topic_prompts = getattr(service_module, "TOPIC_PROMPTS", None)
    if (
        not isinstance(topic_prompts, dict)
        or not topic_prompts
        or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
            for k, v in topic_prompts.items()
        )
    ):
        raise RuntimeError(
            "chatbot_service.TOPIC_PROMPTS is missing or empty; cannot compute prompt_hash"
        )

    payload = json.dumps(
        {"SYSTEM_PROMPT": system_prompt, "TOPIC_PROMPTS": topic_prompts},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def collect_dependency_versions() -> dict[str, str]:
    """Collect installed versions of key runtime/evaluation dependencies."""
    versions: dict[str, str] = {}
    for package in TRACKED_DEPENDENCIES:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not-installed"
    return versions

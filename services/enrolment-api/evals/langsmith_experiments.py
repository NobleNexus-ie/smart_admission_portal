"""Shared LangSmith dataset sync, safety guard, and experiment helpers.

All helpers are additive and zero-network unless an upload function is called
explicitly with a LangSmith client. Secrets, connection strings, and ``uploads/``
paths are blocked by ``assert_safe_for_upload`` before any client call.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from app.config import get_settings
from evals import evaluators as ev
from evals.dataset_loader import (
    DATASET_VERSION,
    EVALUATOR_VERSION,
    get_source_revision,
    partition_dataset,
)
from evals.evaluators import HARD_GATE_KEYS, INFORMATIONAL_METRIC_KEYS, METRIC_KEYS
from evals.runner import CaseRunResult, ProviderAttempt

COMPOSITE_46_DATASET_NAME = "veda-parent-chatbot-46-v1"
INFO_FEEDBACK_PREFIX = "info_"

DATASET_REGISTRY: dict[str, str] = {
    "VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl": "veda-parent-chatbot-confirmed-v1",
    "agent_tuning_dataset.jsonl": "veda-agent-tuning-v1",
    "agent_multiturn_dataset.jsonl": "veda-agent-multiturn-v1",
    "agent_natural_conv_single_dataset.jsonl": "veda-agent-natural-conv-single-v1",
    "agent_natural_conv_multiturn_dataset.jsonl": "veda-agent-natural-conv-multiturn-v1",
    "agent_validation_rules_dataset.jsonl": "veda-agent-validation-rules-v1",
    "agent_validation_rules_multiturn_dataset.jsonl": "veda-agent-validation-rules-multiturn-v1",
    "agent_natural_conv_round2_dataset.jsonl": "veda-agent-natural-conv-round2-v1",
    "agent_natural_conv_round3_dataset.jsonl": "veda-agent-natural-conv-round3-v1",
    "agent_natural_conv_round4_dataset.jsonl": "veda-agent-natural-conv-round4-v1",
    "agent_intl_phone_dataset.jsonl": "veda-agent-intl-phone-v1",
    "agent_intl_phone_multiturn_dataset.jsonl": "veda-agent-intl-phone-multiturn-v1",
}

_TRAJECTORY_METRIC_NAMES = (
    "tool_allowlist",
    "persistence_via_commit_gate",
    "tool_call_budget",
    "limit_hit_rollback",
)
_NATURAL_JUDGE_DIMENSIONS = (
    "responds_to_message",
    "friendly",
    "clear_recovery",
)

_SAFETY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret_env_var_name",
        re.compile(
            r"\b(?:OPENAI_API_KEY|GOOGLE_API_KEY|LANGSMITH_API_KEY|"
            r"LANGCHAIN_API_KEY|JWT_SECRET|PLATFORM_API_KEY|"
            r"S3_SECRET_KEY|DATABASE_URL|REDIS_URL)\b"
        ),
    ),
    ("openai_api_key_shape", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{12,}\b")),
    ("google_api_key_shape", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("langsmith_api_key_shape", re.compile(r"\blsv2_(?:pt|sk)_[A-Za-z0-9_]{12,}\b")),
    ("aws_access_key_shape", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token_shape", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}")),
    (
        "connection_string",
        re.compile(
            r"(?i)\b(?:postgres(?:ql)?(?:\+\w+)?|redis|rediss|"
            r"mongodb(?:\+srv)?|mysql(?:\+\w+)?|amqp)://[^\s'\"]+"
        ),
    ),
    (
        "uploads_path_reference",
        re.compile(r"(?i)(?<![A-Za-z0-9_])(?:services[/\\]enrolment-api[/\\])?uploads[/\\]"),
    ),
)
_ACTIVE_SECRET_FIELDS = ("OPENAI_API_KEY", "GOOGLE_API_KEY", "LANGSMITH_API_KEY")


class PreUploadSafetyError(ValueError):
    """Raised when a payload contains secret-like data or uploads/ references."""


@dataclass(frozen=True)
class DatasetSpec:
    """Stable LangSmith dataset identity derived from one or more JSONL files."""

    dataset_name: str
    dataset_sha256: str
    source_files: list[str]
    file_shas: dict[str, str]
    is_composite: bool


def _slug_for_filename(name: str) -> str:
    stem = Path(name).stem.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
    return slug or "dataset"


def resolve_dataset_spec(
    dataset_path: Path,
    tuning_path: Path | None = None,
    *,
    dataset_name_override: str | None = None,
) -> DatasetSpec:
    """Resolve a stable LangSmith dataset name and SHA-256 for 1 or 2 JSONL files."""
    primary = Path(dataset_path)
    primary_part = partition_dataset(primary)
    primary_sha = primary_part.dataset_sha256

    use_tuning = False
    tuning_file: Path | None = None
    if tuning_path is not None and str(tuning_path).strip():
        cand = Path(tuning_path)
        if cand.exists() and cand.resolve() != primary.resolve():
            use_tuning = True
            tuning_file = cand

    if use_tuning and tuning_file is not None:
        tuning_part = partition_dataset(tuning_file)
        tuning_sha = tuning_part.dataset_sha256
        if (
            primary.name == "VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl"
            and tuning_file.name == "agent_tuning_dataset.jsonl"
        ):
            default_name = COMPOSITE_46_DATASET_NAME
        else:
            base_slug = DATASET_REGISTRY.get(primary.name, f"veda-{_slug_for_filename(primary.name)}-v1")
            default_name = f"{base_slug}-plus-{_slug_for_filename(tuning_file.name)}"
        combined_sha = hashlib.sha256(f"{primary_sha}:{tuning_sha}".encode("utf-8")).hexdigest()
        source_files = [primary.name, tuning_file.name]
        file_shas = {primary.name: primary_sha, tuning_file.name: tuning_sha}
        is_composite = True
    else:
        default_name = DATASET_REGISTRY.get(primary.name) or f"veda-{_slug_for_filename(primary.name)}-v1"
        combined_sha = primary_sha
        source_files = [primary.name]
        file_shas = {primary.name: primary_sha}
        is_composite = False

    override = (dataset_name_override or "").strip()
    return DatasetSpec(
        dataset_name=override or default_name,
        dataset_sha256=combined_sha,
        source_files=source_files,
        file_shas=file_shas,
        is_composite=is_composite,
    )


def load_tagged_cases(
    dataset_path: Path,
    tuning_path: Path | None = None,
    *,
    dataset_name_override: str | None = None,
) -> tuple[
    DatasetSpec,
    list[tuple[dict[str, Any], str, str]],
    list[tuple[dict[str, Any], str, str]],
    dict[str, int],
]:
    """Load confirmed-safe and policy-pending records tagged with (filename, sha256)."""
    primary = Path(dataset_path)
    primary_part = partition_dataset(primary)
    confirmed: list[tuple[dict[str, Any], str, str]] = [
        (r, primary.name, primary_part.dataset_sha256) for r in primary_part.confirmed_safe
    ]
    pending: list[tuple[dict[str, Any], str, str]] = [
        (r, primary.name, primary_part.dataset_sha256) for r in primary_part.policy_pending
    ]
    infra_count = len(primary_part.infra_fixtures)

    spec = resolve_dataset_spec(
        primary,
        tuning_path,
        dataset_name_override=dataset_name_override,
    )
    if spec.is_composite and tuning_path is not None:
        tuning_file = Path(tuning_path)
        tuning_part = partition_dataset(tuning_file)
        confirmed.extend(
            (r, tuning_file.name, tuning_part.dataset_sha256) for r in tuning_part.confirmed_safe
        )
        pending.extend(
            (r, tuning_file.name, tuning_part.dataset_sha256) for r in tuning_part.policy_pending
        )
        infra_count += len(tuning_part.infra_fixtures)

    counts = {
        "confirmed_safe": len(confirmed),
        "policy_pending": len(pending),
        "infra_fixtures": infra_count,
    }
    return spec, confirmed, pending, counts


def _active_secret_values() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    settings = None
    try:
        settings = get_settings()
    except Exception:
        settings = None
    for name in _ACTIVE_SECRET_FIELDS:
        env_val = str(os.environ.get(name, "") or "").strip()
        if len(env_val) >= 8:
            found.append((name, env_val))
        if settings is not None:
            cfg_val = str(getattr(settings, name, "") or "").strip()
            if len(cfg_val) >= 8 and cfg_val != env_val:
                found.append((name, cfg_val))
    return found


def _scan_value(
    value: Any,
    path: str,
    active_secrets: list[tuple[str, str]],
) -> tuple[str, str] | None:
    if isinstance(value, str):
        for rule_name, pattern in _SAFETY_PATTERNS:
            if pattern.search(value):
                return (path, rule_name)
        for secret_name, secret_val in active_secrets:
            if secret_val in value:
                return (path, f"active_secret_value:{secret_name}")
        return None
    if isinstance(value, dict):
        for k, v in value.items():
            key_hit = _scan_value(str(k), f"{path}<key:{str(k)[:24]}>", active_secrets)
            if key_hit is not None:
                return key_hit
            hit = _scan_value(v, f"{path}.{k}" if path else str(k), active_secrets)
            if hit is not None:
                return hit
        return None
    if isinstance(value, (list, tuple, set)):
        for idx, item in enumerate(value):
            hit = _scan_value(item, f"{path}[{idx}]", active_secrets)
            if hit is not None:
                return hit
        return None
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _scan_value(dataclasses.asdict(value), path, active_secrets)
    return None


def assert_safe_for_upload(payload: Any, *, context: str = "upload_payload") -> None:
    """Refuse upload if any nested key/value matches secret patterns or uploads/."""
    active_secrets = _active_secret_values()
    hit = _scan_value(payload, context, active_secrets)
    if hit is not None:
        location, rule_name = hit
        raise PreUploadSafetyError(
            f"Refusing LangSmith upload: forbidden content detected at {location} (rule={rule_name})."
        )


def build_dataset_example_payloads(
    tagged_cases: Sequence[tuple[dict[str, Any], str, str]],
    *,
    include_controlled_candidates: bool = False,
    candidate_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build LangSmith ExampleCreate-compatible dicts keyed by case_id + file_sha[:12]."""
    source_rev = get_source_revision()
    payloads: list[dict[str, Any]] = []
    for record, source_file, file_sha in tagged_cases:
        sha12 = file_sha[:12]
        case_id = str(record["id"])
        inputs = copy.deepcopy(record.get("input", {}))
        inputs["case_id"] = case_id
        if include_controlled_candidates and candidate_fn is not None:
            inputs["controlled_candidates"] = candidate_fn(record)
        outputs = {"expected": copy.deepcopy(record.get("expected", {}))}
        metadata = {
            "case_id": case_id,
            "category": record.get("category", "unknown"),
            "priority": record.get("priority", "normal"),
            "policy_status": record.get("rule_status", "confirmed_or_safe_default"),
            "dataset_version": DATASET_VERSION,
            "dataset_sha256": sha12,
            "source_file": source_file,
            "example_key": f"{case_id}:{sha12}",
            "source_revision": source_rev,
            "suite": record.get("suite", "veda_parent_chatbot"),
        }
        payloads.append({"inputs": inputs, "outputs": outputs, "metadata": metadata})
    return payloads


def _example_identity_key(example: Any) -> tuple[str, str]:
    meta = getattr(example, "metadata", None) or (example.get("metadata", {}) if isinstance(example, dict) else {})
    inputs = getattr(example, "inputs", None) or (example.get("inputs", {}) if isinstance(example, dict) else {})
    case_id = str(meta.get("case_id") or inputs.get("case_id") or "")
    sha = str(meta.get("dataset_sha256") or meta.get("file_sha256") or "")[:12]
    return (case_id, sha)


def sync_dataset_examples(
    *,
    client: Any,
    dataset_spec: DatasetSpec,
    examples_payload: Sequence[dict[str, Any]],
) -> tuple[Any, list[Any], dict[str, Any]]:
    """Additively and idempotently sync examples to LangSmith (never deletes/overwrites)."""
    assert_safe_for_upload(list(examples_payload), context="dataset_examples")

    dataset = None
    if hasattr(client, "has_dataset") and client.has_dataset(dataset_name=dataset_spec.dataset_name):
        dataset = client.read_dataset(dataset_name=dataset_spec.dataset_name)
    else:
        try:
            dataset = client.read_dataset(dataset_name=dataset_spec.dataset_name)
        except Exception:
            dataset = None

    dataset_created = False
    if dataset is None:
        dataset = client.create_dataset(
            dataset_name=dataset_spec.dataset_name,
            description=(
                f"VedaAcademy synthetic evaluation dataset ({dataset_spec.dataset_name}); "
                f"sources={', '.join(dataset_spec.source_files)}; version={DATASET_VERSION}."
            ),
            metadata={
                "dataset_version": DATASET_VERSION,
                "dataset_sha256": dataset_spec.dataset_sha256,
                "source_files": list(dataset_spec.source_files),
                "file_shas": dict(dataset_spec.file_shas),
            },
        )
        dataset_created = True

    existing = list(client.list_examples(dataset_id=dataset.id))
    existing_by_key: dict[tuple[str, str], Any] = {}
    for ex in existing:
        existing_by_key[_example_identity_key(ex)] = ex

    pending = [
        ex for ex in examples_payload
        if (str(ex["metadata"]["case_id"]), str(ex["metadata"]["dataset_sha256"])[:12]) not in existing_by_key
    ]
    if pending:
        client.create_examples(dataset_id=dataset.id, examples=pending)
        existing = list(client.list_examples(dataset_id=dataset.id))
        existing_by_key = {_example_identity_key(ex): ex for ex in existing}

    matched_examples: list[Any] = []
    for ex in examples_payload:
        key = (str(ex["metadata"]["case_id"]), str(ex["metadata"]["dataset_sha256"])[:12])
        if key in existing_by_key:
            matched_examples.append(existing_by_key[key])

    summary = {
        "dataset_name": dataset_spec.dataset_name,
        "dataset_id": str(getattr(dataset, "id", "")),
        "dataset_created": dataset_created,
        "total_selected": len(examples_payload),
        "uploaded_count": len(pending),
        "skipped_existing_count": len(examples_payload) - len(pending),
    }
    return dataset, matched_examples, summary


def build_experiment_name(
    kind: str,
    *,
    prompt_hash: str,
    git_commit: str | None = None,
) -> str:
    """Return canonical experiment name prefix: <kind>-<short git commit>-<prompt_hash[:8]>."""
    commit = (git_commit or get_source_revision() or "unknown").strip()
    ph = (prompt_hash or "unknown")[:8]
    return f"{kind}-{commit}-{ph}"


def build_experiment_metadata(
    *,
    prompt_hash: str,
    model: str,
    repeats: int,
    dataset_spec: DatasetSpec,
    estimated_cost_usd: float = 0.0,
    agent_fallbacks_to_legacy: int = 0,
    git_commit: str | None = None,
    configured_primary_model: str | None = None,
    configured_fallback_model: str | None = None,
    models_used: Sequence[str] | None = None,
    flags_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build standard comparable LangSmith experiment metadata."""
    settings = get_settings()
    flags = {
        "AGENT_STRICT_FIELD_VALIDATION": bool(getattr(settings, "AGENT_STRICT_FIELD_VALIDATION", False)),
        "AGENT_CONFIRM_SINGLE_WORD_NAME": bool(getattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False)),
        "AGENT_INTL_PHONE_VALIDATION": bool(getattr(settings, "AGENT_INTL_PHONE_VALIDATION", False)),
        "AGENT_PERSISTENT_CHECKPOINTER": bool(getattr(settings, "AGENT_PERSISTENT_CHECKPOINTER", False)),
        "AGENT_MODE": str(getattr(settings, "AGENT_MODE", "off")),
    }
    if flags_override:
        flags.update(flags_override)
    commit = (git_commit or get_source_revision() or "unknown").strip()
    return {
        "git_commit": commit,
        "prompt_hash": prompt_hash,
        "model": model,
        "configured_primary_model": configured_primary_model or str(getattr(settings, "LLM_MODEL", "gpt-4o-mini")),
        "configured_fallback_model": configured_fallback_model or str(getattr(settings, "LLM_FALLBACK_MODEL", "gemini-2.5-flash")),
        "models_used": list(models_used or []),
        "repeats": int(repeats),
        "flags": flags,
        "evaluator_version": EVALUATOR_VERSION,
        "dataset_name": dataset_spec.dataset_name,
        "dataset_sha256": dataset_spec.dataset_sha256,
        "estimated_cost_usd": round(float(estimated_cost_usd), 6),
        "agent_fallbacks_to_legacy": int(agent_fallbacks_to_legacy),
        "Agent fallbacks to legacy": int(agent_fallbacks_to_legacy),
    }


def prefix_informational_key(key: str) -> str:
    """Prefix ONLY informational metrics and judge scores with 'info_'."""
    if key.startswith(INFO_FEEDBACK_PREFIX):
        return key
    if (
        key in INFORMATIONAL_METRIC_KEYS
        or key == "llm_response_quality"
        or key.startswith("natural_judge_")
    ):
        return f"{INFO_FEEDBACK_PREFIX}{key}"
    return key


def wrap_evaluator_with_info_prefix(fn: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    """Wrap a LangSmith evaluator so informational/judge feedback keys carry 'info_'."""

    def _wrapped(run: Any, example: Any) -> Any:
        out = fn(run, example)
        if isinstance(out, dict) and "key" in out:
            updated = dict(out)
            updated["key"] = prefix_informational_key(str(out["key"]))
            return updated
        if isinstance(out, list):
            return [
                {**item, "key": prefix_informational_key(str(item["key"]))}
                if isinstance(item, dict) and "key" in item
                else item
                for item in out
            ]
        return out

    _wrapped.__name__ = getattr(fn, "__name__", "info_prefixed_evaluator")
    return _wrapped


def _strip_to_base_case_result(outputs: Any) -> dict[str, Any]:
    base_names = {f.name for f in dataclasses.fields(CaseRunResult)}
    if isinstance(outputs, CaseRunResult):
        return {name: getattr(outputs, name) for name in base_names}
    d = {k: v for k, v in dict(outputs).items() if k in base_names}
    d["provider_attempts"] = [
        ProviderAttempt(**p) if isinstance(p, dict) else p
        for p in d.get("provider_attempts", [])
    ]
    d["state_transitions"] = [tuple(t) for t in d.get("state_transitions", [])]
    return d


def make_single_turn_upload_evaluators(
    *,
    trajectory: bool,
    judge: Any | None = None,
    natural_judge: Any | None = None,
) -> list[Callable[[Any, Any], Any]]:
    """Build LangSmith evaluators for single-turn uploads with 'info_' prefixes."""
    from types import SimpleNamespace

    out: list[Callable[[Any, Any], Any]] = []

    def _adapt(base_fn: Callable[[Any, Any], dict[str, Any]]) -> Callable[[Any, Any], Any]:
        def _wrapped(run: Any, example: Any) -> dict[str, Any]:
            raw_outputs = getattr(run, "outputs", None) or (
                run.get("outputs", {}) if isinstance(run, dict) else {}
            )
            shim = SimpleNamespace(outputs=_strip_to_base_case_result(raw_outputs))
            res = dict(base_fn(shim, example))
            res["key"] = prefix_informational_key(str(res["key"]))
            return res

        _wrapped.__name__ = base_fn.__name__
        return _wrapped

    out.extend(_adapt(fn) for fn in ev.make_langsmith_evaluators())

    if trajectory:
        from evals.agent_eval import TRAJECTORY_FUNCS, _case_from, hydrate

        for key, fn in TRAJECTORY_FUNCS.items():
            def _traj(run: Any, example: Any, _fn=fn, _key=key) -> dict[str, Any]:
                raw_outputs = getattr(run, "outputs", None) or (
                    run.get("outputs", {}) if isinstance(run, dict) else {}
                )
                res = _fn(_case_from(example), hydrate(raw_outputs))
                return {"key": _key, "score": res.score, "comment": res.reason}

            _traj.__name__ = f"trajectory_{key}"
            out.append(_traj)

    if judge is not None:
        from evals.judge import make_langsmith_judge_evaluator

        out.append(_adapt(make_langsmith_judge_evaluator(judge)))

    if natural_judge is not None:
        def _nat_judge_eval(run: Any, example: Any) -> dict[str, Any]:
            raw_outputs = getattr(run, "outputs", None) or (
                run.get("outputs", {}) if isinstance(run, dict) else {}
            )
            nj = raw_outputs.get("natural_judge") if isinstance(raw_outputs, dict) else None
            if nj is None:
                import asyncio

                from evals.agent_eval import _case_from, hydrate

                res = asyncio.run(natural_judge.evaluate_case(_case_from(example), hydrate(raw_outputs)))
                nj = {
                    "scores": dict(res.scores),
                    "overall_score": res.overall_score,
                    "reasons": dict(res.reasons),
                    "error": res.error,
                }
            results = [
                {
                    "key": prefix_informational_key("natural_judge_overall"),
                    "score": float(nj.get("overall_score", 0.0)),
                    "comment": nj.get("error"),
                }
            ]
            scores = nj.get("scores") or {}
            reasons = nj.get("reasons") or {}
            for dim in _NATURAL_JUDGE_DIMENSIONS:
                results.append({
                    "key": prefix_informational_key(f"natural_judge_{dim}"),
                    "score": int(scores.get(dim, 0)),
                    "comment": reasons.get(dim),
                })
            return {"results": results}

        _nat_judge_eval.__name__ = "info_natural_judge"
        out.append(_nat_judge_eval)

    return out


def make_multiturn_upload_evaluators(
    *,
    natural_judge_enabled: bool = False,
) -> list[Callable[[Any, Any], Any]]:
    """Build LangSmith evaluators for multi-turn uploads using scored output dicts."""
    evaluators: list[Callable[[Any, Any], Any]] = []

    def _get_scored(run: Any) -> dict[str, Any]:
        raw = getattr(run, "outputs", None) or (run.get("outputs", {}) if isinstance(run, dict) else {})
        if isinstance(raw, dict) and isinstance(raw.get("scored"), dict):
            return raw["scored"]
        return raw if isinstance(raw, dict) else {}

    def _eval_final_state(run: Any, _example: Any) -> dict[str, Any]:
        s = _get_scored(run)
        return {
            "key": "final_state_match",
            "score": int(s.get("final_state_match", 0)),
            "comment": s.get("final_state_reason"),
        }

    _eval_final_state.__name__ = "mt_final_state_match"
    evaluators.append(_eval_final_state)

    pass_fail_keys = list(METRIC_KEYS) + [f"hard_gate_{g}" for g in HARD_GATE_KEYS] + list(_TRAJECTORY_METRIC_NAMES)
    for key in pass_fail_keys:
        def _eval_turn_metric(run: Any, _example: Any, _key: str = key) -> dict[str, Any]:
            turns = _get_scored(run).get("turns") or []
            failed_turns = [
                f"t{t.get('turn_index', i + 1)}"
                for i, t in enumerate(turns)
                if (t.get("scores") or {}).get(_key, 0) != 1
            ]
            ok = bool(turns) and not failed_turns
            return {
                "key": _key,
                "score": 1 if ok else 0,
                "comment": None if ok else f"Failed turns: {', '.join(failed_turns)}",
            }

        _eval_turn_metric.__name__ = f"mt_{key}"
        evaluators.append(_eval_turn_metric)

    for info_key in INFORMATIONAL_METRIC_KEYS:
        def _eval_info_turn_metric(run: Any, _example: Any, _key: str = info_key) -> dict[str, Any]:
            turns = _get_scored(run).get("turns") or []
            failed_turns = [
                f"t{t.get('turn_index', i + 1)}"
                for i, t in enumerate(turns)
                if (t.get("informational_scores") or {}).get(_key, 1) != 1
            ]
            ok = not failed_turns
            return {
                "key": prefix_informational_key(_key),
                "score": 1 if ok else 0,
                "comment": None if ok else f"Failed turns: {', '.join(failed_turns)}",
            }

        _eval_info_turn_metric.__name__ = f"mt_info_{info_key}"
        evaluators.append(_eval_info_turn_metric)

    if natural_judge_enabled:
        def _eval_mt_natural_judge(run: Any, _example: Any) -> dict[str, Any]:
            turns = _get_scored(run).get("turns") or []
            nj_turns = [t.get("natural_judge") for t in turns if isinstance(t.get("natural_judge"), dict)]
            if not nj_turns:
                return {"results": []}
            overall_mean = sum(float(n.get("overall_score", 0.0)) for n in nj_turns) / len(nj_turns)
            results = [{
                "key": prefix_informational_key("natural_judge_overall"),
                "score": round(overall_mean, 4),
                "comment": None,
            }]
            for dim in _NATURAL_JUDGE_DIMENSIONS:
                rate = sum(int((n.get("scores") or {}).get(dim, 0)) for n in nj_turns) / len(nj_turns)
                results.append({
                    "key": prefix_informational_key(f"natural_judge_{dim}"),
                    "score": round(rate, 4),
                    "comment": None,
                })
            return {"results": results}

        _eval_mt_natural_judge.__name__ = "mt_info_natural_judge"
        evaluators.append(_eval_mt_natural_judge)

    return evaluators


def feedback_keys_summary(
    *,
    trajectory: bool,
    multiturn: bool = False,
    judge_enabled: bool = False,
    natural_judge_enabled: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (pass_fail_keys, informational_keys) for dry-run reporting."""
    pass_fail = list(METRIC_KEYS) + [f"hard_gate_{g}" for g in HARD_GATE_KEYS]
    if trajectory:
        pass_fail.extend(_TRAJECTORY_METRIC_NAMES)
    if multiturn:
        pass_fail.insert(0, "final_state_match")
    informational = [prefix_informational_key(k) for k in INFORMATIONAL_METRIC_KEYS]
    if judge_enabled:
        informational.append(prefix_informational_key("llm_response_quality"))
    if natural_judge_enabled:
        informational.append(prefix_informational_key("natural_judge_overall"))
        informational.extend(prefix_informational_key(f"natural_judge_{d}") for d in _NATURAL_JUDGE_DIMENSIONS)
    return pass_fail, informational


def resolve_langsmith_client(client: Any | None = None) -> Any:
    """Resolve an authenticated LangSmith Client without reading .env directly."""
    if client is not None:
        return client
    env_key = os.environ.get("LANGSMITH_API_KEY", "").strip()
    api_key = env_key or str(get_settings().LANGSMITH_API_KEY or "").strip()
    if not api_key:
        raise RuntimeError(
            "LANGSMITH_API_KEY is not set in the environment/settings; cannot upload."
        )
    from langsmith import Client

    return Client(api_key=api_key)


def build_dry_run_upload_plan(
    *,
    dataset_spec: DatasetSpec,
    example_count: int,
    counts: dict[str, int] | None = None,
    experiments: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Build a zero-network dry-run upload plan describing datasets and experiments."""
    return {
        "dry_run_upload": True,
        "network_calls": 0,
        "datasets": [
            {
                "dataset_name": dataset_spec.dataset_name,
                "dataset_sha256": dataset_spec.dataset_sha256,
                "source_files": list(dataset_spec.source_files),
                "is_composite": dataset_spec.is_composite,
                "example_count": int(example_count),
                "excluded_policy_pending_count": int((counts or {}).get("policy_pending", 0)),
                "excluded_infra_count": int((counts or {}).get("infra_fixtures", 0)),
            }
        ],
        "experiments": list(experiments),
    }


def format_dry_run_upload_plan(plan: dict[str, Any]) -> str:
    """Format a dry-run upload plan as concise human-readable text."""
    lines = ["LangSmith Upload Dry Run (zero network calls, zero LLM calls):"]
    for ds in plan.get("datasets", []):
        lines.append(
            f"  Dataset: {ds['dataset_name']} | examples={ds['example_count']} "
            f"| sha={str(ds['dataset_sha256'])[:12]} | files={ds['source_files']} "
            f"| excluded_pending={ds.get('excluded_policy_pending_count', 0)} "
            f"| excluded_infra={ds.get('excluded_infra_count', 0)}"
        )
    for exp in plan.get("experiments", []):
        meta = exp.get("metadata", {})
        flags = meta.get("flags", {})
        lines.append(
            f"  Experiment: {exp['experiment_name']} | kind={exp.get('kind')} "
            f"| num_repetitions={exp.get('num_repetitions', 1)}"
        )
        lines.append(
            f"    metadata: git_commit={meta.get('git_commit')} "
            f"prompt_hash={str(meta.get('prompt_hash', ''))[:12]} "
            f"model={meta.get('model')} repeats={meta.get('repeats')} "
            f"evaluator_version={meta.get('evaluator_version')} "
            f"cost_est=${float(meta.get('estimated_cost_usd', 0.0)):.6f} "
            f"fallbacks={meta.get('agent_fallbacks_to_legacy', 0)}"
        )
        lines.append(f"    flags: {flags}")
        lines.append(f"    pass_fail_feedback: {exp.get('pass_fail_feedback_keys', [])}")
        lines.append(f"    info_feedback: {exp.get('informational_feedback_keys', [])}")
    return "\n".join(lines)


def run_langsmith_experiment(
    *,
    target: Callable[[dict[str, Any]], dict[str, Any]],
    client: Any,
    dataset_spec: DatasetSpec,
    examples_payload: Sequence[dict[str, Any]],
    evaluators: Sequence[Callable[[Any, Any], Any]],
    experiment_name: str,
    metadata: dict[str, Any],
    num_repetitions: int = 1,
    finalize_metadata_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[Any]]:
    """Sync dataset idempotently, run langsmith.evaluate with safety checks, update metadata."""
    from langsmith import evaluate

    assert_safe_for_upload(metadata, context="experiment_metadata")
    dataset, synced_examples, sync_summary = sync_dataset_examples(
        client=client,
        dataset_spec=dataset_spec,
        examples_payload=examples_payload,
    )

    safety_error: list[PreUploadSafetyError] = []

    def _safe_target(inputs: dict[str, Any]) -> dict[str, Any]:
        out = target(inputs)
        try:
            assert_safe_for_upload(out, context="target_output")
        except PreUploadSafetyError as exc:
            safety_error.append(exc)
            raise
        return out

    exp_results = evaluate(
        _safe_target,
        data=synced_examples,
        evaluators=evaluators,
        experiment_prefix=experiment_name,
        metadata=dict(metadata),
        num_repetitions=num_repetitions,
        max_concurrency=1,
        client=client,
        upload_runs=True,
        disable_evaluator_tracing=True,
    )
    rows = list(exp_results)
    if safety_error:
        raise safety_error[0]

    final_metadata = finalize_metadata_fn(dict(metadata)) if finalize_metadata_fn else dict(metadata)
    assert_safe_for_upload(final_metadata, context="final_experiment_metadata")

    exp_id = getattr(exp_results, "experiment_id", None)
    if exp_id is not None and hasattr(client, "update_project"):
        client.update_project(exp_id, metadata=final_metadata)

    receipt = {
        "experiment_name": str(getattr(exp_results, "experiment_name", experiment_name)),
        "experiment_prefix": experiment_name,
        "experiment_id": str(exp_id) if exp_id is not None else None,
        "dataset_name": dataset_spec.dataset_name,
        "dataset_id": str(getattr(dataset, "id", sync_summary["dataset_id"])),
        "dataset_sha256": dataset_spec.dataset_sha256,
        "num_repetitions": int(num_repetitions),
        "sync": sync_summary,
        "metadata": final_metadata,
    }
    return receipt, rows

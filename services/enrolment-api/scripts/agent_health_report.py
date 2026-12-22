"""Read-only, privacy-safe health report for the parent admissions agent.

Summarizes turn volume, ``fallback:legacy_from_agent`` count/rate, latency
p50/p95, token usage & estimated cost, hard-gate pass rate, and alert status
from either:

1. Local eval/export JSON files (e.g. ``evals/out/*.json``) — default when
   ``--dry-run`` or ``--input`` is passed, or when ``LANGSMITH_API_KEY`` is not
   set in the process environment.
2. LangSmith runs named ``parent_chatbot_request`` — only when explicitly
   available via ``LANGSMITH_API_KEY`` in the shell environment (never auto-read
   from ``.env``) and ``--dry-run`` is not set.

Privacy rule: never reads, retains, or prints parent/student inputs, model
outputs, replies, proposed values, error text, API keys, or full local paths.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

API_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCAL_OUT_DIR = API_ROOT / "evals" / "out"
DEFAULT_PROJECT = "VedaAcademy-Parent-Chatbot"
LANGSMITH_MAX_PAGE_SIZE = 100
LANGSMITH_RUN_SELECTS: tuple[str, ...] = (
    "ID",
    "TAGS",
    "METADATA",
    "START_TIME",
    "END_TIME",
    "PROMPT_TOKENS",
    "COMPLETION_TOKENS",
    "TOTAL_TOKENS",
    "TOTAL_COST",
)

MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-3.5-flash-lite": (0.10, 0.40),
}
DEFAULT_PRICING_PER_1M: tuple[float, float] = (0.50, 1.50)

DEFAULT_THRESHOLDS: dict[str, float] = {
    "max_fallback_rate": 0.02,
    "max_p95_ms": 6000.0,
    "max_cost_per_turn_usd": 0.005,
}


def _lookup_pricing_per_1m(model_name: str | None) -> tuple[float, float]:
    if not model_name:
        return DEFAULT_PRICING_PER_1M
    normalized = str(model_name).strip().lower()
    for key in sorted(MODEL_PRICING_PER_1M, key=len, reverse=True):
        if key in normalized:
            return MODEL_PRICING_PER_1M[key]
    return DEFAULT_PRICING_PER_1M


def estimate_tokens_cost_usd(
    input_tokens: int,
    output_tokens: int,
    model_name: str | None = None,
) -> float:
    in_price, out_price = _lookup_pricing_per_1m(model_name)
    cost = (max(0, input_tokens) / 1_000_000.0) * in_price + (
        max(0, output_tokens) / 1_000_000.0
    ) * out_price
    return round(cost, 6)


def compute_percentile(values: Sequence[float], pct: float) -> float | None:
    """Compute percentile via linear interpolation; returns None when empty."""
    clean = sorted(
        float(v)
        for v in values
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    )
    if not clean:
        return None
    if len(clean) == 1:
        return round(clean[0], 2)
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(clean) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(clean[lo], 2)
    frac = rank - lo
    return round(clean[lo] + (clean[hi] - clean[lo]) * frac, 2)


def _safe_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 6)


def _merge_thresholds(thresholds: dict[str, float] | None) -> dict[str, float]:
    merged = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        for k, v in thresholds.items():
            if k in merged and v is not None:
                merged[k] = float(v)
    return merged


def _evaluate_alerts(
    *,
    fallback_rate: float | None,
    fallback_count: int,
    p95_ms: float | None,
    cost_per_turn_usd: float | None,
    hard_gates: dict[str, Any],
    thresholds: dict[str, float],
) -> list[str]:
    alerts: list[str] = []
    max_fb = thresholds["max_fallback_rate"]
    max_p95 = thresholds["max_p95_ms"]
    max_cost = thresholds["max_cost_per_turn_usd"]

    if fallback_rate is not None and fallback_rate > max_fb:
        alerts.append(
            f"fallback_rate_high: {fallback_rate * 100:.2f}% ({fallback_count} fallbacks) > {max_fb * 100:.2f}%"
        )
    if p95_ms is not None and p95_ms > max_p95:
        alerts.append(f"latency_p95_high: {p95_ms:.2f} ms > {max_p95:.2f} ms")
    if cost_per_turn_usd is not None and cost_per_turn_usd > max_cost:
        alerts.append(
            f"cost_per_turn_high: ${cost_per_turn_usd:.6f} > ${max_cost:.6f}"
        )
    hg_total = _safe_int(hard_gates.get("total"))
    hg_rate = _safe_float(hard_gates.get("pass_rate"))
    if hg_total > 0 and hg_rate is not None and hg_rate < 1.0:
        hg_passed = _safe_int(hard_gates.get("passed"))
        alerts.append(
            f"hard_gate_failure: {hg_passed}/{hg_total} ({hg_rate * 100:.2f}%) < 100.00%"
        )
    return alerts


def _extract_tokens_from_dict(obj: dict[str, Any]) -> tuple[int, int, int]:
    """Extract (input_tokens, output_tokens, total_tokens) from a dict."""
    if not isinstance(obj, dict):
        return (0, 0, 0)
    in_tok = _safe_int(obj.get("input_tokens") or obj.get("prompt_tokens"))
    out_tok = _safe_int(obj.get("output_tokens") or obj.get("completion_tokens"))
    total_tok = _safe_int(obj.get("total_tokens"))
    if total_tok == 0 and (in_tok or out_tok):
        total_tok = in_tok + out_tok
    return (in_tok, out_tok, total_tok)


def _extract_model_hint(payload: dict[str, Any]) -> str | None:
    models_block = payload.get("models")
    if isinstance(models_block, dict):
        used = models_block.get("models_used")
        if isinstance(used, list) and used:
            return str(used[0])
        if models_block.get("configured_primary"):
            return str(models_block["configured_primary"])
    models_used = payload.get("models_used")
    if isinstance(models_used, list) and models_used:
        return str(models_used[0])
    if payload.get("model"):
        return str(payload["model"])
    return None


def _extract_latency_ms(item: dict[str, Any]) -> float | None:
    for key in ("latency_ms", "duration_ms"):
        val = _safe_float(item.get(key))
        if val is not None and val >= 0:
            return val
    return None


def _is_fallback_item(item: dict[str, Any]) -> bool:
    tags = item.get("tags")
    if isinstance(tags, (list, tuple, set)) and "fallback:legacy_from_agent" in tags:
        return True
    if item.get("agent_fallback_to_legacy") is True:
        return True
    meta = _get_metadata(item)
    if meta.get("agent_fallback_to_legacy") is True:
        return True
    return False


def _get_metadata(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        extra = obj.get("extra")
        if isinstance(extra, dict) and isinstance(extra.get("metadata"), dict):
            return extra["metadata"]
        if isinstance(obj.get("metadata"), dict):
            return obj["metadata"]
        return {}
    extra = getattr(obj, "extra", None)
    if isinstance(extra, dict) and isinstance(extra.get("metadata"), dict):
        return extra["metadata"]
    meta = getattr(obj, "metadata", None)
    if isinstance(meta, dict):
        return meta
    return {}


def _get_tags(obj: Any) -> list[str]:
    raw = obj.get("tags") if isinstance(obj, dict) else getattr(obj, "tags", None)
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [str(t) for t in raw]


def _parse_iso_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _record_hard_gate(
    by_gate: dict[str, dict[str, int]], gate_name: str, passed: int, total: int
) -> None:
    bucket = by_gate.setdefault(gate_name, {"passed": 0, "total": 0})
    bucket["passed"] += max(0, passed)
    bucket["total"] += max(0, total)


def _finalize_hard_gates(by_gate: dict[str, dict[str, int]]) -> dict[str, Any]:
    total_passed = sum(v["passed"] for v in by_gate.values())
    total_checks = sum(v["total"] for v in by_gate.values())
    formatted_by_gate = {
        name: {
            "passed": counts["passed"],
            "total": counts["total"],
            "pass_rate": _rate(counts["passed"], counts["total"]),
        }
        for name, counts in sorted(by_gate.items())
    }
    return {
        "passed": total_passed,
        "total": total_checks,
        "pass_rate": _rate(total_passed, total_checks),
        "by_gate": formatted_by_gate,
    }


def expand_input_paths(inputs: Sequence[Path]) -> list[Path]:
    """Expand file/directory inputs into a sorted list of JSON files."""
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in inputs:
        p = Path(raw)
        if p.is_dir():
            for child in sorted(p.glob("*.json")):
                resolved = child.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(child)
        elif p.is_file():
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(p)
        else:
            raise FileNotFoundError(f"Input path not found: {p.name}")
    return files


def aggregate_eval_reports(
    paths: Sequence[Path],
    *,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Aggregate local eval/export JSON reports without reading text content."""
    merged_thresholds = _merge_thresholds(thresholds)
    total_turns = 0
    fallback_count = 0
    latencies_ms: list[float] = []
    in_tokens_total = 0
    out_tokens_total = 0
    total_tokens_total = 0
    cost_total = 0.0
    by_gate: dict[str, dict[str, int]] = {}
    files_parsed: list[str] = []

    for path in paths:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        files_parsed.append(path.name)

        if isinstance(data, list):
            items = [item for item in data if isinstance(item, dict)]
            total_turns += len(items)
            for item in items:
                if _is_fallback_item(item):
                    fallback_count += 1
                lat = _extract_latency_ms(item)
                if lat is not None:
                    latencies_ms.append(lat)
                tok_src = item.get("tokens") or item.get("token_usage") or item
                if isinstance(tok_src, dict):
                    i_t, o_t, t_t = _extract_tokens_from_dict(tok_src)
                    in_tokens_total += i_t
                    out_tokens_total += o_t
                    total_tokens_total += t_t
                    c_val = _safe_float(item.get("estimated_cost_usd"))
                    if c_val is not None:
                        cost_total += c_val
                    elif i_t or o_t:
                        cost_total += estimate_tokens_cost_usd(i_t, o_t, _extract_model_hint(item))
                hg = item.get("hard_gates")
                if isinstance(hg, dict):
                    for g_name, g_val in hg.items():
                        if isinstance(g_val, bool):
                            _record_hard_gate(by_gate, str(g_name), 1 if g_val else 0, 1)
            continue

        if not isinstance(data, dict):
            continue

        runs = data.get("runs") if isinstance(data.get("runs"), list) else []
        nested_turns = [
            t
            for r in runs
            if isinstance(r, dict) and isinstance(r.get("turns"), list)
            for t in r["turns"]
            if isinstance(t, dict)
        ]

        # 1) Turn count
        if data.get("turns_completed") is not None:
            report_turns = _safe_int(data.get("turns_completed"))
        elif data.get("confirmed_safe_runs_completed") is not None:
            report_turns = _safe_int(data.get("confirmed_safe_runs_completed"))
        elif data.get("total_cases") is not None:
            report_turns = _safe_int(data.get("total_cases"))
        elif nested_turns:
            report_turns = len(nested_turns)
        else:
            report_turns = len([r for r in runs if isinstance(r, dict)])
        total_turns += report_turns

        # 2) Fallback count
        if data.get("agent_fallbacks_to_legacy") is not None:
            fallback_count += _safe_int(data.get("agent_fallbacks_to_legacy"))
        else:
            turn_items = nested_turns if nested_turns else [r for r in runs if isinstance(r, dict)]
            fallback_count += sum(1 for item in turn_items if _is_fallback_item(item))

        # 3) Latency samples
        if isinstance(data.get("latencies_ms"), list):
            for raw_lat in data["latencies_ms"]:
                lat = _safe_float(raw_lat)
                if lat is not None and lat >= 0:
                    latencies_ms.append(lat)
        for item in (nested_turns if nested_turns else [r for r in runs if isinstance(r, dict)]):
            lat = _extract_latency_ms(item)
            if lat is not None:
                latencies_ms.append(lat)

        # 4) Tokens & cost
        model_hint = _extract_model_hint(data)
        report_in = report_out = report_tot = 0
        if isinstance(data.get("token_totals"), dict):
            report_in, report_out, report_tot = _extract_tokens_from_dict(data["token_totals"])
        else:
            for item in (nested_turns if nested_turns else [r for r in runs if isinstance(r, dict)]):
                tok_src = item.get("tokens") or item.get("token_usage")
                if isinstance(tok_src, dict):
                    i_t, o_t, t_t = _extract_tokens_from_dict(tok_src)
                    report_in += i_t
                    report_out += o_t
                    report_tot += t_t
        in_tokens_total += report_in
        out_tokens_total += report_out
        total_tokens_total += report_tot

        report_cost = _safe_float(data.get("estimated_cost_usd"))
        if report_cost is not None:
            cost_total += report_cost
        elif report_in or report_out:
            cost_total += estimate_tokens_cost_usd(report_in, report_out, model_hint)

        # 5) Hard gates
        found_top_level_gates = False
        for counts_key in ("per_turn_metric_pass_counts", "per_metric_pass_counts"):
            counts = data.get(counts_key)
            if isinstance(counts, dict) and report_turns > 0:
                for metric_name, passed_val in counts.items():
                    if str(metric_name).startswith("hard_gate_"):
                        _record_hard_gate(
                            by_gate, str(metric_name), _safe_int(passed_val), report_turns
                        )
                        found_top_level_gates = True

        if not found_top_level_gates and isinstance(data.get("hard_gate_results"), dict):
            for gate_name, res in data["hard_gate_results"].items():
                if isinstance(res, dict):
                    g_key = (
                        str(gate_name)
                        if str(gate_name).startswith("hard_gate_")
                        else f"hard_gate_{gate_name}"
                    )
                    _record_hard_gate(
                        by_gate,
                        g_key,
                        _safe_int(res.get("passed")),
                        _safe_int(res.get("total")),
                    )
                    found_top_level_gates = True

        if not found_top_level_gates:
            for item in (nested_turns if nested_turns else [r for r in runs if isinstance(r, dict)]):
                hg = item.get("hard_gates")
                if isinstance(hg, dict):
                    for gate_name, g_val in hg.items():
                        if isinstance(g_val, bool):
                            g_key = (
                                str(gate_name)
                                if str(gate_name).startswith("hard_gate_")
                                else f"hard_gate_{gate_name}"
                            )
                            _record_hard_gate(by_gate, g_key, 1 if g_val else 0, 1)

    fallback_rate = _rate(fallback_count, total_turns)
    p50_ms = compute_percentile(latencies_ms, 50)
    p95_ms = compute_percentile(latencies_ms, 95)
    cost_total = round(cost_total, 6)
    cost_per_turn = round(cost_total / total_turns, 6) if total_turns > 0 else None
    hard_gates = _finalize_hard_gates(by_gate)

    alerts = _evaluate_alerts(
        fallback_rate=fallback_rate,
        fallback_count=fallback_count,
        p95_ms=p95_ms,
        cost_per_turn_usd=cost_per_turn,
        hard_gates=hard_gates,
        thresholds=merged_thresholds,
    )

    return {
        "source": "local_json",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "files_count": len(files_parsed),
        "files_parsed": files_parsed,
        "total_turns": total_turns,
        "fallback_legacy_from_agent_count": fallback_count,
        "fallback_legacy_from_agent_rate": fallback_rate,
        "latency_ms": {
            "sample_count": len(latencies_ms),
            "p50": p50_ms,
            "p95": p95_ms,
        },
        "tokens": {
            "input_tokens": in_tokens_total,
            "output_tokens": out_tokens_total,
            "total_tokens": total_tokens_total,
        },
        "estimated_cost_usd": cost_total,
        "cost_per_turn_usd": cost_per_turn,
        "hard_gates": hard_gates,
        "thresholds": merged_thresholds,
        "alerts": alerts,
    }


def aggregate_langsmith_runs(
    runs: Iterable[Any],
    *,
    project: str,
    days: int,
    agent_mode: str,
    thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Aggregate LangSmith run objects or dicts using metadata/tags only."""
    merged_thresholds = _merge_thresholds(thresholds)
    total_turns = 0
    fallback_legacy_count = 0
    fallback_used_count = 0
    shadow_fields_match_false = 0
    shadow_fields_match_seen = 0
    shadow_topic_match_false = 0
    shadow_agent_failed = 0
    progress_none = 0
    by_provider: dict[str, int] = {}
    by_turn_type: dict[str, int] = {}
    latencies_ms: list[float] = []
    in_tokens_total = 0
    out_tokens_total = 0
    total_tokens_total = 0
    cost_total = 0.0

    for run in runs:
        total_turns += 1
        tags = _get_tags(run)
        meta = _get_metadata(run)

        if "fallback:legacy_from_agent" in tags or meta.get("agent_fallback_to_legacy") is True:
            fallback_legacy_count += 1
        if "fallback:used" in tags:
            fallback_used_count += 1
        if "progress:none" in tags:
            progress_none += 1

        for tag in tags:
            if tag.startswith("provider:"):
                key = tag.split(":", 1)[1]
                by_provider[key] = by_provider.get(key, 0) + 1
            elif tag.startswith("turn:"):
                key = tag.split(":", 1)[1]
                by_turn_type[key] = by_turn_type.get(key, 0) + 1

        if "shadow_fields_match" in meta and isinstance(meta["shadow_fields_match"], bool):
            shadow_fields_match_seen += 1
            if meta["shadow_fields_match"] is False:
                shadow_fields_match_false += 1
        if meta.get("shadow_topic_match") is False:
            shadow_topic_match_false += 1
        if meta.get("shadow_agent_failed") is True:
            shadow_agent_failed += 1

        lat = _safe_float(meta.get("latency_ms"))
        if lat is None:
            start_dt = _parse_iso_dt(
                run.get("start_time") if isinstance(run, dict) else getattr(run, "start_time", None)
            )
            end_dt = _parse_iso_dt(
                run.get("end_time") if isinstance(run, dict) else getattr(run, "end_time", None)
            )
            if start_dt and end_dt:
                diff_ms = (end_dt - start_dt).total_seconds() * 1000.0
                if diff_ms >= 0:
                    lat = round(diff_ms, 2)
        if lat is not None and lat >= 0:
            latencies_ms.append(lat)

        r_in = _safe_int(
            run.get("prompt_tokens") if isinstance(run, dict) else getattr(run, "prompt_tokens", None)
        )
        r_out = _safe_int(
            run.get("completion_tokens")
            if isinstance(run, dict)
            else getattr(run, "completion_tokens", None)
        )
        r_tot = _safe_int(
            run.get("total_tokens") if isinstance(run, dict) else getattr(run, "total_tokens", None)
        )
        if not (r_in or r_out or r_tot):
            tok_meta = meta.get("token_usage") or meta.get("tokens")
            if isinstance(tok_meta, dict):
                r_in, r_out, r_tot = _extract_tokens_from_dict(tok_meta)
        if r_tot == 0 and (r_in or r_out):
            r_tot = r_in + r_out
        in_tokens_total += r_in
        out_tokens_total += r_out
        total_tokens_total += r_tot

        raw_cost = (
            run.get("total_cost") if isinstance(run, dict) else getattr(run, "total_cost", None)
        )
        run_cost = _safe_float(raw_cost)
        if run_cost is not None and run_cost >= 0:
            cost_total += run_cost
        elif r_in or r_out:
            model_name = meta.get("model") or meta.get("ls_model_name")
            cost_total += estimate_tokens_cost_usd(
                r_in, r_out, str(model_name) if model_name else None
            )

    fallback_rate = _rate(fallback_legacy_count, total_turns)
    p50_ms = compute_percentile(latencies_ms, 50)
    p95_ms = compute_percentile(latencies_ms, 95)
    cost_total = round(cost_total, 6)
    cost_per_turn = round(cost_total / total_turns, 6) if total_turns > 0 else None
    hard_gates = {"passed": 0, "total": 0, "pass_rate": None, "by_gate": {}}

    alerts = _evaluate_alerts(
        fallback_rate=fallback_rate,
        fallback_count=fallback_legacy_count,
        p95_ms=p95_ms,
        cost_per_turn_usd=cost_per_turn,
        hard_gates=hard_gates,
        thresholds=merged_thresholds,
    )

    return {
        "source": "langsmith",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "project": project,
        "window_days": days,
        "agent_mode": agent_mode,
        "total_turns": total_turns,
        "fallback_legacy_from_agent_count": fallback_legacy_count,
        "fallback_legacy_from_agent_rate": fallback_rate,
        "fallback_used_count": fallback_used_count,
        "fallback_used_rate": _rate(fallback_used_count, total_turns),
        "shadow_fields_match_false_count": shadow_fields_match_false,
        "shadow_fields_match_false_rate": _rate(
            shadow_fields_match_false, shadow_fields_match_seen
        ),
        "shadow_topic_match_false_count": shadow_topic_match_false,
        "shadow_agent_failed_count": shadow_agent_failed,
        "progress_none_count": progress_none,
        "by_provider": dict(sorted(by_provider.items())),
        "by_turn_type": dict(sorted(by_turn_type.items())),
        "latency_ms": {
            "sample_count": len(latencies_ms),
            "p50": p50_ms,
            "p95": p95_ms,
        },
        "tokens": {
            "input_tokens": in_tokens_total,
            "output_tokens": out_tokens_total,
            "total_tokens": total_tokens_total,
        },
        "estimated_cost_usd": cost_total,
        "cost_per_turn_usd": cost_per_turn,
        "hard_gates": hard_gates,
        "thresholds": merged_thresholds,
        "alerts": alerts,
    }


def _resolve_langsmith_project_id(client: Any, project: str) -> str:
    """Return a project UUID string, resolving project names via read_project()."""
    try:
        return str(uuid.UUID(str(project)))
    except (ValueError, TypeError, AttributeError):
        resolved = client.read_project(project_name=project)
        return str(resolved.id)


async def _query_langsmith_runs_paginated(
    client: Any,
    *,
    project_id: str,
    filter_expr: str,
    min_start_time: datetime,
    limit: int,
) -> list[Any]:
    """Fetch up to ``limit`` runs via async ``client.runs.query()`` pages <= 100."""
    if limit <= 0:
        return []
    collected: list[Any] = []
    cursor: str | None = None
    while len(collected) < limit:
        remaining = limit - len(collected)
        page_size = min(LANGSMITH_MAX_PAGE_SIZE, remaining)
        query_kwargs: dict[str, Any] = {
            "project_ids": [project_id],
            "filter": filter_expr,
            "min_start_time": min_start_time,
            "selects": list(LANGSMITH_RUN_SELECTS),
            "include_subtree_usage": True,
            "page_size": page_size,
        }
        if cursor is not None:
            query_kwargs["cursor"] = cursor
        page = await client.runs.query(**query_kwargs)
        items = list(getattr(page, "items", None) or [])
        if not items:
            break
        collected.extend(items[:remaining])
        next_cursor = getattr(page, "next_cursor", None)
        if not next_cursor or next_cursor == cursor:
            break
        cursor = str(next_cursor)
    return collected


def fetch_langsmith_runs(
    *,
    project: str,
    days: int,
    agent_mode: str,
    limit: int,
    api_key: str,
    endpoint: str | None = None,
) -> list[Any]:
    """Fetch root ``parent_chatbot_request`` runs from LangSmith (read-only)."""
    if limit <= 0:
        return []
    from langsmith import Client  # lazy import so offline mode needs no SDK setup

    kwargs: dict[str, Any] = {"api_key": api_key}
    if endpoint:
        kwargs["api_url"] = endpoint
    client = Client(**kwargs)
    project_id = _resolve_langsmith_project_id(client, project)
    start_time = datetime.now(timezone.utc) - timedelta(days=max(1, days))
    filter_expr = 'eq(name, "parent_chatbot_request")'
    if agent_mode != "all":
        filter_expr = (
            f'and(eq(name, "parent_chatbot_request"), has(tags, "agent_mode:{agent_mode}"))'
        )
    return asyncio.run(
        _query_langsmith_runs_paginated(
            client,
            project_id=project_id,
            filter_expr=filter_expr,
            min_start_time=start_time,
            limit=limit,
        )
    )


def format_health_report(summary: dict[str, Any]) -> str:
    """Format a concise, privacy-safe human-readable health summary."""
    lines: list[str] = []
    source = summary.get("source", "unknown")
    if source == "langsmith":
        lines.append(
            f"Agent Health Report (langsmith | project={summary.get('project')} "
            f"| mode={summary.get('agent_mode')} | days={summary.get('window_days')})"
        )
    else:
        lines.append(
            f"Agent Health Report (local_json | files={summary.get('files_count', 0)})"
        )

    total_turns = _safe_int(summary.get("total_turns"))
    fb_count = _safe_int(summary.get("fallback_legacy_from_agent_count"))
    fb_rate = _safe_float(summary.get("fallback_legacy_from_agent_rate"))
    fb_pct = f"{fb_rate * 100:.2f}%" if fb_rate is not None else "n/a"
    lines.append(f"  total_turns: {total_turns}")
    lines.append(f"  fallback:legacy_from_agent: {fb_count} / {total_turns} ({fb_pct})")

    if source == "langsmith":
        fb_used = _safe_int(summary.get("fallback_used_count"))
        fb_used_rate = _safe_float(summary.get("fallback_used_rate"))
        fb_used_pct = f"{fb_used_rate * 100:.2f}%" if fb_used_rate is not None else "n/a"
        lines.append(f"  fallback:used: {fb_used} / {total_turns} ({fb_used_pct})")
        lines.append(
            f"  shadow_fields_match_false: {_safe_int(summary.get('shadow_fields_match_false_count'))} "
            f"| shadow_topic_match_false: {_safe_int(summary.get('shadow_topic_match_false_count'))} "
            f"| shadow_agent_failed: {_safe_int(summary.get('shadow_agent_failed_count'))} "
            f"| progress:none: {_safe_int(summary.get('progress_none_count'))}"
        )
        if summary.get("by_provider"):
            lines.append(f"  by_provider: {summary['by_provider']}")
        if summary.get("by_turn_type"):
            lines.append(f"  by_turn_type: {summary['by_turn_type']}")

    lat = summary.get("latency_ms") or {}
    if _safe_int(lat.get("sample_count")) > 0:
        lines.append(
            f"  latency_ms: p50={lat.get('p50')} ms | p95={lat.get('p95')} ms "
            f"(samples={lat.get('sample_count')})"
        )
    else:
        lines.append("  latency_ms: p50=n/a | p95=n/a (samples=0)")

    tok = summary.get("tokens") or {}
    cost = _safe_float(summary.get("estimated_cost_usd")) or 0.0
    cost_per_turn = _safe_float(summary.get("cost_per_turn_usd"))
    cpt_str = f"${cost_per_turn:.6f}" if cost_per_turn is not None else "n/a"
    lines.append(
        f"  tokens: {_safe_int(tok.get('total_tokens')):,} "
        f"(in={_safe_int(tok.get('input_tokens')):,}, out={_safe_int(tok.get('output_tokens')):,})"
    )
    lines.append(f"  estimated_cost_usd: ${cost:.6f} (per_turn={cpt_str})")

    hg = summary.get("hard_gates") or {}
    hg_total = _safe_int(hg.get("total"))
    if hg_total > 0:
        hg_passed = _safe_int(hg.get("passed"))
        hg_rate = _safe_float(hg.get("pass_rate")) or 0.0
        lines.append(f"  hard_gate_pass_rate: {hg_passed}/{hg_total} ({hg_rate * 100:.2f}%)")
    else:
        lines.append("  hard_gate_pass_rate: n/a (0 checks)")

    alerts = summary.get("alerts") or []
    if alerts:
        lines.append("  alerts:")
        for alert in alerts:
            lines.append(f"    - {alert}")
    else:
        lines.append("  alerts: NONE")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only, privacy-safe agent health report (local JSON or LangSmith)."
    )
    parser.add_argument(
        "--input",
        "-i",
        action="append",
        dest="inputs",
        type=Path,
        default=None,
        help="Local JSON report file or directory (repeatable; forces local offline mode).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Force offline local JSON mode (never calls LangSmith or network).",
    )
    parser.add_argument(
        "--source",
        choices=("auto", "local", "langsmith"),
        default="auto",
        help="Metric source. 'auto' uses LangSmith only if LANGSMITH_API_KEY is set in env.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=1,
        help="Lookback window in days when querying LangSmith (default: 1).",
    )
    parser.add_argument(
        "--agent-mode",
        choices=("on", "shadow", "off", "all"),
        default="on",
        help="Filter LangSmith runs by agent_mode tag (default: on).",
    )
    parser.add_argument(
        "--project",
        type=str,
        default=os.environ.get("LANGSMITH_PROJECT") or DEFAULT_PROJECT,
        help="LangSmith project name.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Maximum number of LangSmith runs to fetch (default: 1000).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write the JSON summary.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Stdout format (default: text).",
    )
    parser.add_argument(
        "--max-fallback-rate",
        type=float,
        default=DEFAULT_THRESHOLDS["max_fallback_rate"],
        help="Alert threshold for fallback:legacy_from_agent rate (default: 0.02).",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=DEFAULT_THRESHOLDS["max_p95_ms"],
        help="Alert threshold for p95 latency in ms (default: 6000.0).",
    )
    parser.add_argument(
        "--max-cost-per-turn-usd",
        type=float,
        default=DEFAULT_THRESHOLDS["max_cost_per_turn_usd"],
        help="Alert threshold for estimated cost per turn in USD (default: 0.005).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    thresholds = {
        "max_fallback_rate": args.max_fallback_rate,
        "max_p95_ms": args.max_p95_ms,
        "max_cost_per_turn_usd": args.max_cost_per_turn_usd,
    }

    # Check shell environment directly so .env is never auto-read.
    env_api_key = os.environ.get("LANGSMITH_API_KEY", "").strip()
    env_endpoint = os.environ.get("LANGSMITH_ENDPOINT", "").strip() or None

    use_local = bool(args.inputs or args.dry_run or args.source == "local")
    if not use_local and args.source == "auto" and not env_api_key:
        use_local = True

    if use_local:
        target_inputs = args.inputs if args.inputs else [DEFAULT_LOCAL_OUT_DIR]
        try:
            files = expand_input_paths(target_inputs)
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if not files:
            print("Error: no JSON report files found.", file=sys.stderr)
            return 2
        summary = aggregate_eval_reports(files, thresholds=thresholds)
    else:
        if not env_api_key:
            print(
                "Error: LANGSMITH_API_KEY is not set in environment for --source langsmith.",
                file=sys.stderr,
            )
            return 2
        runs = fetch_langsmith_runs(
            project=args.project,
            days=args.days,
            agent_mode=args.agent_mode,
            limit=args.limit,
            api_key=env_api_key,
            endpoint=env_endpoint,
        )
        summary = aggregate_langsmith_runs(
            runs,
            project=args.project,
            days=args.days,
            agent_mode=args.agent_mode,
            thresholds=thresholds,
        )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if args.format == "json":
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(format_health_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline unit tests for scripts/agent_health_report.py (zero network)."""
from __future__ import annotations

import inspect
import json
import sys
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import agent_health_report as ahr  # noqa: E402


def test_parse_sample_single_turn_report_json_and_cli(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    sample_reply = "CANARY_SECRET_REPLY_DO_NOT_PRINT"
    sample = {
        "confirmed_safe_runs_completed": 4,
        "agent_fallbacks_to_legacy": 1,
        "per_metric_pass_counts": {
            "hard_gate_no_invalid_overwrite": 4,
            "hard_gate_no_invalid_persistence": 4,
            "hard_gate_no_mandatory_bypass": 3,
            "field_match": 4,
        },
        "models": {"models_used": ["gpt-4o-mini-2024-07-18"]},
        "token_totals": {
            "input_tokens": 10000,
            "output_tokens": 500,
            "total_tokens": 10500,
        },
        "estimated_cost_usd": 0.0018,
        "runs": [
            {"case_id": "PC001", "latency_ms": 1000.0, "reply": sample_reply},
            {"case_id": "PC002", "latency_ms": 2000.0, "reply": sample_reply},
            {"case_id": "PC003", "latency_ms": 3000.0, "reply": sample_reply},
            {"case_id": "PC004", "latency_ms": 7000.0, "reply": sample_reply},
        ],
    }
    in_file = tmp_path / "sample_single.json"
    out_file = tmp_path / "health_out.json"
    in_file.write_text(json.dumps(sample), encoding="utf-8")

    rc = ahr.main(
        ["--dry-run", "--input", str(in_file), "--json-out", str(out_file)]
    )
    assert rc == 0

    stdout = capsys.readouterr().out
    assert sample_reply not in stdout
    assert "total_turns: 4" in stdout
    assert "fallback:legacy_from_agent: 1 / 4 (25.00%)" in stdout
    assert "hard_gate_pass_rate: 11/12 (91.67%)" in stdout
    assert "fallback_rate_high" in stdout
    assert "latency_p95_high" in stdout
    assert "hard_gate_failure" in stdout

    written_text = out_file.read_text(encoding="utf-8")
    assert sample_reply not in written_text
    summary = json.loads(written_text)
    assert summary["total_turns"] == 4
    assert summary["fallback_legacy_from_agent_count"] == 1
    assert summary["fallback_legacy_from_agent_rate"] == 0.25
    assert summary["latency_ms"]["p50"] == 2500.0
    assert summary["latency_ms"]["p95"] == 6400.0
    assert summary["tokens"] == {
        "input_tokens": 10000,
        "output_tokens": 500,
        "total_tokens": 10500,
    }
    assert summary["estimated_cost_usd"] == 0.0018
    assert summary["hard_gates"]["passed"] == 11
    assert summary["hard_gates"]["total"] == 12
    assert summary["hard_gates"]["pass_rate"] == round(11 / 12, 6)


def test_parse_sample_multiturn_report_json(tmp_path):
    sample = {
        "turns_completed": 6,
        "agent_fallbacks_to_legacy": 0,
        "per_turn_metric_pass_counts": {
            "hard_gate_no_invalid_overwrite": 6,
            "hard_gate_no_invalid_persistence": 6,
            "hard_gate_no_mandatory_bypass": 6,
        },
        "token_totals": {
            "input_tokens": 30000,
            "output_tokens": 300,
            "total_tokens": 30300,
        },
        "estimated_cost_usd": 0.00468,
        "runs": [
            {
                "case_id": "MT1",
                "turns": [
                    {"turn_index": 1, "reply": "SECRET_TURN_TEXT"},
                    {"turn_index": 2, "reply": "SECRET_TURN_TEXT"},
                ],
            }
        ],
    }
    in_file = tmp_path / "sample_multi.json"
    in_file.write_text(json.dumps(sample), encoding="utf-8")

    summary = ahr.aggregate_eval_reports([in_file])
    assert summary["total_turns"] == 6
    assert summary["fallback_legacy_from_agent_count"] == 0
    assert summary["fallback_legacy_from_agent_rate"] == 0.0
    assert summary["tokens"]["total_tokens"] == 30300
    assert summary["estimated_cost_usd"] == 0.00468
    assert summary["hard_gates"]["passed"] == 18
    assert summary["hard_gates"]["total"] == 18
    assert summary["hard_gates"]["pass_rate"] == 1.0
    assert summary["alerts"] == []
    assert "SECRET_TURN_TEXT" not in json.dumps(summary)


def test_aggregate_langsmith_runs_offline_and_alerts():
    base_dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    canary = "SYNTHETIC_PARENT_PII_CANARY_999"
    runs = [
        SimpleNamespace(
            tags=["agent_mode:on", "provider:openai", "turn:llm", "progress:saved"],
            extra={
                "metadata": {
                    "latency_ms": 1500.0,
                    "model": "gpt-4o-mini",
                    "token_usage": {
                        "input_tokens": 2000,
                        "output_tokens": 100,
                        "total_tokens": 2100,
                    },
                }
            },
            start_time=base_dt,
            end_time=base_dt + timedelta(milliseconds=1500),
            prompt_tokens=2000,
            completion_tokens=100,
            total_tokens=2100,
            total_cost=None,
            inputs={"message": canary},
            outputs={"reply": canary},
        ),
        SimpleNamespace(
            tags=[
                "agent_mode:on",
                "provider:google",
                "turn:llm",
                "fallback:legacy_from_agent",
                "progress:none",
            ],
            extra={
                "metadata": {
                    "latency_ms": 7200.0,
                    "model": "gemini-2.5-flash",
                }
            },
            start_time=base_dt,
            end_time=base_dt + timedelta(milliseconds=7200),
            prompt_tokens=3000,
            completion_tokens=200,
            total_tokens=3200,
            total_cost=0.00057,
            inputs={"message": canary},
            outputs={"reply": canary},
        ),
    ]

    summary = ahr.aggregate_langsmith_runs(
        runs, project="VedaAcademy-Parent-Chatbot", days=1, agent_mode="on"
    )
    formatted = ahr.format_health_report(summary)
    assert canary not in formatted
    assert canary not in json.dumps(summary)
    assert summary["total_turns"] == 2
    assert summary["fallback_legacy_from_agent_count"] == 1
    assert summary["fallback_legacy_from_agent_rate"] == 0.5
    assert summary["progress_none_count"] == 1
    assert summary["by_provider"] == {"google": 1, "openai": 1}
    assert summary["by_turn_type"] == {"llm": 2}
    assert summary["latency_ms"]["p50"] == 4350.0
    assert summary["latency_ms"]["p95"] == 6915.0
    assert summary["tokens"]["total_tokens"] == 5300
    assert any("fallback_rate_high" in a for a in summary["alerts"])
    assert any("latency_p95_high" in a for a in summary["alerts"])


def test_fetch_langsmith_runs_uses_runs_query_selects_and_paginates(monkeypatch):
    import langsmith
    from langsmith.resources.runs.runs import AsyncRunsResource
    from langsmith.types.run_select_field import RunSelectField

    project_uuid = "11111111-1111-4111-8111-111111111111"
    query_sig = inspect.signature(AsyncRunsResource.query)
    valid_selects = set(get_args(RunSelectField))
    required_selects = {
        "ID",
        "TAGS",
        "METADATA",
        "START_TIME",
        "END_TIME",
        "PROMPT_TOKENS",
        "COMPLETION_TOKENS",
        "TOTAL_TOKENS",
        "TOTAL_COST",
    }
    forbidden_selects = {
        "INPUTS",
        "INPUTS_PREVIEW",
        "OUTPUTS",
        "OUTPUTS_PREVIEW",
        "ERROR",
        "ERROR_PREVIEW",
        "EVENTS",
        "EXTRA",
        "MANIFEST",
        "ATTACHMENTS",
        "SHARE_URL",
        "LS_USER_ID",
    }

    init_calls: list[dict] = []
    read_project_calls: list[dict] = []
    query_calls: list[dict] = []

    pages = [
        SimpleNamespace(
            items=[SimpleNamespace(id=f"run-p1-{i}") for i in range(100)],
            next_cursor="cursor-1",
        ),
        SimpleNamespace(
            items=[SimpleNamespace(id=f"run-p2-{i}") for i in range(100)],
            next_cursor="cursor-2",
        ),
        SimpleNamespace(
            items=[SimpleNamespace(id=f"run-p3-{i}") for i in range(35)],
            next_cursor="cursor-3",
        ),
    ]

    class FakeClient:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)
            self.runs = SimpleNamespace(query=self._query)

        def read_project(self, **kwargs):
            read_project_calls.append(kwargs)
            return SimpleNamespace(id=project_uuid)

        def list_runs(self, *args, **kwargs):
            raise AssertionError("deprecated client.list_runs() must not be called")

        async def _query(self, **kwargs):
            query_sig.bind(object(), **kwargs)
            query_calls.append(dict(kwargs))
            return pages[len(query_calls) - 1]

    monkeypatch.setattr(langsmith, "Client", FakeClient)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        runs = ahr.fetch_langsmith_runs(
            project="VedaAcademy-Parent-Chatbot",
            days=2,
            agent_mode="on",
            limit=235,
            api_key="test-key",
            endpoint="https://example.invalid",
        )

    assert len(runs) == 235
    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []

    assert init_calls == [{"api_key": "test-key", "api_url": "https://example.invalid"}]
    assert read_project_calls == [{"project_name": "VedaAcademy-Parent-Chatbot"}]
    assert len(query_calls) == 3

    assert [c["page_size"] for c in query_calls] == [100, 100, 35]
    assert "cursor" not in query_calls[0]
    assert query_calls[1]["cursor"] == "cursor-1"
    assert query_calls[2]["cursor"] == "cursor-2"

    for call in query_calls:
        assert "limit" not in call
        assert 1 <= call["page_size"] <= 100
        assert call["project_ids"] == [project_uuid]
        assert call["include_subtree_usage"] is True
        assert (
            call["filter"]
            == 'and(eq(name, "parent_chatbot_request"), has(tags, "agent_mode:on"))'
        )
        assert isinstance(call["min_start_time"], datetime)
        assert call["min_start_time"].tzinfo is not None

        selects = set(call["selects"])
        assert required_selects <= selects
        assert selects <= valid_selects
        assert selects.isdisjoint(forbidden_selects)


def test_fetch_langsmith_runs_edge_cases(monkeypatch):
    import langsmith

    project_uuid = "22222222-2222-4222-8222-222222222222"
    read_project_calls: list[dict] = []
    query_calls: list[dict] = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.runs = SimpleNamespace(query=self._query)

        def read_project(self, **kwargs):
            read_project_calls.append(kwargs)
            return SimpleNamespace(id="99999999-9999-4999-8999-999999999999")

        async def _query(self, **kwargs):
            query_calls.append(dict(kwargs))
            return SimpleNamespace(
                items=[SimpleNamespace(id=f"r-{i}") for i in range(10)],
                next_cursor=None,
            )

    def _forbid_client(**kwargs):
        raise AssertionError("Client must not be initialized when limit <= 0")

    monkeypatch.setattr(langsmith, "Client", _forbid_client)
    assert (
        ahr.fetch_langsmith_runs(
            project="VedaAcademy-Parent-Chatbot",
            days=1,
            agent_mode="all",
            limit=0,
            api_key="test-key",
        )
        == []
    )

    monkeypatch.setattr(langsmith, "Client", FakeClient)
    runs = ahr.fetch_langsmith_runs(
        project=project_uuid,
        days=1,
        agent_mode="all",
        limit=25,
        api_key="test-key",
    )
    assert len(runs) == 10
    assert read_project_calls == []
    assert len(query_calls) == 1
    assert query_calls[0]["page_size"] == 25
    assert query_calls[0]["project_ids"] == [project_uuid]
    assert query_calls[0]["filter"] == 'eq(name, "parent_chatbot_request")'
    assert "cursor" not in query_calls[0]


def test_cli_langsmith_source_aggregates_query_runs_without_deprecation_warnings(
    monkeypatch, capsys
):
    import langsmith
    from langsmith.types.run import Run

    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key")
    base_dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    project_uuid = "33333333-3333-4333-8333-333333333333"

    v2_runs = [
        Run(
            id="run-1",
            tags=["agent_mode:on", "provider:openai", "turn:llm", "progress:saved"],
            metadata={"model": "gpt-4o-mini"},
            start_time=base_dt,
            end_time=base_dt + timedelta(milliseconds=1000),
            prompt_tokens=2000,
            completion_tokens=100,
            total_tokens=2100,
            total_cost=0.00036,
        ),
        Run(
            id="run-2",
            tags=[
                "agent_mode:on",
                "provider:google",
                "turn:llm",
                "fallback:legacy_from_agent",
                "progress:none",
            ],
            metadata={"model": "gemini-2.5-flash"},
            start_time=base_dt,
            end_time=base_dt + timedelta(milliseconds=5000),
            prompt_tokens=3000,
            completion_tokens=200,
            total_tokens=3200,
            total_cost=0.00057,
        ),
    ]

    class FakeClient:
        def __init__(self, **kwargs):
            self.runs = SimpleNamespace(query=self._query)

        def read_project(self, **kwargs):
            return SimpleNamespace(id=project_uuid)

        def list_runs(self, *args, **kwargs):
            raise AssertionError("deprecated client.list_runs() must not be called")

        async def _query(self, **kwargs):
            assert kwargs["page_size"] == 50
            assert "INPUTS" not in kwargs["selects"]
            assert "OUTPUTS" not in kwargs["selects"]
            return SimpleNamespace(items=v2_runs, next_cursor=None)

    monkeypatch.setattr(langsmith, "Client", FakeClient)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        rc = ahr.main(
            [
                "--source",
                "langsmith",
                "--days",
                "1",
                "--agent-mode",
                "on",
                "--limit",
                "50",
                "--format",
                "json",
            ]
        )

    assert rc == 0
    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == []

    summary = json.loads(capsys.readouterr().out)
    assert summary["source"] == "langsmith"
    assert summary["total_turns"] == 2
    assert summary["fallback_legacy_from_agent_count"] == 1
    assert summary["fallback_legacy_from_agent_rate"] == 0.5
    assert summary["progress_none_count"] == 1
    assert summary["by_provider"] == {"google": 1, "openai": 1}
    assert summary["by_turn_type"] == {"llm": 2}
    assert summary["latency_ms"] == {"sample_count": 2, "p50": 3000.0, "p95": 4800.0}
    assert summary["tokens"] == {
        "input_tokens": 5000,
        "output_tokens": 300,
        "total_tokens": 5300,
    }
    assert summary["estimated_cost_usd"] == 0.00093

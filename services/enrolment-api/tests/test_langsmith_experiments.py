"""Offline unit tests for Phase E LangSmith dataset sync, safety guard, and experiments."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langsmith import schemas

from evals import agent_eval as ae
from evals import baseline_run
from evals import langsmith_experiments as lse
from evals import multiturn_eval as me
from evals.dataset_loader import DEFAULT_DATASET_PATH, EVALUATOR_VERSION, get_source_revision
from evals.evaluators import HARD_GATE_KEYS, INFORMATIONAL_METRIC_KEYS, METRIC_KEYS
from evals.judge import LLMResponseJudge, NaturalConvJudge, NATURAL_JUDGE_DIMENSIONS


class FakeLangSmithClient:
    """In-memory LangSmith Client supporting evaluate(..., upload_runs=True) offline."""

    def __init__(self) -> None:
        self.api_url = "https://fake-langsmith.local"
        self._host_url = "https://fake-langsmith.local"
        self.otel_exporter = None
        self.info = {"version": "test"}
        self.datasets_by_name: dict[str, schemas.Dataset] = {}
        self.datasets_by_id: dict[uuid.UUID, schemas.Dataset] = {}
        self.examples_by_dataset: dict[uuid.UUID, list[schemas.Example]] = {}
        self.projects: dict[uuid.UUID, dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.feedback: list[dict[str, Any]] = []
        self.create_dataset_calls = 0
        self.create_examples_calls = 0
        self.create_project_calls = 0
        self.update_project_calls = 0
        self.destructive_calls: list[str] = []

    def _forbid(self, name: str, *_a: Any, **_kw: Any) -> None:
        self.destructive_calls.append(name)
        raise AssertionError(f"Destructive LangSmith method '{name}' must never be called")

    def delete_dataset(self, *a: Any, **kw: Any) -> None:
        self._forbid("delete_dataset", *a, **kw)

    def delete_example(self, *a: Any, **kw: Any) -> None:
        self._forbid("delete_example", *a, **kw)

    def delete_examples(self, *a: Any, **kw: Any) -> None:
        self._forbid("delete_examples", *a, **kw)

    def update_example(self, *a: Any, **kw: Any) -> None:
        self._forbid("update_example", *a, **kw)

    def update_examples(self, *a: Any, **kw: Any) -> None:
        self._forbid("update_examples", *a, **kw)

    def delete_project(self, *a: Any, **kw: Any) -> None:
        self._forbid("delete_project", *a, **kw)

    def has_dataset(self, dataset_name: str | None = None, **_kw: Any) -> bool:
        return bool(dataset_name and dataset_name in self.datasets_by_name)

    def read_dataset(
        self,
        dataset_name: str | None = None,
        dataset_id: uuid.UUID | str | None = None,
        **_kw: Any,
    ) -> schemas.Dataset:
        if dataset_name and dataset_name in self.datasets_by_name:
            return self.datasets_by_name[dataset_name]
        if dataset_id is not None:
            uid = uuid.UUID(str(dataset_id))
            if uid in self.datasets_by_id:
                return self.datasets_by_id[uid]
        raise KeyError(f"Dataset not found: name={dataset_name} id={dataset_id}")

    def create_dataset(
        self,
        dataset_name: str,
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> schemas.Dataset:
        self.create_dataset_calls += 1
        ds_id = uuid.uuid4()
        ds = schemas.Dataset(
            id=ds_id,
            name=dataset_name,
            description=description,
            tenant_id=uuid.uuid4(),
            created_at=datetime.now(timezone.utc),
            modified_at=datetime.now(timezone.utc),
            example_count=0,
            metadata=dict(metadata or {}),
        )
        self.datasets_by_name[dataset_name] = ds
        self.datasets_by_id[ds_id] = ds
        self.examples_by_dataset[ds_id] = []
        return ds

    def list_examples(
        self,
        dataset_id: uuid.UUID | str | None = None,
        dataset_name: str | None = None,
        **_kw: Any,
    ) -> list[schemas.Example]:
        if dataset_id is None and dataset_name is not None:
            dataset_id = self.datasets_by_name[dataset_name].id
        uid = uuid.UUID(str(dataset_id))
        return list(self.examples_by_dataset.get(uid, []))

    def create_examples(
        self,
        *,
        dataset_id: uuid.UUID | str | None = None,
        dataset_name: str | None = None,
        examples: list[dict[str, Any]] | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        self.create_examples_calls += 1
        if dataset_id is None and dataset_name is not None:
            dataset_id = self.datasets_by_name[dataset_name].id
        uid = uuid.UUID(str(dataset_id))
        bucket = self.examples_by_dataset.setdefault(uid, [])
        created_ids: list[str] = []
        for item in examples or []:
            ex_id = uuid.uuid4()
            ex = schemas.Example(
                id=ex_id,
                dataset_id=uid,
                created_at=datetime.now(timezone.utc),
                inputs=dict(item.get("inputs") or {}),
                outputs=dict(item.get("outputs") or {}),
                metadata=dict(item.get("metadata") or {}),
            )
            bucket.append(ex)
            created_ids.append(str(ex_id))
        updated_ds = self.datasets_by_id[uid].model_copy(update={"example_count": len(bucket)})
        self.datasets_by_id[uid] = updated_ds
        self.datasets_by_name[updated_ds.name] = updated_ds
        return {"count": len(created_ids), "example_ids": created_ids}

    def create_project(
        self,
        project_name: str,
        *,
        description: str | None = None,
        reference_dataset_id: uuid.UUID | None = None,
        metadata: dict[str, Any] | None = None,
        num_examples: int | None = None,
        num_repetitions: int | None = None,
        evaluator_keys: list[str] | None = None,
        **_kw: Any,
    ) -> schemas.TracerSession:
        self.create_project_calls += 1
        pid = uuid.uuid4()
        rec = {
            "id": pid,
            "name": project_name,
            "description": description,
            "reference_dataset_id": reference_dataset_id,
            "metadata": dict(metadata or {}),
            "num_examples": num_examples,
            "num_repetitions": num_repetitions,
            "evaluator_keys": list(evaluator_keys or []),
        }
        self.projects[pid] = rec
        return schemas.TracerSession(
            id=pid,
            name=project_name,
            tenant_id=uuid.uuid4(),
            start_time=datetime.now(timezone.utc),
            reference_dataset_id=reference_dataset_id,
            metadata=dict(metadata or {}),
        )

    def update_project(
        self,
        project_id: uuid.UUID | str,
        *,
        metadata: dict[str, Any] | None = None,
        description: str | None = None,
        **_kw: Any,
    ) -> schemas.TracerSession:
        self.update_project_calls += 1
        uid = uuid.UUID(str(project_id))
        rec = self.projects[uid]
        if metadata is not None:
            rec["metadata"] = dict(metadata)
        if description is not None:
            rec["description"] = description
        return schemas.TracerSession(
            id=uid,
            name=rec["name"],
            tenant_id=uuid.uuid4(),
            start_time=datetime.now(timezone.utc),
            reference_dataset_id=rec["reference_dataset_id"],
            metadata=dict(rec["metadata"]),
        )

    def create_run(self, *args: Any, **kwargs: Any) -> None:
        self.runs.append({"args": args, "kwargs": dict(kwargs)})

    def update_run(self, *args: Any, **kwargs: Any) -> None:
        self.runs.append({"update": True, "args": args, "kwargs": dict(kwargs)})

    def _log_evaluation_feedback(
        self,
        evaluator_response: Any,
        run: Any,
        **_kw: Any,
    ) -> None:
        def _append_item(item: Any) -> None:
            if isinstance(item, dict):
                self.feedback.append({
                    "run_id": getattr(run, "id", None),
                    "key": item.get("key"),
                    "score": item.get("score"),
                    "comment": item.get("comment"),
                })
            elif hasattr(item, "key"):
                self.feedback.append({
                    "run_id": getattr(run, "id", None),
                    "key": item.key,
                    "score": item.score,
                    "comment": getattr(item, "comment", None),
                })

        if isinstance(evaluator_response, dict) and isinstance(evaluator_response.get("results"), list):
            for item in evaluator_response["results"]:
                _append_item(item)
        else:
            _append_item(evaluator_response)

    def _select_eval_results(self, results: Any, **_kw: Any) -> Any:
        if isinstance(results, dict) and "results" in results:
            return results["results"]
        return [results] if not isinstance(results, list) else results

    def flush(self) -> None:
        return None


class _SimpleFakeModel(BaseChatModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last_human = next((str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
        last_tool = getattr(messages[-1], "type", "") == "tool"
        meta = {"model_name": "gpt-4o-mini"}
        usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
        if last_tool:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="Thanks! What is your child's date of birth?",
                response_metadata=meta,
                usage_metadata=usage,
            ))])
        if "Arjun Kumar" in last_human:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="",
                tool_calls=[{
                    "name": "propose_fields",
                    "args": {"fields": {"student_full_name": "Arjun Kumar"}, "evidence": "Arjun Kumar"},
                    "id": uuid.uuid4().hex[:12],
                }],
                response_metadata=meta,
                usage_metadata=usage,
            ))])
        if "Meera" in last_human or "hi" in last_human.lower():
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="Hello! What is your child's full name?",
                response_metadata=meta,
                usage_metadata=usage,
            ))])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content="Could you clarify?",
            response_metadata=meta,
            usage_metadata=usage,
        ))])

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "phase-e-fake-model"


# --------------------------------------------------------------------------- 1) dataset registry
def test_dataset_registry_covers_all_12_files_and_composite_46():
    evals_dir = Path(__file__).resolve().parents[1] / "evals"
    all_files = [DEFAULT_DATASET_PATH] + sorted(evals_dir.glob("*.jsonl"))
    assert len(all_files) == 12
    names = set()
    for f in all_files:
        assert f.name in lse.DATASET_REGISTRY, f"Missing registry entry for {f.name}"
        spec = lse.resolve_dataset_spec(f)
        assert spec.dataset_name == lse.DATASET_REGISTRY[f.name]
        assert spec.dataset_name != "veda-parent-chatbot-eval-v1"
        assert not spec.is_composite
        names.add(spec.dataset_name)
    assert len(names) == 12
    assert lse.resolve_dataset_spec(DEFAULT_DATASET_PATH).dataset_name == "veda-parent-chatbot-confirmed-v1"

    comp = lse.resolve_dataset_spec(DEFAULT_DATASET_PATH, evals_dir / "agent_tuning_dataset.jsonl")
    assert comp.dataset_name == "veda-parent-chatbot-46-v1"
    assert comp.is_composite is True
    assert len(comp.source_files) == 2
    assert comp.dataset_name != "veda-parent-chatbot-eval-v1"


# --------------------------------------------------------------------------- 2) idempotent additive sync
def test_dataset_sync_is_additive_and_idempotent_keyed_by_case_id_and_sha():
    client = FakeLangSmithClient()
    spec = lse.DatasetSpec(
        dataset_name="veda-sync-test-v1",
        dataset_sha256="a" * 64,
        source_files=["synthetic.jsonl"],
        file_shas={"synthetic.jsonl": "a" * 64},
        is_composite=False,
    )
    tagged_v1 = [({"id": "T1", "input": {"user_message": "hi"}, "expected": {}}, "synthetic.jsonl", "a" * 64)]
    payload_v1 = lse.build_dataset_example_payloads(tagged_v1)

    _ds1, ex1, s1 = lse.sync_dataset_examples(client=client, dataset_spec=spec, examples_payload=payload_v1)
    assert s1["dataset_created"] is True
    assert s1["uploaded_count"] == 1
    assert s1["skipped_existing_count"] == 0
    assert len(ex1) == 1
    assert client.create_dataset_calls == 1
    assert client.create_examples_calls == 1

    # Second run creates nothing new.
    _ds2, ex2, s2 = lse.sync_dataset_examples(client=client, dataset_spec=spec, examples_payload=payload_v1)
    assert s2["dataset_created"] is False
    assert s2["uploaded_count"] == 0
    assert s2["skipped_existing_count"] == 1
    assert len(ex2) == 1
    assert client.create_dataset_calls == 1
    assert client.create_examples_calls == 1

    # New SHA adds alongside existing example without deleting/overwriting.
    tagged_v2 = [({"id": "T1", "input": {"user_message": "hello"}, "expected": {}}, "synthetic.jsonl", "b" * 64)]
    payload_v2 = lse.build_dataset_example_payloads(tagged_v2)
    ds3, ex3, s3 = lse.sync_dataset_examples(client=client, dataset_spec=spec, examples_payload=payload_v2)
    assert s3["uploaded_count"] == 1
    assert s3["skipped_existing_count"] == 0
    assert len(ex3) == 1
    assert len(client.list_examples(dataset_id=ds3.id)) == 2
    assert client.destructive_calls == []


# --------------------------------------------------------------------------- 3) pre-upload safety guard
@pytest.mark.parametrize("bad_value,expected_rule", [
    ("sk-proj-syntheticTESTKEY1234567890", "openai_api_key_shape"),
    ("AIzaSyFakeSyntheticKeyValue1234567890", "google_api_key_shape"),
    ("lsv2_pt_synthetic_fake_token_123456", "langsmith_api_key_shape"),
    ("OPENAI_API_KEY", "secret_env_var_name"),
    ("postgresql+asyncpg://user:pass@localhost:5432/db", "connection_string"),
    ("services/enrolment-api/uploads/student_doc.pdf", "uploads_path_reference"),
    ("uploads/id_proof.png", "uploads_path_reference"),
])
def test_pre_upload_guard_blocks_secrets_and_uploads_without_echoing_value(bad_value, expected_rule):
    client = FakeLangSmithClient()
    spec = lse.DatasetSpec(
        dataset_name="veda-guard-test-v1",
        dataset_sha256="c" * 64,
        source_files=["synthetic.jsonl"],
        file_shas={"synthetic.jsonl": "c" * 64},
        is_composite=False,
    )
    poisoned_examples = [{"inputs": {"case_id": "X1", "user_message": bad_value}, "outputs": {}, "metadata": {"case_id": "X1", "dataset_sha256": "c" * 12}}]
    with pytest.raises(lse.PreUploadSafetyError) as exc_info:
        lse.sync_dataset_examples(client=client, dataset_spec=spec, examples_payload=poisoned_examples)
    msg = str(exc_info.value)
    assert expected_rule in msg
    assert bad_value not in msg
    assert client.create_dataset_calls == 0
    assert client.create_examples_calls == 0


def test_pre_upload_guard_blocks_target_output_and_metadata_and_is_load_bearing(monkeypatch):
    secret_val = "sk-proj-SHOULDNEVERUPLOAD999999"
    client = FakeLangSmithClient()
    spec = lse.DatasetSpec(
        dataset_name="veda-guard-loadbearing-v1",
        dataset_sha256="d" * 64,
        source_files=["synthetic.jsonl"],
        file_shas={"synthetic.jsonl": "d" * 64},
        is_composite=False,
    )
    clean_examples = [{"inputs": {"case_id": "X1", "user_message": "hi"}, "outputs": {}, "metadata": {"case_id": "X1", "dataset_sha256": "d" * 12}}]

    with pytest.raises(lse.PreUploadSafetyError):
        lse.run_langsmith_experiment(
            target=lambda _inp: {"reply": secret_val},
            client=client,
            dataset_spec=spec,
            examples_payload=clean_examples,
            evaluators=[],
            experiment_name="agent-real-abc-12345678",
            metadata={"git_commit": "abc", "prompt_hash": "12345678"},
        )

    with pytest.raises(lse.PreUploadSafetyError):
        lse.run_langsmith_experiment(
            target=lambda _inp: {"reply": "ok"},
            client=client,
            dataset_spec=spec,
            examples_payload=clean_examples,
            evaluators=[],
            experiment_name="agent-real-abc-12345678",
            metadata={"leaked": "uploads/secret.pdf"},
        )

    # Removing the guard lets the poisoned payload reach the client (proves the guard is load-bearing).
    calls_before = client.create_examples_calls
    poisoned_examples = [{"inputs": {"case_id": "X2", "user_message": secret_val}, "outputs": {}, "metadata": {"case_id": "X2", "dataset_sha256": "d" * 12}}]
    monkeypatch.setattr(lse, "assert_safe_for_upload", lambda *_a, **_kw: None)
    _ds, _ex, summary = lse.sync_dataset_examples(client=client, dataset_spec=spec, examples_payload=poisoned_examples)
    assert summary["uploaded_count"] == 1
    assert client.create_examples_calls == calls_before + 1


# --------------------------------------------------------------------------- 4) dry-run upload (zero network)
def test_dry_run_upload_zero_network_across_all_three_clis(monkeypatch, capsys, tmp_path):
    import langsmith

    def _no_client(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("Dry-run upload must never initialize langsmith.Client")

    monkeypatch.setattr(langsmith, "Client", _no_client)
    short_commit = get_source_revision()

    # agent_eval real 46-case dry-run
    rc_ae = ae.main([
        "--agent-model", "real",
        "--repeats", "5",
        "--confirm-strict-validation",
        "--dry-run-upload",
    ])
    assert rc_ae == 0
    out_ae = capsys.readouterr().out
    assert "veda-parent-chatbot-46-v1" in out_ae
    assert "examples=46" in out_ae
    assert f"agent-real-{short_commit}-" in out_ae
    assert "num_repetitions=5" in out_ae
    assert "'AGENT_STRICT_FIELD_VALIDATION': True" in out_ae
    assert "info_reply_wording_expected" in out_ae

    # multiturn_eval real dry-run
    mt_json = tmp_path / "mt_dry.json"
    rc_mt = me.main([
        "--agent-model", "real",
        "--dataset", "evals/agent_intl_phone_multiturn_dataset.jsonl",
        "--intl-phone-validation",
        "--repeats", "3",
        "--natural-judge",
        "--dry-run-upload",
        "--report", str(mt_json),
    ])
    assert rc_mt == 0
    mt_plan = json.loads(mt_json.read_text(encoding="utf-8"))
    assert mt_plan["datasets"][0]["dataset_name"] == "veda-agent-intl-phone-multiturn-v1"
    assert mt_plan["datasets"][0]["example_count"] == 3
    mt_exp = mt_plan["experiments"][0]
    assert mt_exp["experiment_name"].startswith(f"agent-multiturn-real-{short_commit}-")
    assert mt_exp["num_repetitions"] == 3
    assert mt_exp["metadata"]["flags"]["AGENT_INTL_PHONE_VALIDATION"] is True
    assert "final_state_match" in mt_exp["pass_fail_feedback_keys"]
    assert "info_natural_judge_overall" in mt_exp["informational_feedback_keys"]
    capsys.readouterr()

    # baseline_run 39-case and 46-case dry-run
    rc_b39 = baseline_run.main(["--mode", "real_provider", "--dry-run-upload", "--json"])
    assert rc_b39 == 0
    b39 = json.loads(capsys.readouterr().out)
    assert b39["datasets"][0]["dataset_name"] == "veda-parent-chatbot-confirmed-v1"
    assert b39["datasets"][0]["example_count"] == 39
    assert b39["experiments"][0]["experiment_name"].startswith(f"legacy-real-{short_commit}-")

    rc_b46 = baseline_run.main([
        "--mode", "real_provider",
        "--tuning-dataset", "evals/agent_tuning_dataset.jsonl",
        "--repeats", "2",
        "--dry-run-upload",
        "--json",
    ])
    assert rc_b46 == 0
    b46 = json.loads(capsys.readouterr().out)
    assert b46["datasets"][0]["dataset_name"] == "veda-parent-chatbot-46-v1"
    assert b46["datasets"][0]["example_count"] == 46
    assert b46["experiments"][0]["num_repetitions"] == 2
    assert b46["experiments"][0]["metadata"]["evaluator_version"] == EVALUATOR_VERSION
    assert set(b46["experiments"][0]["metadata"]["flags"].keys()) == {
        "AGENT_STRICT_FIELD_VALIDATION",
        "AGENT_CONFIRM_SINGLE_WORD_NAME",
        "AGENT_INTL_PHONE_VALIDATION",
        "AGENT_PERSISTENT_CHECKPOINTER",
        "AGENT_MODE",
    }


# --------------------------------------------------------------------------- 5) upload refuses real model without --confirm-live
def test_upload_refuses_real_model_without_confirm_live(monkeypatch, capsys):
    import langsmith

    monkeypatch.setattr(
        langsmith,
        "Client",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Must not call LangSmith without --confirm-live")),
    )

    assert ae.main(["--agent-model", "real", "--upload", "--limit", "1"]) == 2
    assert "--confirm-live" in capsys.readouterr().err

    assert me.main(["--agent-model", "real", "--upload", "--limit", "1"]) == 2
    assert "--confirm-live" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_info:
        baseline_run.main(["--mode", "real_provider", "--upload", "--limit", "1"])
    assert exc_info.value.code == 2
    assert "--confirm-live" in capsys.readouterr().err


# --------------------------------------------------------------------------- 6) full offline upload e2e
def test_offline_upload_agent_real_multiturn_and_baseline(monkeypatch):
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod
    from app.config import get_settings
    from app.services import chatbot_observability

    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "synthetic-test-openai-key")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setattr(
        chatbot_observability,
        "_langsmith_client",
        lambda: (_ for _ in ()).throw(AssertionError("Runtime tracing must stay OFF during upload evals")),
    )

    fake_model = _SimpleFakeModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake_model)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    short_commit = get_source_revision()
    nat_judge = NaturalConvJudge(
        judge_callable=lambda _p: {d: 1 for d in NATURAL_JUDGE_DIMENSIONS},
        model="mocked-nat-judge",
    )

    # 6a) Agent real upload with num_repetitions=2
    client_agent = FakeLangSmithClient()
    agent_rep = ae.run_real_agent_eval(
        confirm_live=True,
        upload=True,
        repeats=2,
        case_ids=["PC001"],
        langsmith_client=client_agent,
        natural_judge=True,
        natural_judge_instance=nat_judge,
        confirm_strict_validation=True,
    )
    assert agent_rep["uploaded_to_langsmith"] is True
    exp = agent_rep["langsmith_experiment"]
    assert exp["dataset_name"] == "veda-parent-chatbot-46-v1"
    assert exp["num_repetitions"] == 2
    assert exp["experiment_prefix"].startswith(f"agent-real-{short_commit}-")
    assert client_agent.create_project_calls == 1
    assert client_agent.update_project_calls >= 1
    assert client_agent.destructive_calls == []
    proj_meta = next(iter(client_agent.projects.values()))["metadata"]
    assert proj_meta["repeats"] == 2
    assert proj_meta["flags"]["AGENT_STRICT_FIELD_VALIDATION"] is True
    assert proj_meta["flags"]["AGENT_CONFIRM_SINGLE_WORD_NAME"] is False
    assert proj_meta["flags"]["AGENT_INTL_PHONE_VALIDATION"] is False
    assert proj_meta["flags"]["AGENT_PERSISTENT_CHECKPOINTER"] is False
    assert "AGENT_MODE" in proj_meta["flags"]
    assert proj_meta["evaluator_version"] == EVALUATOR_VERSION
    assert proj_meta["dataset_name"] == "veda-parent-chatbot-46-v1"
    assert proj_meta["dataset_sha256"]
    assert proj_meta["estimated_cost_usd"] > 0
    assert proj_meta["agent_fallbacks_to_legacy"] == 0
    assert proj_meta["Agent fallbacks to legacy"] == 0

    fb_keys = {f["key"] for f in client_agent.feedback}
    for k in METRIC_KEYS:
        assert k in fb_keys
        assert f"info_{k}" not in fb_keys
    for g in HARD_GATE_KEYS:
        assert f"hard_gate_{g}" in fb_keys
        assert f"info_hard_gate_{g}" not in fb_keys
    for t in ae.TRAJECTORY_METRICS:
        assert t in fb_keys
    for info_k in INFORMATIONAL_METRIC_KEYS:
        assert f"info_{info_k}" in fb_keys
        assert info_k not in fb_keys
    assert "info_natural_judge_overall" in fb_keys
    for d in NATURAL_JUDGE_DIMENSIONS:
        assert f"info_natural_judge_{d}" in fb_keys

    # 6b) Multi-turn real upload with num_repetitions=2
    client_mt = FakeLangSmithClient()
    mt_rep = me.run_multiturn_eval(
        agent_model="real",
        confirm_live=True,
        upload=True,
        repeats=2,
        case_ids=["MT003"],
        langsmith_client=client_mt,
        natural_judge=True,
        natural_judge_instance=nat_judge,
    )
    assert mt_rep["uploaded_to_langsmith"] is True
    mt_exp = mt_rep["langsmith_experiment"]
    assert mt_exp["dataset_name"] == "veda-agent-multiturn-v1"
    assert mt_exp["num_repetitions"] == 2
    assert mt_exp["experiment_prefix"].startswith(f"agent-multiturn-real-{short_commit}-")
    assert client_mt.create_project_calls == 1
    assert client_mt.update_project_calls >= 1
    mt_fb_keys = {f["key"] for f in client_mt.feedback}
    assert "final_state_match" in mt_fb_keys
    assert "info_final_state_match" not in mt_fb_keys
    assert "info_reply_wording_expected" in mt_fb_keys
    assert "info_natural_judge_overall" in mt_fb_keys

    # 6c) Baseline real_provider upload on composite 46 dataset
    async def _fake_legacy_llm(_messages, provider=None):
        return {
            "message": "Thanks! What is your child's date of birth?",
            "extracted_fields": {"student_full_name": "Arjun Kumar"},
            "topic_complete": False,
        }

    client_base = FakeLangSmithClient()
    base_judge = LLMResponseJudge(
        judge_callable=lambda _p: {
            "relevance": 1, "clarity": 1, "respectful_tone": 1,
            "correct_recovery_prompt": 1, "no_unsupported_claims": 1,
        },
        model="mocked-base-judge",
    )
    base_rep = baseline_run.run_baseline(
        mode="real_provider",
        tuning_dataset_path=Path(__file__).resolve().parents[1] / "evals" / "agent_tuning_dataset.jsonl",
        confirm_live=True,
        enable_judge=True,
        judge=base_judge,
        upload=True,
        repeats=2,
        case_ids=["PC001"],
        call_langchain_override=_fake_legacy_llm,
        langsmith_client=client_base,
    )
    assert base_rep["upload_status"] == "uploaded"
    assert base_rep["upload_receipt"]["dataset_name"] == "veda-parent-chatbot-46-v1"
    assert base_rep["upload_receipt"]["num_repetitions"] == 2
    assert base_rep["upload_receipt"]["experiment_prefix"].startswith(f"legacy-real-{short_commit}-")
    base_fb_keys = {f["key"] for f in client_base.feedback}
    assert "field_match" in base_fb_keys
    assert "hard_gate_no_invalid_persistence" in base_fb_keys
    assert "info_llm_response_quality" in base_fb_keys
    assert "llm_response_quality" not in base_fb_keys
    assert "info_reply_wording_expected" in base_fb_keys
    assert "reply_wording_expected" not in base_fb_keys


# --------------------------------------------------------------------------- 7) safety guard stays active when redaction=OFF
@pytest.mark.parametrize("bad_value,expected_rule", [
    ("sk-proj-syntheticTESTKEY1234567890", "openai_api_key_shape"),
    ("AIzaSyFakeSyntheticKeyValue1234567890", "google_api_key_shape"),
    ("lsv2_pt_synthetic_fake_token_123456", "langsmith_api_key_shape"),
    ("OPENAI_API_KEY", "secret_env_var_name"),
    ("postgresql+asyncpg://user:pass@localhost:5432/db", "connection_string"),
    ("services/enrolment-api/uploads/student_doc.pdf", "uploads_path_reference"),
    ("uploads/id_proof.png", "uploads_path_reference"),
])
def test_pre_upload_guard_still_blocks_leaks_when_redaction_disabled(
    monkeypatch, bad_value, expected_rule
):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setenv("LANGSMITH_REDACT_TRACES", "false")
    monkeypatch.setattr(settings, "LANGSMITH_REDACT_TRACES", False)

    client = FakeLangSmithClient()
    spec = lse.DatasetSpec(
        dataset_name="veda-guard-unredacted-v1",
        dataset_sha256="e" * 64,
        source_files=["synthetic.jsonl"],
        file_shas={"synthetic.jsonl": "e" * 64},
        is_composite=False,
    )
    poisoned_examples = [{
        "inputs": {"case_id": "X1", "user_message": bad_value},
        "outputs": {},
        "metadata": {"case_id": "X1", "dataset_sha256": "e" * 12},
    }]
    with pytest.raises(lse.PreUploadSafetyError) as exc_info:
        lse.sync_dataset_examples(client=client, dataset_spec=spec, examples_payload=poisoned_examples)
    assert expected_rule in str(exc_info.value)
    assert bad_value not in str(exc_info.value)

    clean_examples = [{
        "inputs": {"case_id": "X1", "user_message": "hi"},
        "outputs": {},
        "metadata": {"case_id": "X1", "dataset_sha256": "e" * 12},
    }]
    with pytest.raises(lse.PreUploadSafetyError):
        lse.run_langsmith_experiment(
            target=lambda _inp: {"reply": bad_value},
            client=client,
            dataset_spec=spec,
            examples_payload=clean_examples,
            evaluators=[],
            experiment_name="agent-real-abc-12345678",
            metadata={"git_commit": "abc", "prompt_hash": "12345678"},
            enable_eval_tracing=True,
        )
    with pytest.raises(lse.PreUploadSafetyError):
        lse.run_langsmith_experiment(
            target=lambda _inp: {"reply": "ok"},
            client=client,
            dataset_spec=spec,
            examples_payload=clean_examples,
            evaluators=[],
            experiment_name="agent-real-abc-12345678",
            metadata={"leaked": bad_value},
            enable_eval_tracing=True,
        )


# --------------------------------------------------------------------------- 8) --enable-eval-tracing wiring
def _extract_llm_usage_from_run(run_kwargs: dict[str, Any]) -> dict[str, Any] | None:
    outputs = run_kwargs.get("outputs")
    if not isinstance(outputs, dict):
        return None
    gens = outputs.get("generations") or []
    for group in gens:
        for item in (group if isinstance(group, list) else [group]):
            if not isinstance(item, dict):
                continue
            msg = item.get("message")
            if isinstance(msg, dict):
                usage = msg.get("usage_metadata")
                if not usage and isinstance(msg.get("kwargs"), dict):
                    usage = msg["kwargs"].get("usage_metadata")
                if isinstance(usage, dict):
                    return usage
    return None


def test_enable_eval_tracing_flag_defaults_false_and_captures_llm_spans(monkeypatch):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    from app.agent import agent as agent_mod
    from app.agent import model as model_mod
    from app.config import get_settings
    from app.services import chatbot_service

    # CLI flag defaults to False and flips to True when passed.
    assert ae._parser().parse_args([]).enable_eval_tracing is False
    assert ae._parser().parse_args(["--enable-eval-tracing"]).enable_eval_tracing is True
    assert baseline_run._build_arg_parser().parse_args([]).enable_eval_tracing is False
    assert baseline_run._build_arg_parser().parse_args(["--enable-eval-tracing"]).enable_eval_tracing is True

    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "synthetic-test-openai-key")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")

    fake_model = _SimpleFakeModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake_model)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    # 8a) Default enable_eval_tracing=False emits no LLM spans to experiment client.
    client_off = FakeLangSmithClient()
    rep_off = ae.run_real_agent_eval(
        confirm_live=True,
        upload=True,
        enable_eval_tracing=False,
        case_ids=["PC001"],
        langsmith_client=client_off,
    )
    assert rep_off["langsmith_experiment"]["eval_tracing_enabled"] is False
    llm_runs_off = [r for r in client_off.runs if r["kwargs"].get("run_type") == "llm"]
    assert llm_runs_off == []

    # 8b) agent_eval with enable_eval_tracing=True records child LLM spans + usage_metadata.
    client_on = FakeLangSmithClient()
    rep_on = ae.run_real_agent_eval(
        confirm_live=True,
        upload=True,
        enable_eval_tracing=True,
        case_ids=["PC001"],
        langsmith_client=client_on,
    )
    exp_name = rep_on["langsmith_experiment"]["experiment_name"]
    assert rep_on["langsmith_experiment"]["eval_tracing_enabled"] is True
    llm_runs_on = [r["kwargs"] for r in client_on.runs if r["kwargs"].get("run_type") == "llm"]
    assert llm_runs_on, "Expected child LLM span(s) attached to experiment run"
    assert all(r.get("parent_run_id") for r in llm_runs_on)
    assert all(r.get("session_name") == exp_name for r in llm_runs_on)
    usages = [u for u in (_extract_llm_usage_from_run(r) for r in llm_runs_on) if u]
    assert usages
    assert any(
        u.get("input_tokens") == 100 and u.get("output_tokens") == 20 and u.get("total_tokens") == 120
        for u in usages
    )

    # 8c) baseline_run with enable_eval_tracing=True records child LLM span + usage_metadata.
    fake_baseline_llm = GenericFakeChatModel(
        messages=iter([
            AIMessage(
                content="Thanks! What is your child's date of birth?",
                response_metadata={"model_name": "gpt-4o-mini"},
                usage_metadata={"input_tokens": 80, "output_tokens": 25, "total_tokens": 105},
            )
        ])
    )

    async def _baseline_llm_override(messages, provider=None):
        await fake_baseline_llm.ainvoke([HumanMessage(content=messages[-1]["content"])])
        return {
            "message": "Thanks! What is your child's date of birth?",
            "extracted_fields": {"student_full_name": "Arjun Kumar"},
            "topic_complete": False,
        }

    client_base = FakeLangSmithClient()
    base_rep = baseline_run.run_baseline(
        mode="real_provider",
        confirm_live=True,
        upload=True,
        enable_eval_tracing=True,
        case_ids=["PC001"],
        call_langchain_override=_baseline_llm_override,
        langsmith_client=client_base,
    )
    base_exp_name = base_rep["upload_receipt"]["experiment_name"]
    assert base_rep["upload_receipt"]["eval_tracing_enabled"] is True
    base_llm_runs = [r["kwargs"] for r in client_base.runs if r["kwargs"].get("run_type") == "llm"]
    assert base_llm_runs, "Expected child LLM span attached to baseline experiment run"
    assert all(r.get("parent_run_id") for r in base_llm_runs)
    assert all(r.get("session_name") == base_exp_name for r in base_llm_runs)
    base_usages = [u for u in (_extract_llm_usage_from_run(r) for r in base_llm_runs) if u]
    assert any(
        u.get("input_tokens") == 80 and u.get("output_tokens") == 25 and u.get("total_tokens") == 105
        for u in base_usages
    )


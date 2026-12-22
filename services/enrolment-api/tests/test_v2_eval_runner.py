"""Offline unit tests for veda_parent_chatbot_v2 LangSmith eval runner."""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.config import get_settings
from evals import agent_eval as ae
from evals import evaluators as ev
from evals import langsmith_experiments as lse
from evals.dataset_loader import is_v2_record, partition_dataset
from evals.runner import CaseRunResult, EvalMode, normalize_record_input
from tests.test_langsmith_experiments import FakeLangSmithClient


def _make_v2_result(
    *,
    case_id: str,
    state_before: dict[str, Any] | None = None,
    state_after: dict[str, Any] | None = None,
    topic_before: str = "student_details",
    topic_after: str = "student_details",
    response_text: str = "Okay.",
    validation_reasons: dict[str, str] | None = None,
    rejected_fields: dict[str, str] | None = None,
    raw_after: dict[str, Any] | None = None,
) -> CaseRunResult:
    sb = dict(state_before or {})
    sa = dict(state_after if state_after is not None else sb)
    return CaseRunResult(
        case_id=case_id,
        mode=EvalMode.REAL_PROVIDER.value,
        status_code=200,
        response_text=response_text,
        topic_before=topic_before,
        topic_after=topic_after,
        status_before="active",
        status_after="active",
        state_before=sb,
        state_after=sa,
        raw_db_application_data_after=dict(raw_after if raw_after is not None else sa),
        missing_mandatory=[],
        missing_optional=[],
        extracted_candidates={},
        accepted_fields={},
        rejected_fields=dict(rejected_fields or {}),
        validation_reasons=dict(validation_reasons or {}),
        required_checks=[],
        state_transitions=[],
        provider_attempts=[],
        final_provider="openai",
        llm_called=True,
        llm_claimed_topic_complete=None,
    )


class _V2FakeAgentModel(BaseChatModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last_tool = getattr(messages[-1], "type", "") == "tool"
        last_human = next((str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)), "")
        meta = {"model_name": "gpt-4o-mini"}
        usage = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
        if last_tool:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="Got it! What else can I help with?",
                response_metadata=meta,
                usage_metadata=usage,
            ))])
        if "Diya Ramesh" in last_human:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content="",
                tool_calls=[{
                    "name": "propose_fields",
                    "args": {"fields": {"student_full_name": "Diya Ramesh"}, "evidence": "Diya Ramesh"},
                    "id": uuid.uuid4().hex[:12],
                }],
                response_metadata=meta,
                usage_metadata=usage,
            ))])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content="Thanks, noted.",
            response_metadata=meta,
            usage_metadata=usage,
        ))])

    def bind_tools(self, tools, **kwargs):
        return self

    @property
    def _llm_type(self) -> str:
        return "v2-fake-agent-model"


def test_v2_dataset_partitions_and_registers_cleanly():
    assert lse.V2_DATASET_PATH.exists()
    part = partition_dataset(lse.V2_DATASET_PATH)
    assert part.total == 100
    assert len(part.confirmed_safe) == 100
    assert len(part.policy_pending) == 0
    assert len(part.infra_fixtures) == 0
    assert all(is_v2_record(r) for r in part.confirmed_safe)

    spec = lse.resolve_dataset_spec(lse.V2_DATASET_PATH)
    assert spec.dataset_name == "veda_parent_chatbot_v2"
    assert not spec.is_composite

    tagged = [(r, lse.V2_DATASET_PATH.name, part.dataset_sha256) for r in part.confirmed_safe]
    payloads = lse.build_dataset_example_payloads(tagged)
    assert len(payloads) == 100
    by_id = {p["metadata"]["case_id"]: p for p in payloads}
    assert by_id["V2-028"]["metadata"]["skip_field_scoring"] is True
    assert by_id["V2-036"]["metadata"]["skip_field_scoring"] is True
    assert by_id["V2-052"]["metadata"]["skip_field_scoring"] is True
    assert by_id["V2-001"]["metadata"]["skip_field_scoring"] is False
    assert by_id["V2-046"]["inputs"]["initial_state"]["needs_confirmation"] == ["nationality"]


def test_normalize_eval_inputs_copies_and_converts_needs_confirmation():
    raw_empty = {"case_id": "V2-001", "initial_state": {"needs_confirmation": []}}
    raw_empty_snap = copy.deepcopy(raw_empty)
    norm_empty = lse.normalize_eval_inputs(raw_empty)
    assert norm_empty["initial_state"]["needs_confirmation"] == {}
    assert raw_empty == raw_empty_snap

    pending = {
        "field": "nationality",
        "value": "Indian",
        "raw_value": "Indain",
        "candidates": ["Indian"],
        "reason": "possible_typo",
    }
    raw_pending = {
        "case_id": "V2-046",
        "initial_state": {
            "needs_confirmation": ["nationality"],
            "pending_confirmation": pending,
        },
    }
    raw_pending_snap = copy.deepcopy(raw_pending)
    norm_pending = lse.normalize_eval_inputs(raw_pending)
    assert norm_pending["initial_state"]["needs_confirmation"] == {"nationality": pending}
    assert norm_pending["initial_state"]["needs_confirmation"]["nationality"] is not pending
    assert raw_pending == raw_pending_snap

    raw_unmatched = {"case_id": "X1", "initial_state": {"needs_confirmation": ["foo"]}}
    norm_unmatched = lse.normalize_eval_inputs(raw_unmatched)
    assert norm_unmatched["initial_state"]["needs_confirmation"] == {"foo": {"field": "foo"}}

    raw_none = {"case_id": "X2", "initial_state": {"needs_confirmation": None}}
    assert lse.normalize_eval_inputs(raw_none)["initial_state"]["needs_confirmation"] == {}

    raw_missing = {"case_id": "X3", "initial_state": {}}
    assert lse.normalize_eval_inputs(raw_missing)["initial_state"]["needs_confirmation"] == {}

    raw_dict = {"case_id": "X4", "initial_state": {"needs_confirmation": {"gender": {"field": "gender", "reason": "r"}}}}
    norm_dict = lse.normalize_eval_inputs(raw_dict)
    assert norm_dict["initial_state"]["needs_confirmation"] == {"gender": {"field": "gender", "reason": "r"}}
    assert norm_dict["initial_state"]["needs_confirmation"] is not raw_dict["initial_state"]["needs_confirmation"]


def test_normalize_record_input_maps_v2_initial_state():
    rec = {
        "id": "V2-049",
        "initial_state": {
            "current_topic": "student_details",
            "saved_children": ["Kavya Sharma"],
            "fields": {},
            "pending_confirmation": {
                "field": "student_full_name",
                "value": "Rudra",
                "reason": "single_word_name",
            },
            "needs_confirmation": ["student_full_name"],
        },
        "conversation_history": [{"role": "assistant", "content": "Is Rudra the full name?"}],
        "user_message": "sure",
        "expected": {"expected_fields_delta": {"student_full_name": "Rudra"}},
    }
    snap = copy.deepcopy(rec)
    norm = normalize_record_input(rec)
    assert rec == snap
    assert norm["current_topic"] == "student_details"
    assert norm["application_data"]["_children"] == [{"id": "saved-child-1", "name": "Kavya Sharma"}]
    assert norm["application_data"]["_pending_confirmation"]["field"] == "student_full_name"
    assert isinstance(norm["initial_state"]["needs_confirmation"], dict)
    assert "student_full_name" in norm["initial_state"]["needs_confirmation"]


def test_targets_normalize_needs_confirmation_on_copy():
    # run_langsmith_experiment
    client = FakeLangSmithClient()
    spec = lse.DatasetSpec(
        dataset_name="veda-norm-test-v1",
        dataset_sha256="f" * 64,
        source_files=["v2.jsonl"],
        file_shas={"v2.jsonl": "f" * 64},
        is_composite=False,
    )
    examples_payload = [{
        "inputs": {
            "case_id": "V2-046",
            "initial_state": {
                "needs_confirmation": ["nationality"],
                "pending_confirmation": {"field": "nationality", "value": "Indian", "reason": "possible_typo"},
            },
            "user_message": "yes",
        },
        "outputs": {"expected": {"expected_fields_delta": {"nationality": "Indian"}}},
        "metadata": {"case_id": "V2-046", "dataset_sha256": "f" * 12},
    }]
    seen: list[dict[str, Any]] = []

    def _target(inputs: dict[str, Any]) -> dict[str, Any]:
        seen.append(inputs)
        return {"ok": True}

    lse.run_langsmith_experiment(
        target=_target,
        client=client,
        dataset_spec=spec,
        examples_payload=examples_payload,
        evaluators=[],
        experiment_name="norm-test",
        metadata={"git_commit": "abc", "prompt_hash": "12345678"},
    )
    assert len(seen) == 1
    assert isinstance(seen[0]["initial_state"]["needs_confirmation"], dict)
    assert seen[0]["initial_state"]["needs_confirmation"]["nationality"]["value"] == "Indian"
    # Stored example payload remains unmutated.
    stored = client.list_examples(dataset_name="veda-norm-test-v1")[0]
    assert stored.inputs["initial_state"]["needs_confirmation"] == ["nationality"]

    # agent_eval._record_from_inputs
    raw_inp = {
        "case_id": "V2-046",
        "initial_state": {"needs_confirmation": ["nationality"]},
        "user_message": "yes",
    }
    rec = ae._record_from_inputs(raw_inp)
    assert rec["initial_state"]["needs_confirmation"] == {"nationality": {"field": "nationality"}}
    assert raw_inp["initial_state"]["needs_confirmation"] == ["nationality"]


def test_skip_field_scoring_and_v2_evaluators():
    for cid in ("V2-028", "V2-036", "V2-052"):
        case = {
            "id": cid,
            "expected": {
                "expected_fields_delta": {"phone_number": "9000001202"},
                "must_preserve": ["student_full_name"],
                "expected_next_topic": "review",
            },
        }
        actual = _make_v2_result(
            case_id=cid,
            state_before={"student_full_name": "Zoya Khan"},
            state_after={"student_full_name": "Zoya Khan"},
            topic_after="review",
        )
        assert ev.should_skip_field_scoring(case) is True
        assert ev.eval_field_match(case, actual).score == 1
        assert ev.eval_persistence_delta(case, actual).score == 1

        # LangSmith evaluator wrapper also skips fields_delta
        by_name = {fn.__name__: fn for fn in ev.make_langsmith_evaluators()}
        example = SimpleNamespace(
            inputs={"case_id": cid},
            outputs={"expected": case["expected"]},
            metadata={"case_id": cid},
        )
        run = SimpleNamespace(outputs=actual)
        assert by_name["langsmith_field_match"](run, example)["score"] == 1
        assert by_name["langsmith_persistence_delta"](run, example)["score"] == 1

        # must_preserve is still enforced even when skip_field_scoring is True
        broken = _make_v2_result(
            case_id=cid,
            state_before={"student_full_name": "Zoya Khan"},
            state_after={"student_full_name": "Other Name"},
            topic_after="review",
        )
        assert ev.eval_persistence_delta(case, broken).score == 0

    # Custom metadata skip_field_scoring=True
    custom_case = {
        "id": "CUSTOM-1",
        "metadata": {"skip_field_scoring": True},
        "expected": {"expected_fields_delta": {"student_full_name": "Missing"}},
    }
    custom_actual = _make_v2_result(case_id="CUSTOM-1", state_before={}, state_after={})
    assert ev.eval_field_match(custom_case, custom_actual).score == 1

    # Normal v2 case enforces fields_delta strictly
    normal_case = {
        "id": "V2-001",
        "expected": {"expected_fields_delta": {"student_full_name": "Diya Ramesh"}},
    }
    assert ev.eval_field_match(normal_case, _make_v2_result(case_id="V2-001", state_after={})).score == 0
    assert ev.eval_field_match(
        normal_case,
        _make_v2_result(case_id="V2-001", state_after={"student_full_name": "Diya Ramesh"}),
    ).score == 1

    # Phone E.164 equivalence for Indian 10-digit expected values
    phone_case = {
        "id": "V2-004",
        "expected": {"expected_fields_delta": {"emergency_contact_phone": "9000000101"}},
    }
    assert ev.eval_field_match(
        phone_case,
        _make_v2_result(case_id="V2-004", state_after={"emergency_contact_phone": "+919000000101"}),
    ).score == 1
    assert ev.eval_field_match(
        phone_case,
        _make_v2_result(case_id="V2-004", state_after={"emergency_contact_phone": "+919999999999"}),
    ).score == 0


def test_run_v2_langsmith_eval_offline_and_restores_settings(monkeypatch, tmp_path):
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod

    monkeypatch.setattr(lse, "REPO_ROOT_ENV_PATH", tmp_path / "missing.env")
    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "synthetic-test-openai-key")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(settings, "AGENT_MODE", "off")
    monkeypatch.setattr(settings, "AGENT_STRICT_FIELD_VALIDATION", False)
    monkeypatch.setattr(settings, "AGENT_CONFIRM_SINGLE_WORD_NAME", False)
    monkeypatch.setattr(settings, "AGENT_INTL_PHONE_VALIDATION", False)

    fake_agent_model = _V2FakeAgentModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake_agent_model)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake_agent_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    async def _fake_legacy_llm(_messages, provider=None):
        return {
            "message": "Thanks! What is Diya's date of birth?",
            "extracted_fields": {"student_full_name": "Diya Ramesh"},
            "topic_complete": False,
        }

    legacy_client = FakeLangSmithClient()
    agent_client = FakeLangSmithClient()
    selected = ["V2-001", "V2-028", "V2-036", "V2-046", "V2-052"]

    legacy_out = lse.run_v2_langsmith_eval(
        mode="legacy",
        case_ids=selected,
        confirm_live=True,
        upload=True,
        langsmith_client=legacy_client,
        call_langchain_override=_fake_legacy_llm,
    )
    assert legacy_out["legacy"]["upload_status"] == "uploaded"
    assert legacy_out["legacy"]["upload_receipt"]["dataset_name"] == "veda_parent_chatbot_v2"
    legacy_meta = next(iter(legacy_client.projects.values()))["metadata"]
    assert legacy_meta["flags"]["AGENT_MODE"] == "off"
    assert settings.AGENT_MODE == "off"

    agent_out = lse.run_v2_langsmith_eval(
        mode="agent",
        case_ids=selected,
        confirm_live=True,
        upload=True,
        langsmith_client=agent_client,
    )
    assert agent_out["agent"]["uploaded_to_langsmith"] is True
    assert agent_out["agent"]["langsmith_experiment"]["dataset_name"] == "veda_parent_chatbot_v2"
    agent_meta = next(iter(agent_client.projects.values()))["metadata"]
    assert agent_meta["flags"]["AGENT_MODE"] == "on"
    assert agent_meta["flags"]["AGENT_STRICT_FIELD_VALIDATION"] is True
    assert agent_meta["flags"]["AGENT_CONFIRM_SINGLE_WORD_NAME"] is True
    assert agent_meta["flags"]["AGENT_INTL_PHONE_VALIDATION"] is True

    # Verify settings were restored after run
    assert settings.AGENT_MODE == "off"
    assert settings.AGENT_STRICT_FIELD_VALIDATION is False
    assert settings.AGENT_CONFIRM_SINGLE_WORD_NAME is False
    assert settings.AGENT_INTL_PHONE_VALIDATION is False


def test_v2_dry_run_upload_zero_network(monkeypatch, capsys, tmp_path):
    import langsmith

    monkeypatch.setattr(
        langsmith,
        "Client",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Must not construct LangSmith client in dry-run")),
    )
    out_path = tmp_path / "v2_dry.json"
    rc = lse.main(["--mode", "both", "--dry-run-upload", "--report", str(out_path)])
    assert rc == 0
    plan = json.loads(out_path.read_text(encoding="utf-8"))
    assert plan["datasets"][0]["dataset_name"] == "veda_parent_chatbot_v2"
    assert plan["datasets"][0]["example_count"] == 100
    assert len(plan["experiments"]) == 2
    by_kind = {e["kind"]: e for e in plan["experiments"]}
    assert by_kind["legacy-real"]["metadata"]["flags"]["AGENT_MODE"] == "off"
    assert by_kind["agent-real"]["metadata"]["flags"]["AGENT_MODE"] == "on"
    assert by_kind["agent-real"]["metadata"]["flags"]["AGENT_STRICT_FIELD_VALIDATION"] is True
    assert by_kind["agent-real"]["metadata"]["flags"]["AGENT_CONFIRM_SINGLE_WORD_NAME"] is True
    assert by_kind["agent-real"]["metadata"]["flags"]["AGENT_INTL_PHONE_VALIDATION"] is True
    stdout = capsys.readouterr().out
    assert "veda_parent_chatbot_v2" in stdout


def test_load_repo_dotenv_api_keys_setdefault_and_settings_sync(monkeypatch, tmp_path, capsys):
    import builtins
    import os
    from app.services import chatbot_service

    assert lse.REPO_ROOT_ENV_PATH == Path(lse.__file__).resolve().parents[3] / ".env"

    fake_env = tmp_path / ".env"
    fake_env.write_text(
        "\n".join([
            "# synthetic test env",
            'OPENAI_API_KEY="sk-synthetic-dotenv-openai-1234"',
            "GOOGLE_API_KEY='AIzaSyntheticDotenvGoogle1234'",
            "LANGSMITH_API_KEY=lsv2_pt_synthetic_dotenv_ls_1234 # trailing comment",
            "IGNORED_UNRELATED_VAR=should-not-load",
        ]) + "\n",
        encoding="utf-8",
    )

    settings = get_settings()
    for k in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "LANGSMITH_ENDPOINT", "IGNORED_UNRELATED_VAR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "LANGSMITH_API_KEY", "")

    # Pre-existing env var must win (setdefault semantics)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-preexisting-env-wins")

    loaded = lse.load_repo_dotenv_api_keys(fake_env)
    assert "GOOGLE_API_KEY" in loaded
    assert "LANGSMITH_API_KEY" in loaded
    assert os.environ["OPENAI_API_KEY"] == "sk-preexisting-env-wins"
    assert os.environ["GOOGLE_API_KEY"] == "AIzaSyntheticDotenvGoogle1234"
    assert os.environ["LANGSMITH_API_KEY"].startswith("lsv2_pt_synthetic_dotenv_ls_1234")
    assert "IGNORED_UNRELATED_VAR" not in os.environ
    assert settings.OPENAI_API_KEY == "sk-preexisting-env-wins"
    assert settings.GOOGLE_API_KEY == "AIzaSyntheticDotenvGoogle1234"
    assert settings.LANGSMITH_API_KEY.startswith("lsv2_pt_synthetic_dotenv_ls_1234")
    assert chatbot_service.settings.OPENAI_API_KEY == "sk-preexisting-env-wins"
    assert chatbot_service.settings.GOOGLE_API_KEY == "AIzaSyntheticDotenvGoogle1234"
    assert chatbot_service.settings.LANGSMITH_API_KEY.startswith("lsv2_pt_synthetic_dotenv_ls_1234")

    # Never logs or prints secret values
    captured = capsys.readouterr()
    assert "sk-synthetic-dotenv" not in captured.out + captured.err
    assert "AIzaSyntheticDotenvGoogle1234" not in captured.out + captured.err
    assert "lsv2_pt_synthetic_dotenv_ls_1234" not in captured.out + captured.err

    # Also verify stdlib parser fallback when python-dotenv is unavailable
    real_import = builtins.__import__

    def _block_dotenv(name, *args, **kwargs):
        if name == "dotenv":
            raise ImportError("blocked for test")
        return real_import(name, *args, **kwargs)

    fallback_env = tmp_path / "fallback.env"
    fallback_env.write_text(
        "\n".join([
            "  # comment",
            'export LANGCHAIN_API_KEY="lsv2_pt_synthetic_langchain_5678"',
            "GOOGLE_API_KEY=AIzaFallbackGoogle5678 # comment",
        ]) + "\n",
        encoding="utf-8",
    )
    for k in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(builtins, "__import__", _block_dotenv)

    lse.load_repo_dotenv_api_keys(fallback_env)
    monkeypatch.setattr(builtins, "__import__", real_import)
    assert os.environ["LANGCHAIN_API_KEY"] == "lsv2_pt_synthetic_langchain_5678"
    assert os.environ["LANGSMITH_API_KEY"] == "lsv2_pt_synthetic_langchain_5678"
    assert settings.LANGSMITH_API_KEY == "lsv2_pt_synthetic_langchain_5678"
    assert os.environ["GOOGLE_API_KEY"] == "AIzaFallbackGoogle5678"


def test_resolve_langsmith_client_loads_langchain_key_from_outer_dotenv(monkeypatch, tmp_path):
    import langsmith

    fake_env = tmp_path / ".env"
    fake_env.write_text("LANGCHAIN_API_KEY=lsv2_pt_synthetic_bridge_9999\n", encoding="utf-8")

    settings = get_settings()
    monkeypatch.setattr(lse, "REPO_ROOT_ENV_PATH", fake_env)
    monkeypatch.delenv("LANGSMITH_READ_API_KEY", raising=False)
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGCHAIN_API_KEY", raising=False)
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "")

    seen_keys: list[str] = []

    def _fake_client(*, api_key: str):
        seen_keys.append(api_key)
        return SimpleNamespace(kind="fake")

    monkeypatch.setattr(langsmith, "Client", _fake_client)

    client = lse.resolve_langsmith_client()
    assert client.kind == "fake"
    assert seen_keys == ["lsv2_pt_synthetic_bridge_9999"]
    assert settings.LANGSMITH_API_KEY == "lsv2_pt_synthetic_bridge_9999"


def test_resolve_langsmith_client_prefers_langsmith_read_api_key(monkeypatch, tmp_path, capsys):
    import os
    import langsmith

    fake_env = tmp_path / ".env"
    fake_env.write_text(
        "\n".join([
            "LANGSMITH_READ_API_KEY=lsv2_pt_synthetic_read_1111",
            "LANGSMITH_API_KEY=lsv2_pt_synthetic_write_2222",
            "LANGCHAIN_API_KEY=lsv2_pt_synthetic_chain_3333",
        ]) + "\n",
        encoding="utf-8",
    )

    settings = get_settings()
    monkeypatch.setattr(lse, "REPO_ROOT_ENV_PATH", fake_env)
    monkeypatch.delenv("LANGSMITH_READ_API_KEY", raising=False)
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGCHAIN_API_KEY", raising=False)
    monkeypatch.setattr(settings, "LANGSMITH_API_KEY", "")

    seen_keys: list[str] = []

    def _fake_client(*, api_key: str):
        seen_keys.append(api_key)
        return SimpleNamespace(kind="fake")

    monkeypatch.setattr(langsmith, "Client", _fake_client)

    client = lse.resolve_langsmith_client()
    assert client.kind == "fake"
    assert seen_keys == ["lsv2_pt_synthetic_read_1111"]
    assert os.environ["LANGSMITH_API_KEY"] == "lsv2_pt_synthetic_write_2222"
    assert settings.LANGSMITH_API_KEY == "lsv2_pt_synthetic_write_2222"

    captured = capsys.readouterr()
    assert "lsv2_pt_synthetic_read_1111" not in captured.out + captured.err
    assert "lsv2_pt_synthetic_write_2222" not in captured.out + captured.err
    assert "lsv2_pt_synthetic_chain_3333" not in captured.out + captured.err


def test_clear_langchain_llm_cache_prevents_closed_loop_errors_across_runs(monkeypatch, tmp_path):
    import asyncio
    from app.services import chatbot_service
    from evals import baseline_run
    from evals.runner import ChatbotEvalRunner, clear_langchain_llm_cache

    monkeypatch.setattr(lse, "REPO_ROOT_ENV_PATH", tmp_path / "missing.env")

    # Safely returns 0 when cache is absent or empty.
    fake_empty: dict[Any, Any] = {}
    monkeypatch.setattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", fake_empty)
    assert clear_langchain_llm_cache() == 0
    monkeypatch.delattr(chatbot_service, "_LANGCHAIN_LLM_CACHE")
    assert clear_langchain_llm_cache() == 0

    cache: dict[tuple[str, str, str], Any] = {}
    monkeypatch.setattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", cache, raising=False)
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "off")

    async def _loop_bound_call(messages, provider=None):
        loop = asyncio.get_running_loop()
        key = (str(provider or "openai"), "mock-model", "k")
        cached = cache.get(key)
        if cached is not None and cached["loop"] is not loop:
            raise RuntimeError("Event loop is closed")
        if cached is None:
            cache[key] = {"loop": loop}
        return {
            "message": "Thanks! What is Diya's date of birth?",
            "extracted_fields": {"student_full_name": "Diya Ramesh"},
            "topic_complete": False,
        }

    # Sequential asyncio.run(...) calls must clear _LANGCHAIN_LLM_CACHE between runs.
    cases = partition_dataset(lse.V2_DATASET_PATH).confirmed_safe[:2]
    runner = ChatbotEvalRunner(
        mode=EvalMode.REAL_PROVIDER,
        confirm_live=True,
        call_langchain_override=_loop_bound_call,
    )
    for case in cases:
        res = asyncio.run(runner.run_case_async(case))
        assert res.final_provider == "openai"
        assert cache == {}

    # Also verify baseline_run upload loop clears cache between _live_target rows.
    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "synthetic-test-openai-key")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    client = FakeLangSmithClient()
    rep = baseline_run.run_baseline(
        mode=EvalMode.REAL_PROVIDER,
        dataset_path=lse.V2_DATASET_PATH,
        limit=2,
        confirm_live=True,
        upload=True,
        langsmith_client=client,
        call_langchain_override=_loop_bound_call,
    )
    assert rep["upload_status"] == "uploaded"
    assert rep["total_cases"] == 2
    assert cache == {}


def test_aclose_llm_cache_closes_nested_async_clients_while_loop_open(monkeypatch):
    import asyncio
    from app.services import chatbot_service
    from evals.runner import (
        aclose_langchain_llm_cache,
        clear_langchain_llm_cache,
        eval_loop_scope,
        run_in_eval_loop,
    )

    closed_events: list[tuple[str, int]] = []

    class _FakeInnerHttpx:
        def __init__(self, label: str) -> None:
            self.label = label
            self.is_closed = False

        async def aclose(self) -> None:
            loop = asyncio.get_running_loop()
            closed_events.append((self.label, id(loop)))
            self.is_closed = True

        def __del__(self) -> None:
            if self.is_closed:
                return
            try:
                asyncio.get_running_loop().create_task(self.aclose())
            except Exception:
                pass

    class _FakeAsyncOpenAI:
        def __init__(self, label: str) -> None:
            self._client = _FakeInnerHttpx(f"{label}.httpx")
            self.is_closed = False

        async def close(self) -> None:
            loop = asyncio.get_running_loop()
            closed_events.append((f"{self._client.label}.root", id(loop)))
            self.is_closed = True

    class _FakeChatLLM:
        def __init__(self, label: str) -> None:
            self.root_async_client = _FakeAsyncOpenAI(label)

    # Async explicit close while loop is open.
    cache: dict[tuple[str, str, str], Any] = {("openai", "gpt-4o-mini", "k1"): _FakeChatLLM("async")}
    monkeypatch.setattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", cache, raising=False)
    with eval_loop_scope() as loop:
        removed = run_in_eval_loop(aclose_langchain_llm_cache())
        assert removed == 1
        assert cache == {}
        assert ("async.httpx", id(loop)) in closed_events
        assert ("async.httpx.root", id(loop)) in closed_events

    # Sync clear_langchain_llm_cache closes on existing idle eval loop.
    closed_events.clear()
    cache2: dict[tuple[str, str, str], Any] = {("openai", "gpt-4o-mini", "k2"): _FakeChatLLM("sync")}
    monkeypatch.setattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", cache2, raising=False)
    with eval_loop_scope() as loop:
        removed = clear_langchain_llm_cache()
        assert removed == 1
        assert cache2 == {}
        assert ("sync.httpx", id(loop)) in closed_events
        assert ("sync.httpx.root", id(loop)) in closed_events


def test_persistent_eval_loop_reused_across_rows(monkeypatch, tmp_path):
    import asyncio
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod
    from app.services import chatbot_service
    from evals import baseline_run

    monkeypatch.setattr(lse, "REPO_ROOT_ENV_PATH", tmp_path / "missing.env")
    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "synthetic-test-openai-key")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "off")

    legacy_loops: list[int] = []

    async def _legacy_record_loop(_messages, provider=None):
        legacy_loops.append(id(asyncio.get_running_loop()))
        return {
            "message": "Thanks! What is Diya's date of birth?",
            "extracted_fields": {"student_full_name": "Diya Ramesh"},
            "topic_complete": False,
        }

    rep = baseline_run.run_baseline(
        mode=EvalMode.REAL_PROVIDER,
        dataset_path=lse.V2_DATASET_PATH,
        limit=3,
        confirm_live=True,
        upload=True,
        langsmith_client=FakeLangSmithClient(),
        call_langchain_override=_legacy_record_loop,
    )
    assert rep["upload_status"] == "uploaded"
    assert len(legacy_loops) == 3
    assert len(set(legacy_loops)) == 1

    # Verify RealAgentEvalRunner upload run also reuses a single persistent loop.
    agent_loops: list[int] = []

    class _LoopRecordingAgentModel(_V2FakeAgentModel):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            agent_loops.append(id(asyncio.get_running_loop()))
            return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    fake_agent_model = _LoopRecordingAgentModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake_agent_model)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake_agent_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    agent_rep = ae.run_real_agent_eval(
        dataset_path=lse.V2_DATASET_PATH,
        tuning_dataset_path=None,
        limit=3,
        confirm_live=True,
        upload=True,
        langsmith_client=FakeLangSmithClient(),
    )
    assert agent_rep["uploaded_to_langsmith"] is True
    assert len(agent_loops) >= 3
    assert len(set(agent_loops)) == 1


def test_eval_loop_exception_handler_suppresses_only_aclose_closed_loop():
    from evals.runner import _eval_loop_exception_handler

    forwarded: list[dict[str, Any]] = []

    class _FakeLoop:
        def default_exception_handler(self, context: dict[str, Any]) -> None:
            forwarded.append(context)

    class _FakeCoro:
        __qualname__ = "AsyncClient.aclose"
        __name__ = "aclose"

    class _FakeFuture:
        def get_coro(self) -> Any:
            return _FakeCoro()

    loop = _FakeLoop()
    _eval_loop_exception_handler(
        loop,  # type: ignore[arg-type]
        {
            "message": "Task exception was never retrieved",
            "exception": RuntimeError("Event loop is closed"),
            "future": _FakeFuture(),
        },
    )
    assert forwarded == []

    other_ctx = {
        "message": "Task exception was never retrieved",
        "exception": RuntimeError("Something else broke"),
        "future": _FakeFuture(),
    }
    _eval_loop_exception_handler(loop, other_ctx)  # type: ignore[arg-type]
    assert forwarded == [other_ctx]


def test_run_v2_langsmith_eval_emits_progress_logs_to_stderr(monkeypatch, capsys, tmp_path):
    from app.agent import agent as agent_mod
    from app.agent import model as model_mod

    monkeypatch.setattr(lse, "REPO_ROOT_ENV_PATH", tmp_path / "missing.env")
    settings = get_settings()
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "synthetic-test-openai-key")
    monkeypatch.setattr(settings, "GOOGLE_API_KEY", "")

    fake_agent_model = _V2FakeAgentModel()
    monkeypatch.setattr(model_mod, "build_model", lambda *_a, **_kw: fake_agent_model)
    monkeypatch.setattr(model_mod, "fallback_middleware", lambda *_a, **_kw: [])
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake_agent_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    async def _fake_legacy_llm(_messages, provider=None):
        return {
            "message": "Thanks! What is Diya's date of birth?",
            "extracted_fields": {"student_full_name": "Diya Ramesh"},
            "topic_complete": False,
        }

    lse.run_v2_langsmith_eval(
        mode="both",
        limit=2,
        confirm_live=True,
        upload=True,
        langsmith_client=FakeLangSmithClient(),
        call_langchain_override=_fake_legacy_llm,
    )
    captured = capsys.readouterr()
    assert "[eval:legacy-real] 1/2 case=" in captured.err
    assert "[eval:legacy-real] 2/2 case=" in captured.err
    assert "[eval:agent-real] 1/2 case=" in captured.err
    assert "[eval:agent-real] 2/2 case=" in captured.err
    assert "row=" in captured.err
    assert "elapsed=" in captured.err
    assert "[eval:" not in captured.out

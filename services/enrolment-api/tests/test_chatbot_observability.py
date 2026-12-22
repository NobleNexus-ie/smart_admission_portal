from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.services.chatbot_observability import (
    _privacy_filter_run_operations,
    _persistence_trace_output,
    _redact_mapping,
    run_parent_chatbot_request,
    trace_commit,
    trace_persistence,
)


def test_trace_anonymizer_keeps_only_allowlisted_structural_details():
    safe = _redact_mapping({
        "messages": [{"role": "user", "content": "parent and student PII"}],
        "application_data": {"student_full_name": "student PII"},
        "field_names": ["student_full_name", "private_parent_supplied_key"],
        "validation_codes": {"date_of_birth": "future_date", "gender": "private text"},
        "current_topic": "student_details",
    })

    assert safe == {
        "messages": "[REDACTED]",
        "application_data": "[REDACTED]",
        "field_names": ["student_full_name"],
        "validation_codes": {"date_of_birth": "future_date"},
        "current_topic": "student_details",
    }


def test_custom_and_nested_langchain_runs_redact_synthetic_sensitive_values(monkeypatch):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from langchain_core.messages import HumanMessage
    from langsmith import Client, traceable
    from langsmith.run_helpers import tracing_context

    captured_runs = []
    monkeypatch.setattr(
        Client,
        "_create_run",
        lambda _self, run, **_kwargs: captured_runs.append(dict(run)),
    )
    monkeypatch.setattr(
        Client,
        "_update_run",
        lambda _self, run, **_kwargs: captured_runs.append(dict(run)),
    )
    client = Client(
        api_key="synthetic-test-key",
        info={"version": "test"},
        auto_batch_tracing=False,
        anonymizer=_redact_mapping,
        hide_inputs=_redact_mapping,
        hide_outputs=_redact_mapping,
        hide_metadata=_redact_mapping,
        process_buffered_run_ops=_privacy_filter_run_operations,
        run_ops_buffer_size=1,
    )
    prompt = "Example Student, 15/03/2021, 9876543210"

    @traceable(name="parent_chatbot_request")
    def traced_chatbot_request():
        model = FakeListChatModel(responses=[prompt])
        return model.invoke([HumanMessage(content=prompt)])

    @traceable(name="parent_chatbot_request")
    def traced_failure():
        raise RuntimeError(prompt)

    with tracing_context(
        enabled=True,
        project_name="synthetic-privacy-test",
        client=client,
    ):
        traced_chatbot_request()
        with pytest.raises(RuntimeError):
            traced_failure()
    client.flush()

    captured_text = repr(captured_runs)
    for sensitive_value in ("Example Student", "15/03/2021", "9876543210"):
        assert sensitive_value not in captured_text

    model_runs = [run for run in captured_runs if run.get("run_type") == "llm"]
    assert model_runs, "Expected LangChain to create an LLM child run"
    assert any(run.get("parent_run_id") for run in model_runs)
    assert all("serialized" not in run for run in captured_runs)
    assert all(set(run.get("extra", {})) <= {"metadata"} for run in captured_runs)
    assert all("events" not in run and "attachments" not in run for run in captured_runs)
    assert any(run.get("error") == "[REDACTED]" for run in captured_runs)


def test_llm_generation_redaction_preserves_safe_usage_model_and_finish_reason():
    from app.services.chatbot_observability import _privacy_filter_run_operations

    synthetic_values = "Example Student 15/03/2021 9876543210"
    raw_run = {
        "id": "run-id",
        "name": "ChatOpenAI",
        "run_type": "llm",
        "start_time": "2026-12-05T00:00:00Z",
        "end_time": "2026-12-05T00:00:01Z",
        "inputs": {"messages": synthetic_values},
        "outputs": {
            "generations": [[{
                "text": synthetic_values,
                "generation_info": {"finish_reason": "stop"},
                "message": {
                    "content": synthetic_values,
                    "response_metadata": {
                        "model_name": "gpt-4o-mini",
                        "finish_reason": "stop",
                    },
                    "usage_metadata": {
                        "input_tokens": 19,
                        "output_tokens": 8,
                        "total_tokens": 27,
                    },
                },
            }]],
            "llm_output": {
                "model_name": "gpt-4o-mini",
                "token_usage": {
                    "prompt_tokens": 19,
                    "completion_tokens": 8,
                    "total_tokens": 27,
                },
            },
        },
        "extra": {"metadata": {"ls_provider": "openai", "ls_model_name": "gpt-4o-mini"}},
        "serialized": {"repr": synthetic_values},
        "events": [{"token": synthetic_values}],
    }

    captured = repr(_privacy_filter_run_operations([raw_run]))
    assert all(value not in captured for value in (
        "Example Student", "15/03/2021", "9876543210",
    ))
    safe = _privacy_filter_run_operations([raw_run])[0]
    assert safe["start_time"] and safe["end_time"]
    assert safe["extra"]["metadata"] == {
        "ls_provider": "openai",
        "ls_model_name": "gpt-4o-mini",
    }
    llm_output = safe["outputs"]["llm_output"]
    assert llm_output["token_usage"]["total_tokens"] == 27
    generation = safe["outputs"]["generations"][0][0]
    assert generation["finish_reason"] == "stop"
    assert generation["generation_success"] is True
    assert generation["sanitized_model_output"]["text"] == "[REDACTED]"


def test_parent_trace_reports_final_provider_status_and_safe_failures():
    from app.services import chatbot_observability as observability

    execution = {}
    token = observability._CURRENT_REQUEST_EXECUTION.set(execution)
    try:
        observability.record_chatbot_execution(
            final_provider="google",
            execution_status="success",
            provider_failures=[{"provider": "openai", "category": "timeout"}],
            fallback_depth=1,
        )
        output = observability._parent_request_trace_output(
            {"current_topic": "student_details"}, execution,
        )
    finally:
        observability._CURRENT_REQUEST_EXECUTION.reset(token)

    safe = _redact_mapping(output)
    assert safe["final_provider"] == "google"
    assert safe["execution_status"] == "success"
    assert safe["fallback_depth"] == 1
    assert safe["provider_failures"] == [{"provider": "openai", "failure_category": "timeout"}]


@pytest.mark.parametrize("provider, failures, expected_depth", [
    ("openai", [], 0),
    ("google", [{"provider": "openai", "category": "timeout"}], 1),
    ("fallback", [
        {"provider": "openai", "category": "timeout"},
        {"provider": "google", "category": "network"},
    ], 2),
])
def test_parent_trace_fallback_depth_matches_completed_attempts(provider, failures, expected_depth):
    from app.services import chatbot_observability as observability

    execution = {}
    token = observability._CURRENT_REQUEST_EXECUTION.set(execution)
    try:
        observability.record_chatbot_execution(
            final_provider=provider,
            execution_status="success",
            provider_failures=failures,
            fallback_depth=expected_depth,
        )
        output = observability._parent_request_trace_output({}, execution)
    finally:
        observability._CURRENT_REQUEST_EXECUTION.reset(token)

    assert _redact_mapping(output)["fallback_depth"] == expected_depth


def _install_stage_spies(monkeypatch):
    """Record _call_llm execution summaries and rule-based fallback without LangSmith I/O."""
    from app.services import chatbot_service

    stages = []

    def record_execution(
        *,
        final_provider: str,
        execution_status: str,
        provider_failures: list[dict[str, str]] | None = None,
        fallback_depth: int = 0,
        fallback_reason: str | None = None,
    ) -> None:
        stages.append({
            "name": "execution_record",
            "final_provider": final_provider,
            "execution_status": execution_status,
            "provider_failures": list(provider_failures or []),
            "fallback_depth": fallback_depth,
            "fallback_reason": fallback_reason,
        })

    async def rule_fallback(fallback, messages, *, reason, failure_category=None,
                            failed_provider=None, failed_model=None):
        stages.append({
            "name": "rule_based_fallback", "provider": "fallback",
            "model": "rule-based", "status": "started", "fallback_reason": reason,
            "failure_category": failure_category, "failed_provider": failed_provider,
            "failed_model": failed_model,
        })
        result = fallback(messages)
        stages[-1]["status"] = "success"
        return result

    monkeypatch.setattr(chatbot_service, "record_chatbot_execution", record_execution)
    monkeypatch.setattr(chatbot_service, "trace_rule_based_fallback", rule_fallback)
    return stages


def test_openai_success_executes_only_openai_stage(monkeypatch):
    from app.services import chatbot_service

    stages = _install_stage_spies(monkeypatch)
    settings = SimpleNamespace(
        OPENAI_API_KEY="synthetic-openai-key",
        GOOGLE_API_KEY="synthetic-google-key",
        LLM_MODEL="gpt-4o-mini",
        LLM_FALLBACK_MODEL="gemini-2.5-flash",
    )
    monkeypatch.setattr(chatbot_service, "settings", settings)
    prompt = "Example Student 15/03/2021 9876543210"
    calls = []

    async def fake_langchain(_messages, provider=None):
        calls.append(provider)
        return {"message": prompt, "extracted_fields": {"student_full_name": "Example Student"}}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_langchain)

    result = asyncio.run(chatbot_service._call_llm([{"role": "user", "content": prompt}]))

    assert result["message"] == prompt
    assert calls == ["openai"]
    assert len(stages) == 1
    assert stages[0]["name"] == "execution_record"
    assert stages[0]["final_provider"] == "openai"
    assert stages[0]["execution_status"] == "success"
    assert stages[0]["fallback_depth"] == 0
    assert stages[0]["provider_failures"] == []
    assert all(value not in repr(stages) for value in (
        "Example Student", "15/03/2021", "9876543210",
    ))


def test_openai_failure_then_gemini_success_skips_rules(monkeypatch):
    from app.services import chatbot_service

    stages = _install_stage_spies(monkeypatch)
    settings = SimpleNamespace(
        OPENAI_API_KEY="synthetic-openai-key",
        GOOGLE_API_KEY="synthetic-google-key",
        LLM_MODEL="gpt-4o-mini",
        LLM_FALLBACK_MODEL="gemini-2.5-flash",
    )
    monkeypatch.setattr(chatbot_service, "settings", settings)
    prompt = "Example Student 15/03/2021 9876543210"
    calls = []

    async def failed_openai(_messages, provider=None):
        calls.append("openai")
        assert provider == "openai"
        raise TimeoutError(prompt)

    async def successful_gemini(_messages, provider=None):
        calls.append("gemini")
        assert provider == "google"
        return {"message": "Gemini response", "extracted_fields": {}}

    # The provider argument verifies the second call selects Gemini explicitly.
    async def dispatch(messages, provider=None):
        if provider == "openai":
            return await failed_openai(messages, provider)
        return await successful_gemini(messages, provider)

    monkeypatch.setattr(chatbot_service, "_call_langchain", dispatch)

    result = asyncio.run(chatbot_service._call_llm([
        {"role": "system", "content": "CURRENT TOPIC: student_details"},
        {"role": "user", "content": prompt},
    ]))

    assert calls == ["openai", "gemini"]
    assert result["message"] == "Gemini response"
    assert [stage["name"] for stage in stages] == ["execution_record"]
    assert stages[0]["final_provider"] == "google"
    assert stages[0]["execution_status"] == "success"
    assert stages[0]["fallback_depth"] == 1
    assert stages[0]["provider_failures"] == [{"provider": "openai", "category": "timeout"}]
    assert all(value not in repr(stages) for value in (
        "Example Student", "15/03/2021", "9876543210", prompt,
    ))


def test_openai_and_gemini_fail_then_rule_fallback_returns_response(monkeypatch):
    from app.services import chatbot_service

    stages = _install_stage_spies(monkeypatch)
    monkeypatch.setattr(chatbot_service, "settings", SimpleNamespace(
        OPENAI_API_KEY="synthetic-openai-key",
        GOOGLE_API_KEY="synthetic-google-key",
        LLM_MODEL="gpt-4o-mini",
        LLM_FALLBACK_MODEL="gemini-2.5-flash",
    ))
    calls = []

    async def failed_provider(_messages, provider=None):
        calls.append(provider)
        if provider == "openai":
            raise TimeoutError("synthetic timeout message")
        raise RuntimeError("synthetic provider error")

    monkeypatch.setattr(chatbot_service, "_call_langchain", failed_provider)
    result = asyncio.run(chatbot_service._call_llm([
        {"role": "system", "content": "CURRENT TOPIC: student_details"},
        {"role": "user", "content": "hello"},
    ]))

    assert calls == ["openai", "google"]
    assert [stage["name"] for stage in stages] == ["execution_record", "rule_based_fallback"]
    assert stages[0]["final_provider"] == "fallback"
    assert stages[0]["fallback_depth"] == 2
    assert stages[0]["provider_failures"] == [
        {"provider": "openai", "category": "timeout"},
        {"provider": "google", "category": "unexpected"},
    ]
    assert stages[0]["fallback_reason"] == "all_ai_providers_failed"
    assert stages[-1]["fallback_reason"] == "all_ai_providers_failed"
    assert stages[-1]["status"] == "success"
    assert "child's full name" in result["message"]
    assert "Gemini response" not in result["message"]


def test_gemini_stage_runs_when_google_is_the_selected_provider(monkeypatch):
    from app.services import chatbot_service

    stages = _install_stage_spies(monkeypatch)
    monkeypatch.setattr(chatbot_service, "settings", SimpleNamespace(
        OPENAI_API_KEY=None,
        GOOGLE_API_KEY="synthetic-google-key",
        LLM_MODEL="gpt-4o-mini",
        LLM_FALLBACK_MODEL="gemini-2.5-flash",
    ))

    calls = []
    async def selected_provider(_messages, provider=None):
        calls.append(provider)
        if provider == "openai":
            raise chatbot_service.ProviderConfigurationError("missing synthetic OpenAI credential")
        return {"message": "Welcome", "extracted_fields": {}}

    monkeypatch.setattr(chatbot_service, "_call_langchain", selected_provider)
    result = asyncio.run(chatbot_service._call_llm([{"role": "user", "content": "hello"}]))

    assert result["message"] == "Welcome"
    assert calls == ["openai", "google"]
    assert [stage["name"] for stage in stages] == ["execution_record"]
    assert stages[0]["final_provider"] == "google"
    assert stages[0]["fallback_depth"] == 1
    assert stages[0]["provider_failures"] == [{"provider": "openai", "category": "configuration"}]


@pytest.mark.parametrize("exception, expected", [
    (type("ProviderConfigurationError", (RuntimeError,), {})("private detail"), "configuration"),
    (type("NotFoundError", (Exception,), {"status_code": 404})("private detail"), "model_not_found"),
    (type("Http404Error", (Exception,), {"status_code": 404})("private detail"), "model_not_found"),
    (TimeoutError("private detail"), "timeout"),
    (type("AuthenticationError", (Exception,), {})("private detail"), "authentication"),
    (type("RateLimitError", (Exception,), {})("private detail"), "rate_limit"),
    (type("OutputParserException", (Exception,), {})("private detail"), "malformed_response"),
    (RuntimeError("private detail"), "unexpected"),
])
def test_provider_failure_categories_are_safe(exception, expected):
    from app.services.chatbot_service import _provider_failure_category

    assert _provider_failure_category(exception) == expected
    assert "private detail" not in repr(_provider_failure_category(exception))


def test_provider_failure_categories_use_installed_sdk_exception_classes():
    from app.services.chatbot_service import _provider_failure_category

    openai = pytest.importorskip("openai")
    google_exceptions = pytest.importorskip("google.api_core.exceptions")
    actual_cases = [
        (openai.APIConnectionError, "network"),
        (openai.NotFoundError, "model_not_found"),
        (google_exceptions.NotFound, "model_not_found"),
        (google_exceptions.ResourceExhausted, "rate_limit"),
        (google_exceptions.ServiceUnavailable, "network"),
    ]
    for exception_class, expected in actual_cases:
        exception = exception_class.__new__(exception_class)
        assert _provider_failure_category(exception) == expected


@pytest.mark.parametrize("exception_type, expected", [
    (TimeoutError, "timeout"),
    (type("AuthenticationError", (Exception,), {}), "authentication"),
    (type("RateLimitError", (Exception,), {}), "rate_limit"),
    (type("OutputParserException", (Exception,), {}), "malformed_response"),
    (RuntimeError, "unexpected"),
])
def test_provider_error_categories_still_fall_through_to_rules(
    monkeypatch, exception_type, expected,
):
    from app.services import chatbot_service

    stages = _install_stage_spies(monkeypatch)
    monkeypatch.setattr(chatbot_service, "settings", SimpleNamespace(
        OPENAI_API_KEY="synthetic-openai-key",
        GOOGLE_API_KEY="synthetic-google-key",
        LLM_MODEL="gpt-4o-mini",
        LLM_FALLBACK_MODEL="gemini-2.5-flash",
    ))
    calls = []

    async def fail_both(_messages, provider=None):
        calls.append(provider)
        raise exception_type("synthetic failure detail")

    monkeypatch.setattr(chatbot_service, "_call_langchain", fail_both)
    result = asyncio.run(chatbot_service._call_llm([
        {"role": "system", "content": "CURRENT TOPIC: student_details"},
        {"role": "user", "content": "hello"},
    ]))

    assert calls == ["openai", "google"]
    assert stages[0]["provider_failures"] == [
        {"provider": "openai", "category": expected},
        {"provider": "google", "category": expected},
    ]
    assert stages[-1]["name"] == "rule_based_fallback"
    assert stages[-1]["status"] == "success"
    assert "synthetic failure detail" not in repr(stages)
    assert result["extracted_fields"] == {}


def test_trace_persistence_does_not_change_successful_flush_behavior():
    class DB:
        flushed = False

        async def flush(self):
            self.flushed = True

    db = DB()
    asyncio.run(trace_persistence(db, "chatbot_session_flush"))
    assert db.flushed is True


def test_successful_persistence_trace_has_no_error_type():
    output = _persistence_trace_output("chatbot_session_flush", True, None)
    assert output == {
        "operation": "chatbot_session_flush",
        "persistence_succeeded": True,
    }
    assert _redact_mapping({"error_type": None})["error_type"] is None


def test_failed_persistence_trace_keeps_only_exception_type():
    output = _persistence_trace_output("application_submit", False, "RuntimeError")
    assert output["persistence_succeeded"] is False
    assert output["error_type"] == "RuntimeError"


def test_trace_persistence_preserves_database_errors():
    class DB:
        async def flush(self):
            raise RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        asyncio.run(trace_persistence(DB(), "application_submit"))


def test_unavailable_tracing_runs_chatbot_operation_once(monkeypatch):
    from app.services import chatbot_observability

    class Service:
        calls = 0

        async def _process_response(self, *_args):
            from langsmith.run_helpers import get_tracing_context

            self.calls += 1
            assert get_tracing_context().get("enabled") is False
            return {"status": "active"}

    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: None)
    service = Service()
    result = asyncio.run(run_parent_chatbot_request(service, "session", "parent", "message"))

    assert result == {"status": "active"}
    assert service.calls == 1


def test_trace_commit_reports_commit_stage_and_preserves_errors(monkeypatch):
    from app.services import chatbot_observability

    recorded: list[tuple[str, bool, str | None, str | None]] = []

    async def fake_record(operation, succeeded, error_type=None, *, stage=None):
        recorded.append((operation, succeeded, error_type, stage))

    monkeypatch.setattr(chatbot_observability, "_record_persistence", fake_record)

    class OKDB:
        committed = False

        async def flush(self):
            pass

        async def commit(self):
            self.committed = True

    db = OKDB()
    asyncio.run(trace_persistence(db, "chatbot_session_flush"))
    asyncio.run(trace_commit(db, "db_commit"))
    assert db.committed is True
    assert recorded == [
        ("chatbot_session_flush", True, None, "flush"),
        ("db_commit", True, None, "commit"),
    ]

    class FailDB:
        async def commit(self):
            raise RuntimeError("commit failed")

    with pytest.raises(RuntimeError, match="commit failed"):
        asyncio.run(trace_commit(FailDB(), "db_commit"))
    assert recorded[-1] == ("db_commit", False, "RuntimeError", "commit")


def test_langsmith_client_does_not_cache_init_failure(monkeypatch):
    import langsmith
    from app.services import chatbot_observability

    monkeypatch.setattr(chatbot_observability, "_CLIENT_CACHE", None)
    monkeypatch.setattr(
        chatbot_observability,
        "get_settings",
        lambda: SimpleNamespace(
            LANGSMITH_TRACING=True,
            LANGSMITH_API_KEY="synthetic-key",
            LANGSMITH_PROJECT="VedaAcademy-Parent-Chatbot",
        ),
    )

    attempts = {"count": 0}

    def fake_client(**_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient init failure")
        return SimpleNamespace(ok=True)

    monkeypatch.setattr(langsmith, "Client", fake_client)

    assert chatbot_observability._langsmith_client() is None
    client = chatbot_observability._langsmith_client()
    assert client is not None and client.ok is True
    assert attempts["count"] == 2


@pytest.mark.parametrize(
    "method_name,args,expected_entrypoint,expected_result",
    [
        ("start_conversation", ("parent-1",), "chatbot.start", {"session_id": "s1"}),
        ("select_child", ("s1", "parent-1", "c1"), "chatbot.select_child", {"session_id": "s1"}),
        ("resume_session", ("s1", "parent-1"), "chatbot.resume", {"session_id": "s1"}),
        ("get_summary", ("s1", "parent-1"), "chatbot.summary", {"session_id": "s1"}),
        ("search_schools", ("s1", "parent-1"), "chatbot.search_schools", [{"id": "sch1"}]),
        ("switch_to_form", ("s1", "parent-1"), "chatbot.switch_to_form", {"session_id": "s1"}),
        ("list_sessions", ("parent-1",), "chatbot.sessions.list", [{"session_id": "s1"}]),
        ("delete_sessions", (["s1"], "parent-1"), "chatbot.sessions.delete", {"deleted": 1}),
    ],
)
def test_other_chatbot_endpoints_emit_parent_chatbot_request_root(
    monkeypatch, method_name, args, expected_entrypoint, expected_result
):
    from langsmith import Client
    from app.services import chatbot_service

    captured_runs = []
    monkeypatch.setattr(
        Client,
        "_create_run",
        lambda _self, run, **_kwargs: captured_runs.append(dict(run)),
    )
    monkeypatch.setattr(
        Client,
        "_update_run",
        lambda _self, run, **_kwargs: captured_runs.append(dict(run)),
    )
    client = Client(
        api_key="synthetic-test-key",
        info={"version": "test"},
        auto_batch_tracing=False,
        anonymizer=_redact_mapping,
        hide_inputs=_redact_mapping,
        hide_outputs=_redact_mapping,
        hide_metadata=_redact_mapping,
        process_buffered_run_ops=_privacy_filter_run_operations,
        run_ops_buffer_size=1,
    )
    from app.services import chatbot_observability

    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: client)
    monkeypatch.setattr(
        chatbot_observability,
        "get_settings",
        lambda: SimpleNamespace(
            LANGSMITH_TRACING=True,
            LANGSMITH_API_KEY="synthetic-test-key",
            LANGSMITH_PROJECT="VedaAcademy-Parent-Chatbot",
        ),
    )

    service = chatbot_service.ChatbotService(db=SimpleNamespace())
    async def fake_impl(*_args, **_kwargs):
        return expected_result

    monkeypatch.setattr(service, f"_{method_name}", fake_impl)
    result = asyncio.run(getattr(service, method_name)(*args))
    assert result == expected_result

    roots = [r for r in captured_runs if r.get("name") == "parent_chatbot_request"]
    assert roots, f"Expected parent_chatbot_request root run for {method_name}"
    assert any(
        (r.get("inputs") or {}).get("entrypoint") == expected_entrypoint
        for r in roots
    )
    assert any(
        (r.get("outputs") or {}).get("success") is True
        for r in roots
        if r.get("outputs")
    )


def _install_offline_langsmith_client(monkeypatch):
    """Capture all runs emitted through the real _langsmith_client() without network I/O."""
    from langsmith import Client
    from app.services import chatbot_observability

    captured_runs: list[dict] = []
    orig_init = Client.__init__

    def offline_init(self, *args, **kwargs):
        kwargs.setdefault("auto_batch_tracing", False)
        kwargs.setdefault("info", {"version": "test"})
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(Client, "__init__", offline_init)
    monkeypatch.setattr(
        Client,
        "_create_run",
        lambda _self, run, **_kwargs: captured_runs.append(dict(run)),
    )
    monkeypatch.setattr(
        Client,
        "_update_run",
        lambda _self, run, **_kwargs: captured_runs.append(dict(run)),
    )
    monkeypatch.setattr(chatbot_observability, "_CLIENT_CACHE", None)
    return captured_runs


def test_langsmith_env_vars_only_enable_and_verbatim_project(monkeypatch, caplog):
    import logging
    from app.services import chatbot_observability

    _install_offline_langsmith_client(monkeypatch)
    for var in (
        "LANGSMITH_TRACING",
        "LANGSMITH_API_KEY",
        "LANGSMITH_PROJECT",
        "LANGSMITH_ENDPOINT",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_API_KEY",
        "LANGCHAIN_PROJECT",
        "APP_ENV",
        "ENVIRONMENT",
    ):
        monkeypatch.delenv(var, raising=False)

    # Ambient LANGCHAIN_* env vars alone must NOT enable tracing.
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGCHAIN_API_KEY", "synthetic-langchain-key")
    monkeypatch.setenv("LANGCHAIN_PROJECT", "wrong-project")
    assert chatbot_observability.tracing_available() is False
    assert chatbot_observability._langsmith_client() is None

    # Enabling via LANGSMITH_* env vars works and uses LANGSMITH_PROJECT verbatim (trimmed).
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "  VedaAcademy-Parent-Chatbot  ")
    monkeypatch.setenv("APP_ENV", "staging")
    with caplog.at_level(logging.INFO, logger=chatbot_observability.logger.name):
        assert chatbot_observability.tracing_available() is True
        # Second call hits _CLIENT_CACHE and must not emit a duplicate init log.
        assert chatbot_observability._langsmith_client() is not None
    info_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert info_msgs == ["LangSmith tracing enabled, project=VedaAcademy-Parent-Chatbot"]
    assert "synthetic-langsmith-key" not in "\n".join(info_msgs)
    assert chatbot_observability.langsmith_project_name() == "VedaAcademy-Parent-Chatbot"

    monkeypatch.setenv("APP_ENV", "prod")
    assert chatbot_observability.langsmith_project_name() == "VedaAcademy-Parent-Chatbot"

    # Project names already ending in -dev or -prod are not changed.
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot-dev")
    assert chatbot_observability.langsmith_project_name() == "VedaAcademy-Parent-Chatbot-dev"
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot-prod")
    assert chatbot_observability.langsmith_project_name() == "VedaAcademy-Parent-Chatbot-prod"

    # Unset LANGSMITH_PROJECT falls back to the default project name.
    monkeypatch.delenv("LANGSMITH_PROJECT", raising=False)
    monkeypatch.setattr(
        chatbot_observability,
        "get_settings",
        lambda: SimpleNamespace(
            LANGSMITH_TRACING=True,
            LANGSMITH_API_KEY="synthetic-langsmith-key",
        ),
    )
    assert chatbot_observability.langsmith_project_name() == "VedaAcademy-Parent-Chatbot"


def test_tags_and_hashed_session_metadata_preserve_redaction():
    from app.services import chatbot_observability

    raw_sid = "parent-session-uuid-9876543210"
    hashed_sid = chatbot_observability.hash_session_id(raw_sid)
    assert hashed_sid is not None and hashed_sid.startswith("sha256:")
    assert raw_sid not in hashed_sid

    safe_meta = _redact_mapping({
        "session_id": hashed_sid,
        "thread_id": raw_sid,
        "env": "prod",
        "agent_mode": "on",
        "model": "gpt-4o-mini",
        "latency_ms": 42.5,
        "parent_name": "Should Be Redacted",
    })
    assert safe_meta["session_id"] == hashed_sid
    assert safe_meta["thread_id"] == "[REDACTED]"
    assert safe_meta["env"] == "prod"
    assert safe_meta["agent_mode"] == "on"
    assert safe_meta["model"] == "gpt-4o-mini"
    assert safe_meta["latency_ms"] == 42.5
    assert safe_meta["parent_name"] == "[REDACTED]"

    # Raw (unhashed) session_id values are always redacted.
    assert _redact_mapping({"session_id": raw_sid})["session_id"] == "[REDACTED]"

    # Only allowlisted env/agent_mode tags survive _privacy_filter_run_operations.
    filtered = _privacy_filter_run_operations([{
        "id": "r1",
        "name": "parent_admissions_agent",
        "run_type": "chain",
        "tags": ["env:prod", "agent_mode:on", "student:Example Student", "env:prod"],
    }])
    assert filtered[0]["tags"] == ["env:prod", "agent_mode:on"]


def test_agent_tracing_captures_tags_metadata_tokens_latency_and_redacts_pii(monkeypatch):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from app.agent import agent as agent_mod, memory
    from app.agent.tools import AgentContext
    from app.services import chatbot_observability, chatbot_service

    memory.reset_checkpointer()
    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("AGENT_MODE", "on")

    class ScriptedToolModel(BaseChatModel):
        idx: int = 0

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            if self.idx == 0:
                self.idx += 1
                msg = AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "propose_fields",
                        "args": {
                            "fields": {
                                "student_full_name": "Example Student",
                                "date_of_birth": "15/03/2021",
                            },
                            "evidence": "Example Student born 15/03/2021",
                        },
                        "id": "call_1",
                    }],
                    usage_metadata={"input_tokens": 11, "output_tokens": 6, "total_tokens": 17},
                    response_metadata={"model_name": "gpt-4o-mini"},
                )
            else:
                self.idx += 1
                msg = AIMessage(
                    content="Got it for Example Student. What is the emergency phone?",
                    usage_metadata={"input_tokens": 19, "output_tokens": 8, "total_tokens": 27},
                    response_metadata={"model_name": "gpt-4o-mini"},
                )
            return ChatResult(generations=[ChatGeneration(message=msg)])

        def bind_tools(self, tools, **kwargs):
            return self

        @property
        def _llm_type(self) -> str:
            return "fake-tool-model"

    raw_session_id = "11111111-2222-3333-4444-555555555555"
    canary_prompt = "My child is Example Student born 15/03/2021 phone 9876543210"
    fake_model = ScriptedToolModel()
    monkeypatch.setattr(agent_mod, "build_model", lambda *_a, **_kw: fake_model)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_a, **_kw: [])

    class FakeService:
        async def _process_response(self, sid, _pid, message):
            ctx = AgentContext(user_message=message, topic="student_details")
            res = await agent_mod.run_agent_turn(ctx, sid, [], agent_mode="on")
            chatbot_observability.record_chatbot_execution(
                final_provider="openai",
                execution_status="success",
                provider_failures=[],
                fallback_depth=0,
            )
            return {"current_topic": res.topic, "message": res.reply}

    try:
        result = asyncio.run(
            chatbot_observability.run_parent_chatbot_request(
                FakeService(), raw_session_id, "parent-1", canary_prompt,
            )
        )
        client = chatbot_observability._langsmith_client()
        if client is not None:
            client.flush()
    finally:
        memory.reset_checkpointer()

    assert result["current_topic"] == "student_details"

    # Zero canary PII or raw session IDs anywhere in emitted runs.
    captured_text = repr(captured_runs)
    for sensitive in ("Example Student", "15/03/2021", "9876543210", raw_session_id):
        assert sensitive not in captured_text

    # No duplicate custom spans remain.
    run_names = {r.get("name") for r in captured_runs}
    for removed in (
        "candidate_field_extraction",
        "openai_attempt",
        "gemini_attempt",
        "provider_attempt_failure",
    ):
        assert removed not in run_names

    # Native agent/tool/LLM runs are present.
    assert "parent_admissions_agent" in run_names
    assert "propose_fields" in run_names
    assert any(r.get("run_type") == "llm" for r in captured_runs)

    # Root run captures project, tags, hashed session_id, model, token_usage, and latency_ms.
    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert completed_roots
    root = completed_roots[-1]
    assert root.get("session_name") == "VedaAcademy-Parent-Chatbot"
    assert set(root.get("tags") or []) == {
        "env:staging",
        "agent_mode:on",
        "provider:openai",
        "turn:llm",
        "fallback:none",
    }
    root_meta = (root.get("extra") or {}).get("metadata") or {}
    assert root_meta["env"] == "staging"
    assert root_meta["agent_mode"] == "on"
    assert root_meta["model"] == "gpt-4o-mini"
    assert root_meta["session_id"] == chatbot_observability.hash_session_id(raw_session_id)
    for token_key in ("token_usage", "input_tokens", "output_tokens", "total_tokens"):
        assert token_key not in root_meta
    llm_runs = [r for r in captured_runs if r.get("run_type") == "llm" and r.get("end_time") is not None]
    assert len(llm_runs) == 2
    assert sum(r["outputs"]["generations"][0][0]["token_usage"]["total_tokens"] for r in llm_runs) == 44
    assert isinstance(root_meta["latency_ms"], (int, float)) and root_meta["latency_ms"] >= 0
    assert "token_usage" not in (root.get("outputs") or {})
    assert (root.get("outputs") or {}).get("fallback_reason") == "none"
    assert isinstance((root.get("outputs") or {}).get("latency_ms"), (int, float))


def test_standalone_agent_turn_tracing_populates_root_usage_and_latency(monkeypatch):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from app.agent import agent as agent_mod, memory
    from app.agent.tools import AgentContext
    from app.services import chatbot_observability

    memory.reset_checkpointer()
    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AGENT_MODE", "shadow")

    class OneShotModel(BaseChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            msg = AIMessage(
                content="Hello parent for Example Student",
                usage_metadata={"input_tokens": 12, "output_tokens": 5, "total_tokens": 17},
                response_metadata={"model_name": "gpt-4o-mini"},
            )
            return ChatResult(generations=[ChatGeneration(message=msg)])

        def bind_tools(self, tools, **kwargs):
            return self

        @property
        def _llm_type(self) -> str:
            return "fake-tool-model"

    raw_session_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    try:
        asyncio.run(
            agent_mod.run_agent_turn(
                AgentContext(user_message="Example Student 15/03/2021 9876543210"),
                raw_session_id,
                [],
                model=OneShotModel(),
                thread_prefix="shadow:",
            )
        )
        client = chatbot_observability._langsmith_client()
        if client is not None:
            client.flush()
    finally:
        memory.reset_checkpointer()

    captured_text = repr(captured_runs)
    for sensitive in ("Example Student", "15/03/2021", "9876543210", raw_session_id):
        assert sensitive not in captured_text

    completed_agent_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_admissions_agent" and not r.get("parent_run_id") and r.get("end_time")
    ]
    assert completed_agent_roots
    root = completed_agent_roots[-1]
    assert root.get("session_name") == "VedaAcademy-Parent-Chatbot"
    assert set(root.get("tags") or []) == {"env:dev", "agent_mode:shadow"}
    root_meta = (root.get("extra") or {}).get("metadata") or {}
    assert root_meta["session_id"] == chatbot_observability.hash_session_id(raw_session_id)
    assert root_meta["model"] == "gpt-4o-mini"
    for token_key in ("token_usage", "input_tokens", "output_tokens", "total_tokens"):
        assert token_key not in root_meta
    llm_runs = [r for r in captured_runs if r.get("run_type") == "llm" and r.get("end_time") is not None]
    assert len(llm_runs) == 1
    assert llm_runs[0]["outputs"]["generations"][0][0]["token_usage"] == {
        "input_tokens": 12,
        "output_tokens": 5,
        "total_tokens": 17,
    }
    assert isinstance(root_meta["latency_ms"], (int, float)) and root_meta["latency_ms"] >= 0


def test_root_run_fallback_reason_reports_none_or_failure_reason(monkeypatch):
    from app.services import chatbot_observability

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")

    class NoFallbackService:
        async def _process_response(self, _sid, _pid, _message):
            chatbot_observability.record_chatbot_execution(
                final_provider="openai",
                execution_status="success",
                provider_failures=[],
                fallback_depth=0,
            )
            return {"current_topic": "student_details", "message": "ok"}

    class FailureFallbackService:
        async def _process_response(self, _sid, _pid, _message):
            chatbot_observability.record_chatbot_execution(
                final_provider="fallback",
                execution_status="success",
                provider_failures=[
                    {"provider": "openai", "category": "timeout"},
                    {"provider": "google", "category": "unexpected"},
                ],
                fallback_depth=2,
                fallback_reason="all_ai_providers_failed",
            )
            return {"current_topic": "student_details", "message": "fallback"}

    asyncio.run(
        chatbot_observability.run_parent_chatbot_request(
            NoFallbackService(), "11111111-2222-3333-4444-555555555555", "parent-1", "hello",
        )
    )
    asyncio.run(
        chatbot_observability.run_parent_chatbot_request(
            FailureFallbackService(), "11111111-2222-3333-4444-555555555555", "parent-1", "hello",
        )
    )
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert len(completed_roots) == 2
    assert (completed_roots[0].get("outputs") or {}).get("fallback_reason") == "none"
    assert (completed_roots[1].get("outputs") or {}).get("fallback_reason") == "all_ai_providers_failed"


def test_provider_failures_sanitization_is_idempotent():
    raw = {
        "provider_failures": [
            {"provider": "openai", "category": "model_not_found"},
            {"provider": "google", "failure_category": "timeout"},
        ],
    }
    first = _redact_mapping(raw)
    second = _redact_mapping(first)
    expected = {
        "provider_failures": [
            {"provider": "openai", "failure_category": "model_not_found"},
            {"provider": "google", "failure_category": "timeout"},
        ],
    }
    assert first == expected
    assert second == expected


def test_wire_level_root_run_preserves_openai_provider_failure_after_privacy_filter(monkeypatch):
    from app.services import chatbot_observability

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")

    class OpenAIFailGeminiSuccessService:
        async def _process_response(self, _sid, _pid, _message):
            chatbot_observability.record_chatbot_execution(
                final_provider="google",
                execution_status="success",
                provider_failures=[{"provider": "openai", "category": "model_not_found"}],
                fallback_depth=1,
            )
            return {"current_topic": "student_details", "message": "ok"}

    asyncio.run(
        chatbot_observability.run_parent_chatbot_request(
            OpenAIFailGeminiSuccessService(),
            "11111111-2222-3333-4444-555555555555",
            "parent-1",
            "My child is Example Student",
        )
    )
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert completed_roots
    root = completed_roots[-1]
    assert root["outputs"]["final_provider"] == "google"
    assert root["outputs"]["fallback_depth"] == 1
    assert root["outputs"]["provider_failures"] == [
        {"provider": "openai", "failure_category": "model_not_found"},
    ]

    # Re-running the privacy filter over the already-sanitized run must be idempotent.
    refiltered = _privacy_filter_run_operations([root])[0]
    assert refiltered["outputs"]["provider_failures"] == [
        {"provider": "openai", "failure_category": "model_not_found"},
    ]


def test_chatbot_extraction_gemini_and_openai_declarations_expose_all_fields():
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from langchain_google_genai._function_utils import convert_to_genai_function_declarations
    from app.services.chatbot_service import ALL_FIELDS, ChatbotExtraction

    genai_tool = convert_to_genai_function_declarations([ChatbotExtraction])
    assert len(genai_tool.function_declarations) == 1
    decl = genai_tool.function_declarations[0]
    extracted_prop = decl.parameters.properties["extracted_fields"]
    assert extracted_prop.items.properties["field"].enum
    assert set(extracted_prop.items.properties["field"].enum) == set(ALL_FIELDS)
    assert "value" in extracted_prop.items.properties

    openai_tool = convert_to_openai_tool(ChatbotExtraction)
    oa_items = openai_tool["function"]["parameters"]["properties"]["extracted_fields"]["items"]
    assert set(oa_items["properties"]["field"]["enum"]) == set(ALL_FIELDS)
    assert "value" in oa_items["properties"]


def test_api_turn_with_structured_extraction_items_validates_and_ignores_topic_complete(monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4
    import httpx
    from fastapi import FastAPI
    from app.database import get_db
    from app.deps import get_current_parent
    from app.routers import chatbot as chatbot_router
    from app.services import chatbot_service
    from app.services.chatbot_service import ChatbotExtraction, ExtractedFieldItem

    class _FakeStructuredLLM:
        def __init__(self, output: ChatbotExtraction | Exception):
            self._output = output

        async def ainvoke(self, _messages):
            if isinstance(self._output, Exception):
                raise self._output
            return self._output

    class _FakeChatModel:
        def __init__(self, output: ChatbotExtraction | Exception):
            self._output = output

        def with_structured_output(self, schema, method=None):
            assert schema is ChatbotExtraction
            assert method == "function_calling"
            return _FakeStructuredLLM(self._output)

    class _FakeSession:
        def __init__(self):
            self.id = uuid4()
            self.parent_id = uuid4()
            self.current_topic = "student_details"
            self.application_data = {}
            self.conversation_history = []
            self.status = "active"
            self.created_at = datetime.now(timezone.utc)
            self.updated_at = datetime.now(timezone.utc)

    class _FakeDB:
        def __init__(self, session):
            self.session = session

        async def scalar(self, _stmt):
            return self.session

        async def flush(self):
            return None

    monkeypatch.setattr(chatbot_service, "settings", SimpleNamespace(
        OPENAI_API_KEY="synthetic-openai-key",
        GOOGLE_API_KEY="synthetic-google-key",
        LLM_MODEL="nonexistent-model",
        LLM_FALLBACK_MODEL="gemini-2.5-flash",
        LLM_TIMEOUT=10,
        LLM_MAX_RETRIES=0,
        AGENT_MODE="off",
        CHATBOT_MAX_MESSAGES_PER_SESSION=100,
    ))

    # Case 1: OpenAI returns HTTP 404 model_not_found, Gemini returns structured items with topic_complete=True.
    # Backend must persist valid field, ignore topic_complete=True (DOB & gender missing), and stay on student_details.
    session1 = _FakeSession()
    db1 = _FakeDB(session1)
    calls1: list[str | None] = []

    def fake_get_llm_fallback(provider=None):
        calls1.append(provider)
        if provider == "openai":
            err = type("NotFoundError", (Exception,), {"status_code": 404})("model not found")
            return _FakeChatModel(err)
        return _FakeChatModel(
            ChatbotExtraction(
                message="Got it! Section complete.",
                extracted_fields=[
                    ExtractedFieldItem(field="student_full_name", value="Aarav Sharma"),
                ],
                topic_complete=True,
            )
        )

    monkeypatch.setattr(chatbot_service, "_get_langchain_llm", fake_get_llm_fallback)
    app1 = FastAPI()
    app1.include_router(chatbot_router.router, prefix="/api/v1")
    app1.dependency_overrides[get_db] = lambda: db1
    app1.dependency_overrides[get_current_parent] = lambda: {"sub": str(session1.parent_id), "role": "parent"}

    async def _send(app, sid, msg):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/v1/chatbot/respond", json={"session_id": str(sid), "message": msg})

    resp1 = asyncio.run(_send(app1, session1.id, "My child's name is Aarav Sharma"))
    assert resp1.status_code == 200
    assert calls1 == ["openai", "google"]
    assert session1.application_data.get("student_full_name") == "Aarav Sharma"
    assert session1.current_topic == "student_details"

    # Case 2: OpenAI succeeds directly with an invalid future DOB and topic_complete=True.
    # Backend validation must reject the DOB and keep topic on student_details.
    session2 = _FakeSession()
    session2.application_data = {"student_full_name": "Aarav Sharma"}
    db2 = _FakeDB(session2)
    calls2: list[str | None] = []

    def fake_get_llm_openai(provider=None):
        calls2.append(provider)
        return _FakeChatModel(
            ChatbotExtraction(
                message="Saved DOB! Moving on.",
                extracted_fields=[
                    ExtractedFieldItem(field="date_of_birth", value="2035-12-25"),
                ],
                topic_complete=True,
            )
        )

    monkeypatch.setattr(chatbot_service, "_get_langchain_llm", fake_get_llm_openai)
    app2 = FastAPI()
    app2.include_router(chatbot_router.router, prefix="/api/v1")
    app2.dependency_overrides[get_db] = lambda: db2
    app2.dependency_overrides[get_current_parent] = lambda: {"sub": str(session2.parent_id), "role": "parent"}

    resp2 = asyncio.run(_send(app2, session2.id, "His date of birth is 25/12/2035"))
    assert resp2.status_code == 200
    assert calls2 == ["openai"]
    assert "date_of_birth" not in session2.application_data
    assert session2.current_topic == "student_details"


def test_failed_and_empty_model_runs_report_generation_success_false():
    failed_run = {
        "id": "run-fail",
        "name": "ChatOpenAI",
        "run_type": "llm",
        "error": "TimeoutError: sensitive detail",
        "outputs": {
            "generations": [[{"text": "partial", "message": {"content": "partial"}}]],
        },
    }
    empty_run = {
        "id": "run-empty",
        "name": "ChatOpenAI",
        "run_type": "llm",
        "outputs": {
            "generations": [[{"text": "", "message": {"content": ""}}]],
        },
    }
    safe_failed, safe_empty = _privacy_filter_run_operations([failed_run, empty_run])
    assert safe_failed["outputs"]["generations"][0][0]["generation_success"] is False
    assert safe_empty["outputs"]["generations"][0][0]["generation_success"] is False


def test_wire_level_fake_langsmith_server_no_double_tokens_and_tool_call_generation_success(monkeypatch):
    import gzip
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from app.services import chatbot_observability

    captured_posts: list[dict] = []
    captured_patches: list[dict] = []
    lock = threading.Lock()

    class FakeLangSmithHandler(BaseHTTPRequestHandler):
        def _read_json(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            body = json.dumps({
                "version": "0.1.0",
                "batch_ingest_config": {
                    "use_multipart_endpoint": False,
                    "size_limit": 100,
                    "size_limit_bytes": 20971520,
                    "scale_up_nthreads_limit": 4,
                    "scale_up_qsize_trigger": 1000,
                    "scale_down_nempty_trigger": 4,
                },
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            payload = self._read_json()
            with lock:
                if self.path.endswith("/runs/batch"):
                    captured_posts.extend(payload.get("post") or [])
                    captured_patches.extend(payload.get("patch") or [])
                elif self.path.endswith("/runs"):
                    captured_posts.append(payload)
            resp = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(resp)

        def do_PATCH(self):
            payload = self._read_json()
            with lock:
                captured_patches.append(payload)
            resp = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, *_args):
            pass

    class _FakeServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    server = _FakeServer(("127.0.0.1", 0), FakeLangSmithHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setattr(chatbot_observability, "_CLIENT_CACHE", None)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("APP_ENV", "dev")

    tool_msg = AIMessage(
        content="",
        tool_calls=[{
            "name": "propose_fields",
            "args": {"fields": {"student_full_name": "Example Student"}},
            "id": "call_wire_1",
        }],
        usage_metadata={"input_tokens": 11, "output_tokens": 6, "total_tokens": 17},
        response_metadata={"model_name": "gpt-4o-mini"},
    )
    fake_model = GenericFakeChatModel(messages=iter([tool_msg]))

    class SuccessService:
        async def _process_response(self, _sid, _pid, message):
            fake_model.invoke([HumanMessage(content=message)])
            chatbot_observability.record_chatbot_execution(
                final_provider="openai",
                execution_status="success",
                provider_failures=[],
                fallback_depth=0,
            )
            return {"current_topic": "student_details", "message": "ok"}

    class FailingService:
        async def _process_response(self, _sid, _pid, message):
            with chatbot_observability._safe_tracing_context():
                from langsmith import traceable

                @traceable(name="FakeListChatModel", run_type="llm")
                def failing_llm():
                    raise RuntimeError("Example Student sensitive failure")

                failing_llm()
            return {"current_topic": "student_details", "message": "err"}

    try:
        asyncio.run(
            chatbot_observability.run_parent_chatbot_request(
                SuccessService(),
                "11111111-2222-3333-4444-555555555555",
                "parent-1",
                "Example Student 15/03/2021",
            )
        )
        with pytest.raises(RuntimeError):
            asyncio.run(
                chatbot_observability.run_parent_chatbot_request(
                    FailingService(),
                    "11111111-2222-3333-4444-555555555555",
                    "parent-1",
                    "Example Student 15/03/2021",
                )
            )
        client = chatbot_observability._langsmith_client()
        assert client is not None
        client.flush(timeout=10.0)
        if client.tracing_queue is not None:
            assert client.tracing_queue.unfinished_tasks == 0, "LangSmith tracing queue did not drain within 10s"
    finally:
        chatbot_observability._CLIENT_CACHE = None
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
    assert not thread.is_alive(), "Fake LangSmith HTTP server thread did not shut down within 5s"

    all_records = captured_posts + captured_patches
    assert all_records, "Expected wire-level HTTP records from LangSmith client"
    assert "Example Student" not in repr(all_records)

    root_records = [
        r for r in all_records
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert len(root_records) == 2
    for root in root_records:
        root_meta = (root.get("extra") or {}).get("metadata") or {}
        assert isinstance(root_meta.get("latency_ms"), (int, float))
        for token_key in ("token_usage", "input_tokens", "output_tokens", "total_tokens"):
            assert token_key not in root_meta

    llm_completed = [
        r for r in all_records
        if r.get("run_type") == "llm" and r.get("end_time") is not None
    ]
    success_llm = [r for r in llm_completed if not r.get("error")]
    failed_llm = [r for r in llm_completed if r.get("error")]
    assert len(success_llm) == 1
    assert len(failed_llm) == 1

    gen = success_llm[0]["outputs"]["generations"][0][0]
    assert gen["token_usage"] == {"input_tokens": 11, "output_tokens": 6, "total_tokens": 17}
    assert gen["tool_call_count"] == 1
    assert isinstance(gen["tool_call_count"], int)
    assert gen["output_present"] is True
    assert gen["generation_success"] is True

    # Failing LLM run must report generation_success=False even after privacy filter.
    failed_sanitized = chatbot_observability._privacy_filter_run_operations([
        {
            "id": failed_llm[0]["id"],
            "name": "FakeListChatModel",
            "run_type": "llm",
            "error": failed_llm[0]["error"],
            "outputs": {
                "generations": [[{
                    "text": "",
                    "message": {
                        "content": "",
                        "tool_calls": [{"name": "propose_fields", "args": {}, "id": "c1"}],
                    },
                }]],
            },
        }
    ])[0]
    assert failed_sanitized["outputs"]["generations"][0][0]["generation_success"] is False

    # Token totals across all captured records in the successful trace are not doubled.
    success_trace_id = success_llm[0]["trace_id"]
    trace_records = [r for r in all_records if r.get("trace_id") == success_trace_id and r.get("end_time") is not None]
    total_tokens_across_trace = 0
    for rec in trace_records:
        meta = (rec.get("extra") or {}).get("metadata") or {}
        if "total_tokens" in meta:
            total_tokens_across_trace += meta["total_tokens"]
        gens = (rec.get("outputs") or {}).get("generations") or []
        for group in gens:
            for item in (group if isinstance(group, list) else [group]):
                total_tokens_across_trace += (item.get("token_usage") or {}).get("total_tokens", 0)
    assert total_tokens_across_trace == 17


def test_non_chat_entrypoints_set_operation_and_not_applicable_topic(monkeypatch):
    from app.services import chatbot_observability

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")

    async def fake_list():
        return [{"session_id": "s1"}]

    async def fake_search():
        return {"schools": [], "total": 0}

    asyncio.run(chatbot_observability.trace_parent_chatbot_operation("chatbot.sessions.list", fake_list))
    asyncio.run(chatbot_observability.trace_parent_chatbot_operation("chatbot.search_schools", fake_search))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert len(completed_roots) == 2
    assert completed_roots[0]["outputs"]["operation"] == "chatbot.sessions.list"
    assert completed_roots[0]["outputs"]["current_topic"] == "not_applicable"
    assert completed_roots[1]["outputs"]["operation"] == "chatbot.search_schools"
    assert completed_roots[1]["outputs"]["current_topic"] == "not_applicable"


def test_fallback_tags_reflect_final_provider_and_survive_filter(monkeypatch):
    from app.services import chatbot_observability

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")

    async def run_with(provider, depth):
        async def op():
            chatbot_observability.record_chatbot_execution(
                final_provider=provider,
                execution_status="success",
                provider_failures=[],
                fallback_depth=depth,
            )
            return {"current_topic": "student_details"}

        return await chatbot_observability.trace_parent_chatbot_operation("chatbot.respond", op)

    async def run_deterministic():
        async def op():
            return {"current_topic": "student_details"}

        return await chatbot_observability.trace_parent_chatbot_operation("chatbot.start", op)

    asyncio.run(run_with("openai", 0))
    asyncio.run(run_with("google", 1))
    asyncio.run(run_with("fallback", 2))
    asyncio.run(run_deterministic())
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert [set(r.get("tags") or []) for r in completed_roots] == [
        {"env:dev", "agent_mode:off", "provider:openai", "turn:llm", "fallback:none"},
        {"env:dev", "agent_mode:off", "provider:google", "turn:llm", "fallback:used"},
        {"env:dev", "agent_mode:off", "provider:rule_based", "turn:llm", "fallback:used"},
        {"env:dev", "agent_mode:off", "provider:none", "turn:deterministic", "fallback:none"},
    ]
    assert [
        (r["outputs"]["turn_type"], r["outputs"]["final_provider"])
        for r in completed_roots
    ] == [
        ("llm", "openai"),
        ("llm", "google"),
        ("llm", "fallback"),
        ("deterministic", "none"),
    ]


def test_root_metadata_model_uses_answering_provider_or_none(monkeypatch):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from app.services import chatbot_observability

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AGENT_MODE", "off")
    monkeypatch.setattr(
        chatbot_observability,
        "get_settings",
        lambda: SimpleNamespace(
            LANGSMITH_TRACING=True,
            LANGSMITH_API_KEY="synthetic-langsmith-key",
            LANGSMITH_PROJECT="VedaAcademy-Parent-Chatbot",
            LLM_MODEL="gpt-4o-mini",
            LLM_FALLBACK_MODEL="gemini-2.5-flash",
            OPENAI_API_KEY="synthetic-openai-key",
            GOOGLE_API_KEY="synthetic-google-key",
            AGENT_MODE="off",
        ),
    )

    snapshot_msg = AIMessage(
        content="What is your child's date of birth?",
        response_metadata={"model_name": "gpt-4o-mini-2024-07-18"},
    )
    fake_openai = GenericFakeChatModel(messages=iter([snapshot_msg]))

    async def op_openai():
        fake_openai.invoke([HumanMessage(content="Example Student")])
        chatbot_observability.record_chatbot_execution(
            final_provider="openai",
            execution_status="success",
            provider_failures=[],
            fallback_depth=0,
        )
        return {"current_topic": "student_details"}

    async def op_google():
        chatbot_observability.record_chatbot_execution(
            final_provider="google",
            execution_status="success",
            provider_failures=[{"provider": "openai", "category": "timeout"}],
            fallback_depth=1,
        )
        return {"current_topic": "student_details"}

    async def op_fallback():
        chatbot_observability.record_chatbot_execution(
            final_provider="fallback",
            execution_status="success",
            provider_failures=[
                {"provider": "openai", "category": "timeout"},
                {"provider": "google", "category": "network"},
            ],
            fallback_depth=2,
            fallback_reason="all_ai_providers_failed",
        )
        return {"current_topic": "student_details"}

    async def op_deterministic():
        return {"session_id": "s1", "current_topic": "welcome"}

    asyncio.run(chatbot_observability.trace_parent_chatbot_operation("chatbot.respond", op_openai))
    asyncio.run(chatbot_observability.trace_parent_chatbot_operation("chatbot.respond", op_google))
    asyncio.run(chatbot_observability.trace_parent_chatbot_operation("chatbot.respond", op_fallback))
    asyncio.run(chatbot_observability.trace_parent_chatbot_operation("chatbot.start", op_deterministic))
    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert [
        ((r.get("extra") or {}).get("metadata") or {}).get("model")
        for r in completed_roots
    ] == ["gpt-4o-mini", "gemini-2.5-flash", "rule-based", "none"]

    assert _redact_mapping({"model": "none"})["model"] == "none"
    assert _redact_mapping({"model": "Example Student private-model"})["model"] == "unknown"


def test_progress_tags_cover_saved_advanced_none_and_command_turns(monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4
    from app.services import chatbot_observability, chatbot_service

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AGENT_MODE", "off")
    monkeypatch.setattr(
        chatbot_service,
        "settings",
        SimpleNamespace(
            OPENAI_API_KEY="synthetic-openai-key",
            GOOGLE_API_KEY="synthetic-google-key",
            LLM_MODEL="gpt-4o-mini",
            LLM_FALLBACK_MODEL="gemini-2.5-flash",
            LLM_TIMEOUT=5,
            LLM_MAX_RETRIES=0,
            AGENT_MODE="off",
            CHATBOT_MAX_MESSAGES_PER_SESSION=100,
        ),
    )

    class _FakeSession:
        def __init__(self, topic: str = "student_details", app_data: dict | None = None):
            self.id = uuid4()
            self.parent_id = uuid4()
            self.child_id = None
            self.status = "active"
            self.current_topic = topic
            self.application_data = dict(app_data or {})
            self.conversation_history = []
            self.created_at = datetime.now(timezone.utc)
            self.updated_at = datetime.now(timezone.utc)

    class _FakeDB:
        def __init__(self, session):
            self.session = session

        async def scalar(self, _stmt):
            return self.session

        async def flush(self):
            return None

    async def fake_call_langchain(messages, provider=None):
        user_msg = messages[-1]["content"]
        if "Canary Student" in user_msg:
            return {
                "message": "What is your child's date of birth?",
                "extracted_fields": {"student_full_name": "Canary Student"},
                "topic_complete": False,
            }
        return {
            "message": "Could you share your child's full name?",
            "extracted_fields": {},
            "topic_complete": False,
        }

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    # 1. saved: field changed
    s_saved = _FakeSession()
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(s_saved)).process_response(
            s_saved.id, s_saved.parent_id, "My child is Canary Student"
        )
    )
    # 2. advanced: topic changed without changing any field
    s_adv = _FakeSession(
        topic="student_details",
        app_data={
            "student_full_name": "Canary Student",
            "date_of_birth": "2016-05-14",
            "gender": "Female",
            "nationality": "Indian",
        },
    )
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(s_adv)).process_response(
            s_adv.id, s_adv.parent_id, "skip"
        )
    )
    # 3. none: stalled non-command turn
    s_none = _FakeSession()
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(s_none)).process_response(
            s_none.id, s_none.parent_id, "Hello"
        )
    )
    # 4. command turn with no field/topic change -> no progress:* tag
    s_cmd = _FakeSession()
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(s_cmd)).process_response(
            s_cmd.id, s_cmd.parent_id, "__application_submitted__"
        )
    )
    s_empty = _FakeSession()
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(s_empty)).process_response(
            s_empty.id, s_empty.parent_id, ""
        )
    )

    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert len(completed_roots) == 5
    assert "progress:saved" in (completed_roots[0].get("tags") or [])
    assert "progress:advanced" in (completed_roots[1].get("tags") or [])
    assert "progress:none" in (completed_roots[2].get("tags") or [])
    assert not any(t.startswith("progress:") for t in (completed_roots[3].get("tags") or []))
    assert not any(t.startswith("progress:") for t in (completed_roots[4].get("tags") or []))

    filtered = _privacy_filter_run_operations([{
        "id": "r-progress",
        "name": "parent_chatbot_request",
        "run_type": "chain",
        "tags": ["progress:saved", "progress:advanced", "progress:none", "progress:bogus"],
    }])
    assert filtered[0]["tags"] == ["progress:saved", "progress:advanced", "progress:none"]


def test_deterministic_and_llm_turns_report_final_provider_and_fallback_none(monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4
    from app.services import chatbot_observability, chatbot_service

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AGENT_MODE", "off")
    monkeypatch.setattr(
        chatbot_service,
        "settings",
        SimpleNamespace(
            OPENAI_API_KEY="synthetic-openai-key",
            GOOGLE_API_KEY="",
            LLM_MODEL="gpt-4o-mini",
            LLM_FALLBACK_MODEL="gemini-2.5-flash",
            LLM_TIMEOUT=5,
            LLM_MAX_RETRIES=0,
            AGENT_MODE="off",
            CHATBOT_MAX_MESSAGES_PER_SESSION=100,
        ),
    )

    class _FakeSession:
        def __init__(self, topic: str = "student_details", app_data: dict | None = None):
            self.id = uuid4()
            self.parent_id = uuid4()
            self.child_id = None
            self.status = "active"
            self.current_topic = topic
            self.application_data = dict(app_data or {})
            self.conversation_history = []
            self.created_at = datetime.now(timezone.utc)
            self.updated_at = datetime.now(timezone.utc)

    class _FakeDB:
        def __init__(self, session):
            self.session = session

        async def scalar(self, _stmt):
            return self.session

        async def flush(self):
            return None

    async def fake_call_langchain(messages, provider=None):
        return {
            "message": "What is your child's date of birth?",
            "extracted_fields": {"student_full_name": "Canary Student"},
            "topic_complete": False,
        }

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_call_langchain)

    det_session = _FakeSession(
        topic="student_details",
        app_data={
            "student_full_name": "Canary Student",
            "date_of_birth": "2016-05-14",
            "gender": "Female",
        },
    )
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(det_session)).process_response(
            det_session.id, det_session.parent_id, "skip"
        )
    )

    llm_session = _FakeSession(topic="student_details")
    asyncio.run(
        chatbot_service.ChatbotService(_FakeDB(llm_session)).process_response(
            llm_session.id, llm_session.parent_id, "My child is Canary Student"
        )
    )

    client = chatbot_observability._langsmith_client()
    if client is not None:
        client.flush()

    completed_roots = [
        r for r in captured_runs
        if r.get("name") == "parent_chatbot_request" and r.get("end_time") is not None
    ]
    assert len(completed_roots) == 2

    det_root, llm_root = completed_roots
    assert det_root["outputs"]["final_provider"] == "none"
    assert det_root["outputs"]["turn_type"] == "deterministic"
    assert {"provider:none", "turn:deterministic", "fallback:none"}.issubset(set(det_root.get("tags") or []))

    assert llm_root["outputs"]["final_provider"] == "openai"
    assert llm_root["outputs"]["turn_type"] == "llm"
    assert {"provider:openai", "turn:llm", "fallback:none"}.issubset(set(llm_root.get("tags") or []))


def test_langsmith_redact_traces_flag_controls_raw_debug_visibility(monkeypatch):
    from app.agent import guardrails
    from app.config import Settings
    from app.services import chatbot_observability

    # Default is strictly redacted.
    assert Settings().LANGSMITH_REDACT_TRACES is True

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")
    monkeypatch.setenv("APP_ENV", "dev")

    canary_name = "Arjun Kumar"
    canary_dob = "2016-05-14"
    canary_phone = "9876543210"
    canary_msg = f"My child is {canary_name}, DOB {canary_dob}, phone {canary_phone}"

    class _Service:
        async def _process_response(self, *_args):
            chatbot_observability.trace_validated_merge(
                lambda cur, cand, **_kw: ({**cur, **cand}, {}),
                {},
                {"student_full_name": canary_name, "date_of_birth": canary_dob},
            )
            chatbot_observability.trace_state_transition("welcome", "student_details")
            return {"current_topic": "student_details", "message": f"Saved {canary_name}"}

    # 1) Opt-in unredacted local debug mode: raw message, field values, and transitions are visible.
    monkeypatch.setenv("LANGSMITH_REDACT_TRACES", "false")
    assert chatbot_observability.should_redact_traces() is False
    assert guardrails.redact_trace_payload({"student_full_name": canary_name}) == {
        "student_full_name": canary_name
    }
    assert guardrails.redact_metadata({"student_full_name": canary_name}) == {
        "student_full_name": canary_name
    }

    asyncio.run(run_parent_chatbot_request(_Service(), "sess-1", "parent-1", canary_msg))
    unredacted_client = chatbot_observability._langsmith_client()
    assert unredacted_client is not None
    unredacted_client.flush()

    unredacted_text = repr(captured_runs)
    assert canary_name in unredacted_text
    assert canary_dob in unredacted_text
    assert canary_phone in unredacted_text
    assert "welcome->student_details" in unredacted_text

    # 2) Toggling back to True (without manually clearing _CLIENT_CACHE) restores full redaction.
    captured_runs.clear()
    monkeypatch.setenv("LANGSMITH_REDACT_TRACES", "true")
    assert chatbot_observability.should_redact_traces() is True
    assert guardrails.redact_trace_payload({"student_full_name": canary_name}) == {
        "student_full_name": "[REDACTED]"
    }
    assert _redact_mapping({"student_full_name": canary_name}) == {
        "student_full_name": "[REDACTED]"
    }

    asyncio.run(run_parent_chatbot_request(_Service(), "sess-2", "parent-1", canary_msg))
    redacted_client = chatbot_observability._langsmith_client()
    assert redacted_client is not None
    assert redacted_client is not unredacted_client
    redacted_client.flush()

    redacted_text = repr(captured_runs)
    for sensitive in (canary_name, canary_dob, canary_phone):
        assert sensitive not in redacted_text
    assert "'from_topic': 'welcome'" in redacted_text
    assert "'to_topic': 'student_details'" in redacted_text


def test_prod_env_forces_langsmith_trace_redaction(monkeypatch):
    from app.agent import guardrails
    from app.config import Settings
    from app.services import chatbot_observability

    # Settings model validator forces redaction ON for prod/production, allows False in dev/local.
    assert Settings(APP_ENV="prod", LANGSMITH_REDACT_TRACES=False).LANGSMITH_REDACT_TRACES is True
    assert Settings(APP_ENV="production", LANGSMITH_REDACT_TRACES=False).LANGSMITH_REDACT_TRACES is True
    assert Settings(APP_ENV="dev", LANGSMITH_REDACT_TRACES=False).LANGSMITH_REDACT_TRACES is False
    assert Settings(APP_ENV="local", LANGSMITH_REDACT_TRACES=False).LANGSMITH_REDACT_TRACES is False

    # local env honors LANGSMITH_REDACT_TRACES=false.
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("LANGSMITH_REDACT_TRACES", "false")
    assert chatbot_observability.should_redact_traces() is False

    captured_runs = _install_offline_langsmith_client(monkeypatch)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_PROJECT", "VedaAcademy-Parent-Chatbot")

    canary_name = "Arjun Kumar"
    canary_dob = "2016-05-14"
    canary_phone = "9876543210"
    canary_msg = f"My child is {canary_name}, DOB {canary_dob}, phone {canary_phone}"

    class _Service:
        async def _process_response(self, *_args):
            chatbot_observability.trace_validated_merge(
                lambda cur, cand, **_kw: ({**cur, **cand}, {}),
                {},
                {"student_full_name": canary_name, "date_of_birth": canary_dob},
            )
            return {"current_topic": "student_details", "message": f"Saved {canary_name}"}

    env_cases = [
        ("prod", None),
        ("production", None),
        ("PROD", None),
        (None, "production"),
    ]
    for idx, (app_env, environment) in enumerate(env_cases):
        captured_runs.clear()
        monkeypatch.setenv("LANGSMITH_REDACT_TRACES", "false")
        if app_env is None:
            monkeypatch.delenv("APP_ENV", raising=False)
        else:
            monkeypatch.setenv("APP_ENV", app_env)
        if environment is None:
            monkeypatch.delenv("ENVIRONMENT", raising=False)
        else:
            monkeypatch.setenv("ENVIRONMENT", environment)

        assert chatbot_observability.should_redact_traces() is True
        assert guardrails.redact_trace_payload({"student_full_name": canary_name}) == {
            "student_full_name": "[REDACTED]"
        }
        assert _redact_mapping({"student_full_name": canary_name}) == {
            "student_full_name": "[REDACTED]"
        }
        assert guardrails.redact_metadata({"phone": canary_phone, "dob": canary_dob}) == {
            "phone": "[PHONE]",
            "dob": "[DATE]",
        }

        asyncio.run(run_parent_chatbot_request(_Service(), f"prod-sess-{idx}", "parent-1", canary_msg))
        client = chatbot_observability._langsmith_client()
        assert client is not None
        client.flush()

        text = repr(captured_runs)
        for sensitive in (canary_name, canary_dob, canary_phone):
            assert sensitive not in text, (app_env, environment, sensitive)






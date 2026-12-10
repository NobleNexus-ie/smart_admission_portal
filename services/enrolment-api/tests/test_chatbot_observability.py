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
        extraction_output = observability._candidate_extraction_trace_output(
            {"extracted_fields": {"student_full_name": "Example Student"}},
        )
    finally:
        observability._CURRENT_REQUEST_EXECUTION.reset(token)

    safe = _redact_mapping(output)
    assert safe["final_provider"] == "google"
    assert safe["execution_status"] == "success"
    assert safe["fallback_depth"] == 1
    assert safe["provider_failures"] == [{"provider": "openai", "failure_category": "timeout"}]
    assert _redact_mapping(extraction_output)["provider"] == "google"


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
    """Record the real _call_llm dispatch without depending on LangSmith I/O."""
    from app.services import chatbot_service

    stages = []

    async def provider_attempt(provider, model, call, messages):
        stage = "gemini_attempt" if provider == "google" else "openai_attempt"
        stages.append({"name": stage, "provider": provider, "model": model, "status": "started"})
        try:
            result = await call(messages)
        except Exception as exc:
            from app.services.chatbot_service import _provider_failure_category
            stages[-1].update(status="error", failure_category=_provider_failure_category(exc))
            raise
        stages[-1].update(status="success")
        return result

    def error_trace(error_type, *, provider=None, model=None, fallback_reason=None):
        stages.append({
            "name": "provider_attempt_failure", "provider": provider,
            "model": model, "status": "error", "failure_category": error_type,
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

    monkeypatch.setattr(chatbot_service, "trace_provider_attempt", provider_attempt)
    monkeypatch.setattr(chatbot_service, "trace_execution_error", error_trace)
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

    async def fake_langchain(_messages, _provider=None):
        return {"message": prompt, "extracted_fields": {"student_full_name": "Example Student"}}

    monkeypatch.setattr(chatbot_service, "_call_langchain", fake_langchain)

    result = asyncio.run(chatbot_service._call_llm([{"role": "user", "content": prompt}]))

    names = [stage["name"] for stage in stages]
    assert result["message"] == prompt
    assert names == ["openai_attempt"]
    assert stages[0]["status"] == "success"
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

    monkeypatch.setattr(chatbot_service, "_call_langchain", failed_openai)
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

    names = [stage["name"] for stage in stages]
    assert calls == ["openai", "gemini"]
    assert result["message"] == "Gemini response"
    assert names == ["openai_attempt", "provider_attempt_failure", "gemini_attempt"]
    assert stages[0]["status"] == "error"
    assert stages[0]["failure_category"] == "timeout"
    assert stages[1]["fallback_reason"] == "openai_failed_try_gemini_attempt"
    assert stages[2]["status"] == "success"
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

    names = [stage["name"] for stage in stages]
    assert calls == ["openai", "google"]
    assert names == [
        "openai_attempt", "provider_attempt_failure", "gemini_attempt",
        "provider_attempt_failure", "rule_based_fallback",
    ]
    assert [stage["failure_category"] for stage in stages if stage["name"] == "provider_attempt_failure"] == [
        "timeout", "unexpected",
    ]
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
    assert [stage["name"] for stage in stages] == [
        "openai_attempt", "provider_attempt_failure", "gemini_attempt",
    ]
    assert stages[1]["failure_category"] == "configuration"
    assert stages[2]["provider"] == "google"
    assert stages[2]["model"] == "gemini-2.5-flash"
    assert stages[2]["status"] == "success"


@pytest.mark.parametrize("exception, expected", [
    (type("ProviderConfigurationError", (RuntimeError,), {})("private detail"), "configuration"),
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

    async def fail_both(_messages, _provider=None):
        raise exception_type("synthetic failure detail")

    monkeypatch.setattr(chatbot_service, "_call_langchain", fail_both)
    result = asyncio.run(chatbot_service._call_llm([
        {"role": "system", "content": "CURRENT TOPIC: student_details"},
        {"role": "user", "content": "hello"},
    ]))

    failures = [stage for stage in stages if stage["name"] == "provider_attempt_failure"]
    assert [failure["failure_category"] for failure in failures] == [expected, expected]
    assert [stage["name"] for stage in stages].count("openai_attempt") == 1
    assert [stage["name"] for stage in stages].count("gemini_attempt") == 1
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


"""Unit tests for LangSmith prompt_registry caching, fallbacks, and runtime wiring."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import config as app_config
from app.services import prompt_registry


@pytest.fixture(autouse=True)
def _isolate_prompt_registry(monkeypatch):
    """Clear prompt cache/client and prevent developer .env values from leaking in."""
    prompt_registry.clear_prompt_cache()
    monkeypatch.delenv("LANGSMITH_READ_API_KEY", raising=False)
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGSMITH_ENDPOINT", raising=False)
    real_settings = app_config.get_settings()
    fake_settings = real_settings.model_copy(
        update={
            "LANGSMITH_READ_API_KEY": "",
            "LANGSMITH_API_KEY": "",
            "LANGSMITH_ENDPOINT": "",
            "OPENAI_API_KEY": "",
            "GOOGLE_API_KEY": "",
            "LLM_MODEL": "gpt-4o-mini",
            "LLM_FALLBACK_MODEL": "gemini-2.5-flash",
            "LLM_TIMEOUT": 5,
        }
    )
    monkeypatch.setattr(app_config, "get_settings", lambda: fake_settings)
    yield fake_settings
    prompt_registry.clear_prompt_cache()


def _prompt_with_template(text: str) -> SimpleNamespace:
    return SimpleNamespace(messages=[SimpleNamespace(prompt=SimpleNamespace(template=text))])


def _install_fake_client(monkeypatch, pull_side_effect_or_return):
    """Replace prompt_registry.Client with a fake tracking init kwargs and pull_prompt calls."""
    init_calls: list[dict] = []
    pull_calls: list[str] = []

    class _FakeClient:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)

        def pull_prompt(self, ref: str):
            pull_calls.append(ref)
            if callable(pull_side_effect_or_return):
                return pull_side_effect_or_return(ref)
            return pull_side_effect_or_return

    monkeypatch.setattr(prompt_registry, "Client", _FakeClient)
    return init_calls, pull_calls


def test_cache_hit_within_300s(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [1000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])
    _, pull_calls = _install_fake_client(
        monkeypatch, lambda _ref: _prompt_with_template("Remote prompt v1")
    )

    first = prompt_registry.get_prompt_text("my-prompt", "fallback")
    now[0] = 1299.9
    second = prompt_registry.get_prompt_text("my-prompt", "fallback")

    assert first == "Remote prompt v1"
    assert second == "Remote prompt v1"
    assert pull_calls == ["my-prompt:production"]


def test_cache_expiry_after_300s(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [1000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])
    responses = iter([
        _prompt_with_template("Remote prompt v1"),
        _prompt_with_template("Remote prompt v2"),
    ])
    _, pull_calls = _install_fake_client(monkeypatch, lambda _ref: next(responses))

    first = prompt_registry.get_prompt_text("my-prompt", "fallback")
    now[0] = 1300.0
    second = prompt_registry.get_prompt_text("my-prompt", "fallback")

    assert first == "Remote prompt v1"
    assert second == "Remote prompt v2"
    assert pull_calls == ["my-prompt:production", "my-prompt:production"]


def test_clear_prompt_cache_forces_refetch(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [1000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])
    responses = iter([
        _prompt_with_template("Prompt A"),
        _prompt_with_template("Prompt B"),
    ])
    _, pull_calls = _install_fake_client(monkeypatch, lambda _ref: next(responses))

    assert prompt_registry.get_prompt_text("my-prompt", "fallback") == "Prompt A"
    prompt_registry.clear_prompt_cache()
    now[0] = 1005.0
    assert prompt_registry.get_prompt_text("my-prompt", "fallback") == "Prompt B"
    assert pull_calls == ["my-prompt:production", "my-prompt:production"]


def test_cache_keys_separate_by_name_and_tag(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    _, pull_calls = _install_fake_client(
        monkeypatch, lambda ref: _prompt_with_template(f"text for {ref}")
    )

    assert prompt_registry.get_prompt_text("p1", "fb", tag="production") == "text for p1:production"
    assert prompt_registry.get_prompt_text("p1", "fb", tag="staging") == "text for p1:staging"
    assert prompt_registry.get_prompt_text("p2", "fb", tag="production") == "text for p2:production"
    assert pull_calls == ["p1:production", "p1:staging", "p2:production"]


def test_fallback_when_langsmith_api_key_unset(monkeypatch):
    client_ctor = MagicMock(side_effect=AssertionError("Client should not be initialized"))
    monkeypatch.setattr(prompt_registry, "Client", client_ctor)

    result = prompt_registry.get_prompt_text("my-prompt", "local-fallback")

    assert result == "local-fallback"
    client_ctor.assert_not_called()


def test_settings_precedence_and_env_fallback(monkeypatch, _isolate_prompt_registry):
    monkeypatch.setenv("LANGSMITH_API_KEY", "env-key")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://env.example.com")
    _isolate_prompt_registry.LANGSMITH_API_KEY = "settings-key"
    _isolate_prompt_registry.LANGSMITH_ENDPOINT = "https://settings.example.com"
    init_calls, _ = _install_fake_client(
        monkeypatch, lambda _ref: _prompt_with_template("from settings")
    )

    assert prompt_registry.get_prompt_text("cfg-prompt", "fb") == "from settings"
    assert init_calls == [
        {"api_key": "settings-key", "api_url": "https://settings.example.com"}
    ]

    # When empty in settings, fall back to os.getenv for each value independently.
    prompt_registry.clear_prompt_cache()
    _isolate_prompt_registry.LANGSMITH_API_KEY = ""
    _isolate_prompt_registry.LANGSMITH_ENDPOINT = ""
    init_calls_env, _ = _install_fake_client(
        monkeypatch, lambda _ref: _prompt_with_template("from env")
    )

    assert prompt_registry.get_prompt_text("cfg-prompt", "fb") == "from env"
    assert init_calls_env == [
        {"api_key": "env-key", "api_url": "https://env.example.com"}
    ]


def test_fallback_on_pull_prompt_exception(monkeypatch, caplog, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"

    def _boom(_ref: str):
        raise RuntimeError("network timeout")

    _install_fake_client(monkeypatch, _boom)

    with caplog.at_level(logging.WARNING, logger=prompt_registry.__name__):
        result = prompt_registry.get_prompt_text("broken-prompt", "local-fallback")

    assert result == "local-fallback"
    assert any("broken-prompt:production" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    "bad_response",
    [
        None,
        SimpleNamespace(messages=[]),
        _prompt_with_template("   "),
        SimpleNamespace(messages=[{"content": ""}]),
        SimpleNamespace(unrelated="value"),
    ],
)
def test_fallback_on_empty_or_invalid_response(
    monkeypatch, caplog, _isolate_prompt_registry, bad_response
):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    _install_fake_client(monkeypatch, lambda _ref: bad_response)

    with caplog.at_level(logging.WARNING, logger=prompt_registry.__name__):
        result = prompt_registry.get_prompt_text("empty-prompt", "local-fallback")

    assert result == "local-fallback"
    assert any("empty content" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_prompt_with_template("from prompt.template"), "from prompt.template"),
        (SimpleNamespace(messages=[SimpleNamespace(content="from msg.content")]), "from msg.content"),
        (SimpleNamespace(messages=[{"content": "from dict.content"}]), "from dict.content"),
        (SimpleNamespace(messages=[("system", "from tuple")]), "from tuple"),
        (SimpleNamespace(template="from top.template"), "from top.template"),
        (SimpleNamespace(content="from top.content"), "from top.content"),
    ],
)
def test_extract_system_text_shapes(payload, expected):
    assert prompt_registry._extract_system_text(payload) == expected


def test_agent_state_prompt_wiring(monkeypatch):
    from app.agent import agent as agent_mod
    from app.agent.tools import AgentContext

    calls: list[tuple[str, str]] = []

    def _fake_get_prompt(name: str, fallback: str, tag: str = "production") -> str:
        calls.append((name, fallback))
        return "REMOTE AGENT SYSTEM"

    monkeypatch.setattr(agent_mod, "get_prompt_text", _fake_get_prompt)
    ctx = AgentContext(
        fields={},
        topic="student_details",
        user_message="hi",
        selected_school_ids=[],
        saved_children=[],
    )
    middleware = agent_mod._state_prompt(ctx)
    captured: dict = {}

    def _handler(req):
        captured.update(req.overrides)
        return req

    class _Req:
        def __init__(self):
            self.system_prompt = ""
            self.system_message = None
            self.overrides = {}

        def override(self, **kwargs):
            self.overrides.update(kwargs)
            return self

    middleware.wrap_model_call(_Req(), _handler)
    prompt_text = captured.get("system_prompt")
    if not prompt_text and captured.get("system_message") is not None:
        prompt_text = captured["system_message"].content

    assert calls == [("vedaacademy-agent-system", agent_mod.SYSTEM_PROMPT)]
    assert isinstance(prompt_text, str)
    assert prompt_text.startswith("REMOTE AGENT SYSTEM\n\n")
    assert "CURRENT TOPIC: student_details" in prompt_text


def test_legacy_build_system_prompt_wiring(monkeypatch):
    from app.services import chatbot_service

    calls: list[tuple[str, str]] = []

    def _fake_get_prompt(name: str, fallback: str, tag: str = "production") -> str:
        calls.append((name, fallback))
        return "REMOTE LEGACY SYSTEM"

    monkeypatch.setattr(chatbot_service, "get_prompt_text", _fake_get_prompt)
    session = SimpleNamespace(
        current_topic="student_details",
        status="active",
        application_data={"_parent_context": {"name": "Priya"}},
        conversation_history=[],
    )
    result = chatbot_service._build_system_prompt(session)

    assert calls == [("vedaacademy-legacy-system", chatbot_service.SYSTEM_PROMPT)]
    assert result.startswith("REMOTE LEGACY SYSTEM\n\n")
    assert chatbot_service.TOPIC_PROMPTS["student_details"] in result
    assert "Parent name: Priya" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "expected_name", "expected_fallback_key"),
    [
        ("info_request", "vedaacademy-staff-improve-info", "info_request"),
        ("rejection", "vedaacademy-staff-improve-rejection", "rejection"),
        ("general", "vedaacademy-staff-improve-general", "general"),
        ("unknown_ctx", "vedaacademy-staff-improve-general", "general"),
    ],
)
async def test_ai_assist_improve_text_wiring(
    monkeypatch, context, expected_name, expected_fallback_key
):
    from app.routers import ai_assist

    calls: list[tuple[str, str]] = []

    def _fake_get_prompt(name: str, fallback: str, tag: str = "production") -> str:
        calls.append((name, fallback))
        return fallback

    monkeypatch.setattr(ai_assist, "get_prompt_text", _fake_get_prompt)
    req = ai_assist.ImproveTextRequest(text="please send birth certificate", context=context)
    resp = await ai_assist.improve_text(req, db=None, staff={})

    assert calls == [(expected_name, ai_assist.IMPROVE_PROMPTS[expected_fallback_key])]
    assert resp.used_ai is False
    assert resp.improved_text


def test_failure_cooldown_skips_retry_within_60s(monkeypatch, caplog, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [2000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])

    def _boom(ref: str):
        raise RuntimeError(f"boom for {ref}")

    _, pull_calls = _install_fake_client(monkeypatch, _boom)

    with caplog.at_level(logging.WARNING, logger=prompt_registry.__name__):
        first = prompt_registry.get_prompt_text("flaky-prompt", "local-fallback")
        now[0] = 2059.9
        second = prompt_registry.get_prompt_text("flaky-prompt", "local-fallback")

    assert first == "local-fallback"
    assert second == "local-fallback"
    assert pull_calls == ["flaky-prompt:production"]
    warning_records = [r for r in caplog.records if "flaky-prompt:production" in r.message]
    assert len(warning_records) == 1


def test_empty_response_triggers_failure_cooldown(monkeypatch, caplog, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [2000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])
    _, pull_calls = _install_fake_client(monkeypatch, lambda _ref: SimpleNamespace(messages=[]))

    with caplog.at_level(logging.WARNING, logger=prompt_registry.__name__):
        first = prompt_registry.get_prompt_text("empty-cooldown", "local-fallback")
        now[0] = 2030.0
        second = prompt_registry.get_prompt_text("empty-cooldown", "local-fallback")

    assert first == "local-fallback"
    assert second == "local-fallback"
    assert pull_calls == ["empty-cooldown:production"]
    warning_records = [r for r in caplog.records if "empty content" in r.message]
    assert len(warning_records) == 1


def test_failure_cooldown_expires_and_recovers(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [3000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])
    responses = iter([
        RuntimeError("transient outage"),
        _prompt_with_template("Recovered prompt"),
    ])

    def _side_effect(_ref: str):
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return item

    _, pull_calls = _install_fake_client(monkeypatch, _side_effect)

    assert prompt_registry.get_prompt_text("recover-prompt", "fallback") == "fallback"
    assert ("recover-prompt", "production") in prompt_registry._FAILURE_CACHE

    now[0] = 3060.0
    recovered = prompt_registry.get_prompt_text("recover-prompt", "fallback")
    assert recovered == "Recovered prompt"
    assert ("recover-prompt", "production") not in prompt_registry._FAILURE_CACHE
    assert pull_calls == ["recover-prompt:production", "recover-prompt:production"]

    # Subsequent call within positive TTL should hit positive cache without retrying.
    now[0] = 3100.0
    assert prompt_registry.get_prompt_text("recover-prompt", "fallback") == "Recovered prompt"
    assert pull_calls == ["recover-prompt:production", "recover-prompt:production"]


def test_clear_prompt_cache_resets_failure_cooldown(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [4000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])
    responses = iter([
        RuntimeError("temporary error"),
        _prompt_with_template("Fresh prompt after clear"),
    ])

    def _side_effect(_ref: str):
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return item

    _, pull_calls = _install_fake_client(monkeypatch, _side_effect)

    assert prompt_registry.get_prompt_text("clear-me", "fallback") == "fallback"
    prompt_registry.clear_prompt_cache()
    assert prompt_registry._FAILURE_CACHE == {}

    now[0] = 4005.0
    assert prompt_registry.get_prompt_text("clear-me", "fallback") == "Fresh prompt after clear"
    assert pull_calls == ["clear-me:production", "clear-me:production"]


def test_failure_cooldown_isolated_by_name_and_tag(monkeypatch, _isolate_prompt_registry):
    _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"
    now = [5000.0]
    monkeypatch.setattr(prompt_registry.time, "monotonic", lambda: now[0])

    def _side_effect(ref: str):
        if ref == "p1:production":
            raise RuntimeError("prod unavailable")
        return _prompt_with_template(f"ok for {ref}")

    _, pull_calls = _install_fake_client(monkeypatch, _side_effect)

    assert prompt_registry.get_prompt_text("p1", "fb", tag="production") == "fb"
    now[0] = 5010.0
    assert prompt_registry.get_prompt_text("p1", "fb", tag="production") == "fb"
    assert prompt_registry.get_prompt_text("p1", "fb", tag="staging") == "ok for p1:staging"
    assert prompt_registry.get_prompt_text("p2", "fb", tag="production") == "ok for p2:production"
    assert pull_calls == ["p1:production", "p1:staging", "p2:production"]


def test_langsmith_read_api_key_field_and_precedence(monkeypatch, _isolate_prompt_registry):
    from app.services import chatbot_observability

    assert "LANGSMITH_READ_API_KEY" in app_config.Settings.model_fields
    assert app_config.Settings.model_fields["LANGSMITH_READ_API_KEY"].default == ""

    # Precedence: settings.LANGSMITH_READ_API_KEY > env LANGSMITH_READ_API_KEY
    # > settings.LANGSMITH_API_KEY > env LANGSMITH_API_KEY
    _isolate_prompt_registry.LANGSMITH_READ_API_KEY = "settings-read"
    monkeypatch.setenv("LANGSMITH_READ_API_KEY", "env-read")
    _isolate_prompt_registry.LANGSMITH_API_KEY = "settings-api"
    monkeypatch.setenv("LANGSMITH_API_KEY", "env-api")
    assert prompt_registry._resolve_langsmith_config()[0] == "settings-read"

    _isolate_prompt_registry.LANGSMITH_READ_API_KEY = ""
    assert prompt_registry._resolve_langsmith_config()[0] == "env-read"

    monkeypatch.delenv("LANGSMITH_READ_API_KEY", raising=False)
    assert prompt_registry._resolve_langsmith_config()[0] == "settings-api"

    _isolate_prompt_registry.LANGSMITH_API_KEY = ""
    assert prompt_registry._resolve_langsmith_config()[0] == "env-api"

    # Tracing config must strictly use LANGSMITH_API_KEY and ignore LANGSMITH_READ_API_KEY.
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.setenv("LANGSMITH_READ_API_KEY", "env-read-only")
    _isolate_prompt_registry.LANGSMITH_READ_API_KEY = "settings-read-only"
    _isolate_prompt_registry.LANGSMITH_API_KEY = ""
    monkeypatch.setattr(chatbot_observability, "get_settings", lambda: _isolate_prompt_registry)
    assert chatbot_observability._langsmith_env_config()[1] == ""


def test_uvicorn_logging_shows_prompt_registry_info_and_warning(
    monkeypatch, _isolate_prompt_registry
):
    import io
    import logging.config

    import uvicorn.config

    from app import main as app_main

    app_logger = logging.getLogger("app")
    root_logger = logging.getLogger()
    saved_app_level = app_logger.level
    saved_app_propagate = app_logger.propagate
    saved_app_handlers = list(app_logger.handlers)
    saved_root_level = root_logger.level
    saved_root_handlers = list(root_logger.handlers)

    try:
        app_logger.handlers.clear()
        app_logger.setLevel(logging.NOTSET)
        root_logger.handlers.clear()
        logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)

        app_main._configure_app_logging()
        handler_count_after_first = len(app_logger.handlers)
        app_main._configure_app_logging()
        assert len(app_logger.handlers) == handler_count_after_first == 1

        console_handler = app_logger.handlers[0]
        assert isinstance(console_handler, logging.StreamHandler)
        buf = io.StringIO()
        console_handler.setStream(buf)

        _isolate_prompt_registry.LANGSMITH_API_KEY = "ls-test-key"

        def _fake_pull(ref: str):
            if ref == "log-fail:production":
                raise RuntimeError("boom")
            return _prompt_with_template("Hello prompt!")

        _install_fake_client(monkeypatch, _fake_pull)

        assert prompt_registry.get_prompt_text("log-test", "fb") == "Hello prompt!"
        assert prompt_registry.get_prompt_text("log-fail", "fb") == "fb"

        output = buf.getvalue()
        assert "Pulled LangSmith prompt 'log-test' (tag='production', chars=13)." in output
        assert "Failed to pull LangSmith prompt 'log-fail:production'; using fallback" in output
    finally:
        app_logger.handlers[:] = saved_app_handlers
        app_logger.setLevel(saved_app_level)
        app_logger.propagate = saved_app_propagate
        root_logger.handlers[:] = saved_root_handlers
        root_logger.setLevel(saved_root_level)


def test_startup_diagnostics_logs_read_key_boolean_only(
    monkeypatch, caplog, _isolate_prompt_registry
):
    from app import main as app_main

    monkeypatch.setattr(app_main, "get_settings", lambda: _isolate_prompt_registry)

    sentinel = "lsv2_secret_never_log_me"
    _isolate_prompt_registry.LANGSMITH_READ_API_KEY = sentinel
    with caplog.at_level(logging.INFO, logger=app_main.__name__):
        app_main._log_chatbot_runtime_diagnostics()

    assert (
        "Prompt registry config: langsmith_read_api_key_configured=True tag=production ttl=300s"
        in caplog.text
    )
    assert sentinel not in caplog.text

    caplog.clear()
    _isolate_prompt_registry.LANGSMITH_READ_API_KEY = ""
    monkeypatch.delenv("LANGSMITH_READ_API_KEY", raising=False)
    with caplog.at_level(logging.INFO, logger=app_main.__name__):
        app_main._log_chatbot_runtime_diagnostics()

    assert (
        "Prompt registry config: langsmith_read_api_key_configured=False tag=production ttl=300s"
        in caplog.text
    )


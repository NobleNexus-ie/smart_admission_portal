"""Focused unit tests for the 4 staging fixes."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.security import HTTPAuthorizationCredentials

import seed
from app import deps
from app.middleware import profile_gate
from app.services import chatbot_service
from app.utils.errors import AppError
from app.utils.tokens import create_access_token


class _FakeAsyncDB:
    def __init__(self, scalar_result=None, row_result=None):
        self._scalar_result = scalar_result
        self._row_result = row_result

    async def scalar(self, _stmt):
        return self._scalar_result

    async def execute(self, _stmt):
        return SimpleNamespace(first=lambda: self._row_result)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


def test_get_current_parent_returns_401_when_row_deleted():
    parent_id = uuid4()
    token = create_access_token({"sub": str(parent_id), "role": "parent"})
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    db = _FakeAsyncDB(scalar_result=None)

    with pytest.raises(AppError) as exc_info:
        asyncio.run(deps.get_current_parent(db=db, credentials=creds))

    assert exc_info.value.status_code == 401
    assert "no longer exists" in exc_info.value.error.lower()


def test_get_current_parent_succeeds_when_row_exists():
    parent_id = uuid4()
    token = create_access_token({"sub": str(parent_id), "role": "parent"})
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    db = _FakeAsyncDB(scalar_result=parent_id)

    payload = asyncio.run(deps.get_current_parent(db=db, credentials=creds))
    assert payload["sub"] == str(parent_id)
    assert payload["role"] == "parent"


def _build_profile_gate_app():
    app = FastAPI()
    app.add_middleware(profile_gate.ProfileGateMiddleware)

    @app.get("/api/v1/chatbot/sessions")
    async def chatbot_sessions():
        return {"ok": True}

    @app.get("/api/v1/schools/search")
    async def schools_search():
        return {"items": []}

    @app.get("/api/v1/parents/profile")
    async def parents_profile():
        return {"profile_complete": False}

    return app


def _request(app: FastAPI, path: str, token: str) -> httpx.Response:
    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, headers={"Authorization": f"Bearer {token}"})

    return asyncio.run(_run())


@pytest.mark.parametrize("path", ["/api/v1/chatbot/sessions", "/api/v1/schools/search"])
def test_profile_gate_blocks_incomplete_profile_even_if_jwt_says_complete(monkeypatch, path):
    parent_id = uuid4()
    token = create_access_token({"sub": str(parent_id), "role": "parent", "profile_complete": True})
    row = SimpleNamespace(id=parent_id, profile_complete=False)
    monkeypatch.setattr(profile_gate, "AsyncSessionLocal", lambda: _FakeAsyncDB(row_result=row))

    resp = _request(_build_profile_gate_app(), path, token)
    assert resp.status_code == 403
    assert "complete your profile" in resp.json()["error"].lower()


def test_profile_gate_returns_401_when_parent_deleted(monkeypatch):
    parent_id = uuid4()
    token = create_access_token({"sub": str(parent_id), "role": "parent", "profile_complete": True})
    monkeypatch.setattr(profile_gate, "AsyncSessionLocal", lambda: _FakeAsyncDB(row_result=None))

    resp = _request(_build_profile_gate_app(), "/api/v1/chatbot/sessions", token)
    assert resp.status_code == 401
    assert "no longer exists" in resp.json()["error"].lower()


def test_profile_gate_allows_profile_endpoint_when_incomplete(monkeypatch):
    parent_id = uuid4()
    token = create_access_token({"sub": str(parent_id), "role": "parent", "profile_complete": False})
    monkeypatch.setattr(profile_gate, "AsyncSessionLocal", lambda: _FakeAsyncDB(row_result=None))

    resp = _request(_build_profile_gate_app(), "/api/v1/parents/profile", token)
    assert resp.status_code == 200


@pytest.mark.parametrize("path", ["/api/v1/chatbot/sessions", "/api/v1/schools/search"])
def test_profile_gate_allows_complete_profile_with_zero_children(monkeypatch, path):
    parent_id = uuid4()
    token = create_access_token({"sub": str(parent_id), "role": "parent", "profile_complete": False})
    row = SimpleNamespace(id=parent_id, profile_complete=True)
    monkeypatch.setattr(profile_gate, "AsyncSessionLocal", lambda: _FakeAsyncDB(row_result=row))

    resp = _request(_build_profile_gate_app(), path, token)
    assert resp.status_code == 200


def test_call_llm_logs_warning_when_rule_based_fallback_triggers(monkeypatch, caplog):
    monkeypatch.setattr(chatbot_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(chatbot_service.settings, "GOOGLE_API_KEY", "")

    with caplog.at_level(logging.WARNING, logger=chatbot_service.logger.name):
        result = asyncio.run(
            chatbot_service._call_llm([{"role": "system", "content": "CURRENT TOPIC: welcome"}])
        )

    assert "message" in result
    assert any("rule-based fallback triggered" in rec.message for rec in caplog.records)


def test_seed_normalize_async_database_url():
    assert (
        seed._normalize_async_database_url("postgres://user:pass@host:5432/enrolment_db_staging")
        == "postgresql+asyncpg://user:pass@host:5432/enrolment_db_staging"
    )
    assert (
        seed._normalize_async_database_url("postgresql://user:pass@host:5432/enrolment_db_staging")
        == "postgresql+asyncpg://user:pass@host:5432/enrolment_db_staging"
    )
    assert (
        seed._normalize_async_database_url("postgresql+asyncpg://user:pass@host:5432/enrolment_db_staging")
        == "postgresql+asyncpg://user:pass@host:5432/enrolment_db_staging"
    )


def test_agent_tracing_context_propagates_inner_exception_when_already_active(monkeypatch, caplog):
    from app.services import chatbot_observability

    fake_client = object()
    monkeypatch.setattr(chatbot_observability, "_has_active_eval_tracing", lambda: False)
    monkeypatch.setattr(
        chatbot_observability,
        "_langsmith_env_config",
        lambda: (True, "synthetic-key", "Test-Project", None),
    )
    monkeypatch.setattr(chatbot_observability, "_langsmith_client", lambda: fake_client)

    import langsmith.run_helpers as ls_run_helpers

    monkeypatch.setattr(
        ls_run_helpers,
        "get_tracing_context",
        lambda: {"enabled": True, "client": fake_client},
    )

    with caplog.at_level(logging.WARNING, logger=chatbot_observability.logger.name):
        with pytest.raises(ValueError, match="inner agent boom"):
            with chatbot_observability.agent_tracing_context(
                session_id="sess-1", agent_mode="on", model="gpt-4o-mini"
            ):
                raise ValueError("inner agent boom")

    assert "LangSmith agent tracing context failed" not in caplog.text


def test_init_checkpointer_runs_setup_and_falls_back_on_setup_error(monkeypatch):
    from contextlib import asynccontextmanager
    from langgraph.checkpoint.memory import InMemorySaver
    import langgraph.checkpoint.postgres.aio as lg_pg_aio
    import psycopg_pool

    from app.agent import memory
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_PERSISTENT_CHECKPOINTER", True)
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/db")

    pool_closed = []

    class _FakeConn:
        async def execute(self, _sql):
            return None

    class _FakePool:
        def __init__(self, *args, **kwargs):
            pass

        async def open(self, wait=True, timeout=None):
            return None

        @asynccontextmanager
        async def connection(self, timeout=None):
            yield _FakeConn()

        async def close(self):
            pool_closed.append(True)

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", _FakePool)

    setup_calls = []

    class _SuccessSaver:
        def __init__(self, pool):
            self.pool = pool

        async def setup(self):
            setup_calls.append("ok")

    try:
        memory.reset_checkpointer()
        monkeypatch.setattr(lg_pg_aio, "AsyncPostgresSaver", _SuccessSaver)
        ok = asyncio.run(memory.init_checkpointer())
        assert ok is True
        assert setup_calls == ["ok"]
        assert isinstance(memory.get_checkpointer(), _SuccessSaver)

        class _FailingSaver:
            def __init__(self, pool):
                self.pool = pool

            async def setup(self):
                raise RuntimeError("permission denied")

        memory.reset_checkpointer()
        pool_closed.clear()
        monkeypatch.setattr(lg_pg_aio, "AsyncPostgresSaver", _FailingSaver)
        ok_fail = asyncio.run(memory.init_checkpointer())
        assert ok_fail is False
        assert pool_closed == [True]
        assert isinstance(memory.get_checkpointer(), InMemorySaver)
    finally:
        memory.reset_checkpointer()


def test_ensure_default_schools_seeded_behavior():
    from app.services.school_seed import DEFAULT_SCHOOLS, ensure_default_schools_seeded

    class _SeedSession:
        def __init__(self, existing):
            self._existing = existing
            self.added = []
            self.commits = 0

        async def scalar(self, _stmt):
            return self._existing

        def add(self, obj):
            self.added.append(obj)

        async def commit(self):
            self.commits += 1

    # Empty DB in staging -> seeds all default schools and commits
    empty_staging = _SeedSession(existing=None)
    count = asyncio.run(ensure_default_schools_seeded(empty_staging, app_env="staging"))
    assert count == len(DEFAULT_SCHOOLS)
    assert len(empty_staging.added) == len(DEFAULT_SCHOOLS)
    assert empty_staging.commits == 1

    # Empty DB in prod -> skips auto-seeding
    empty_prod = _SeedSession(existing=None)
    count_prod = asyncio.run(ensure_default_schools_seeded(empty_prod, app_env="prod"))
    assert count_prod == 0
    assert empty_prod.added == []
    assert empty_prod.commits == 0

    # Non-empty DB in staging -> does nothing
    populated_staging = _SeedSession(existing=uuid4())
    count_pop = asyncio.run(ensure_default_schools_seeded(populated_staging, app_env="staging"))
    assert count_pop == 0
    assert populated_staging.added == []
    assert populated_staging.commits == 0

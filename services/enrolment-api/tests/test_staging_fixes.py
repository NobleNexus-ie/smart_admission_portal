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

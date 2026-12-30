"""Shared in-memory test helpers for parent chatbot API tests."""

from __future__ import annotations

import asyncio
import copy
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.database import get_db
from app.deps import get_current_parent
from app.routers import applications as applications_router
from app.routers import chatbot as chatbot_router
from app.routers import multi_submit as multi_submit_router
from app.services import chatbot_service
from app.utils.errors import AppError, app_error_handler, validation_exception_handler


class APIClient:
    """Run ASGI requests in-process without Starlette's worker-thread portal."""

    def __init__(self, app):
        self.app = app

    def request(self, method, url, **kwargs):
        async def send():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://test"
            ) as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(send())

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)


class ChatSession:
    def __init__(self, record: dict):
        source = record["input"]
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = source.get("current_topic", "student_details")
        self.application_data = copy.deepcopy(source.get("application_data", {}))
        self.conversation_history = copy.deepcopy(source.get("conversation_history", []))
        self.status = "active"
        self.created_at = datetime.now(timezone.utc)
        self.updated_at = datetime.now(timezone.utc)


class ChatDB:
    def __init__(self, session: ChatSession):
        self.session = session
        self.flush_count = 0

    async def scalar(self, _statement):
        return self.session

    async def flush(self):
        self.flush_count += 1


def make_api(db, monkeypatch, extracted_fields=None, *, topic_complete=True):
    llm_calls = []

    async def fake_llm(_messages):
        llm_calls.append(True)
        return {
            "message": "The model says the section is complete.",
            "extracted_fields": copy.deepcopy(extracted_fields or {}),
            "topic_complete": topic_complete,
        }

    monkeypatch.setattr(chatbot_service, "_call_llm", fake_llm)
    app = FastAPI()
    app.include_router(chatbot_router.router, prefix="/api/v1")
    app.include_router(applications_router.router, prefix="/api/v1")
    app.include_router(multi_submit_router.router, prefix="/api/v1")
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)

    async def provide_db():
        return db

    async def provide_parent():
        return {
            "sub": str(getattr(db, "session", SimpleNamespace(parent_id=uuid4())).parent_id),
            "role": "parent",
        }

    app.dependency_overrides[get_db] = provide_db
    app.dependency_overrides[get_current_parent] = provide_parent
    return APIClient(app), llm_calls

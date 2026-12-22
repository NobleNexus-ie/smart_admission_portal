"""Opt-in integration test for the Postgres-backed LangGraph checkpointer.

Skipped unless ``RUN_POSTGRES_CHECKPOINTER_INTEGRATION=1`` is set in the
environment. Uses synthetic data and ``FakeToolModel`` only (no live LLM calls).
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import memory  # noqa: E402
from app.agent.agent import run_agent_turn  # noqa: E402
from app.agent.tools import AgentContext  # noqa: E402
from app.config import get_settings  # noqa: E402
from tests.test_agent_runtime import FakeToolModel, say  # noqa: E402

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_CHECKPOINTER_INTEGRATION") != "1",
    reason="Set RUN_POSTGRES_CHECKPOINTER_INTEGRATION=1 to run against dev Postgres",
)


def test_postgres_checkpointer_persists_across_restarts_and_cleans_up(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_PERSISTENT_CHECKPOINTER", True)
    thread_key = f"test-int:{uuid4()}"

    async def _exercise():
        try:
            ok = await memory.init_checkpointer()
            assert ok is True

            fake1 = FakeToolModel(script=[say("Hello synthetic parent!")])
            await run_agent_turn(
                AgentContext(user_message="Synthetic message one", topic="welcome"),
                thread_key,
                [],
                model=fake1,
            )

            # Simulate worker restart: close pool, clear in-process handles, re-init
            await memory.close_checkpointer()
            memory.reset_checkpointer()

            ok2 = await memory.init_checkpointer()
            assert ok2 is True

            fake2 = FakeToolModel(script=[say("Welcome back!")])
            await run_agent_turn(
                AgentContext(user_message="Synthetic message two", topic="welcome"),
                thread_key,
                [],
                model=fake2,
            )

            human_msgs = [
                m.content for m in fake2.seen[-1] if isinstance(m, HumanMessage)
            ]
            assert human_msgs == ["Synthetic message one", "Synthetic message two"]
        finally:
            cp = memory.get_checkpointer(shadow=False)
            if hasattr(cp, "adelete_thread"):
                await cp.adelete_thread(thread_key)
            await memory.close_checkpointer()
            memory.reset_checkpointer()

    asyncio.run(_exercise())

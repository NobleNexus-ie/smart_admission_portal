"""Offline tests for the Postgres-backed LangGraph checkpointer (Phase 3).

No real Postgres database and no live LLM calls are used here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.agent import agent as agent_mod  # noqa: E402
from app.agent import memory  # noqa: E402
from app.agent.tools import AgentContext  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402
from app.database import Base  # noqa: E402
from app.services import chatbot_service, email_client  # noqa: E402
from scripts import cleanup_agent_checkpoints  # noqa: E402
from tests.test_agent_runtime import FakeToolModel, call, say  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_memory_state():
    memory.reset_checkpointer()
    yield
    memory.reset_checkpointer()


def _run(coro):
    return asyncio.run(coro)


class _Session:
    def __init__(self, topic="student_details", data=None, history=None):
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = topic
        self.status = "active"
        self.application_data = data or {}
        self.conversation_history = history or [
            {"role": "assistant", "content": "Child's name?"}
        ]
        self.created_at = self.updated_at = datetime.now(timezone.utc)


class _DB:
    def __init__(self, session):
        self.session = session
        self.flushes = 0

    async def scalar(self, _stmt):
        return self.session

    async def flush(self):
        self.flushes += 1


# ---------------------------------------------------------------------------
# Flag defaults, DSN normalization, shadow isolation
# ---------------------------------------------------------------------------
def test_flag_defaults_off_and_uses_in_memory_saver():
    fresh = Settings()
    assert fresh.AGENT_PERSISTENT_CHECKPOINTER is False
    assert isinstance(memory.get_checkpointer(), InMemorySaver)
    assert _run(memory.init_checkpointer()) is False
    assert isinstance(memory.get_checkpointer(), InMemorySaver)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgresql+asyncpg://u:p@localhost:5433/db", "postgresql://u:p@localhost:5433/db"),
        ("postgresql+psycopg://u:p@localhost:5433/db", "postgresql://u:p@localhost:5433/db"),
        ("postgresql+psycopg2://u:p@localhost:5433/db", "postgresql://u:p@localhost:5433/db"),
        ("postgres://u:p@localhost:5433/db", "postgresql://u:p@localhost:5433/db"),
        ("postgresql://u:p@localhost:5433/db", "postgresql://u:p@localhost:5433/db"),
    ],
)
def test_normalize_postgres_dsn(raw, expected):
    assert memory.normalize_postgres_dsn(raw) == expected


def test_shadow_mode_always_uses_in_memory_saver(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_PERSISTENT_CHECKPOINTER", True)
    fake_pg = object()
    monkeypatch.setattr(memory, "_pg_checkpointer", fake_pg)

    assert memory.get_checkpointer(shadow=False) is fake_pg
    assert isinstance(memory.get_checkpointer(shadow=True), InMemorySaver)

    seen_checkpointers = []
    real_build_agent = agent_mod.build_agent

    def _spy_build_agent(ctx, **kwargs):
        built = real_build_agent(ctx, **kwargs)
        seen_checkpointers.append(("shadow" if kwargs.get("shadow") else "on", built.checkpointer))
        return built

    monkeypatch.setattr(agent_mod, "build_agent", _spy_build_agent)
    # Shadow turn must build with InMemorySaver even when _pg_checkpointer is active
    fake_model = FakeToolModel(script=[say("Shadow reply.")])
    _run(
        agent_mod.run_agent_turn(
            AgentContext(user_message="Hi", topic="welcome"),
            uuid4(),
            [],
            model=fake_model,
            thread_prefix="shadow:",
            agent_mode="shadow",
        )
    )
    assert len(seen_checkpointers) == 1
    assert seen_checkpointers[0][0] == "shadow"
    assert isinstance(seen_checkpointers[0][1], InMemorySaver)


# ---------------------------------------------------------------------------
# Condition 3: flag on + Postgres unreachable at startup -> app starts, InMemorySaver, no DSN in logs
# ---------------------------------------------------------------------------
def test_flag_on_unreachable_postgres_startup_falls_back_without_logging_dsn(
    monkeypatch, caplog
):
    from fastapi import FastAPI
    from app import main as main_mod

    sentinel_dsn = "postgresql+asyncpg://sentinel_user_xyz:sentinel_secret_pw@127.0.0.1:1/sentinel_db_name"
    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_PERSISTENT_CHECKPOINTER", True)
    monkeypatch.setattr(settings, "DATABASE_URL", sentinel_dsn)
    monkeypatch.setattr(settings, "AGENT_CHECKPOINT_CONNECT_TIMEOUT", 0.2)

    class _FailingPool:
        def __init__(self, *args, **kwargs):
            pass

        async def open(self, wait=True, timeout=None):
            raise ConnectionRefusedError(f"could not connect to {sentinel_dsn}")

        async def close(self):
            return None

    import psycopg_pool

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", _FailingPool)

    class _FakeConn:
        async def run_sync(self, _fn):
            return None

    class _FakeBegin:
        async def __aenter__(self):
            return _FakeConn()

        async def __aexit__(self, *_exc):
            return False

    class _FakeEngine:
        def begin(self):
            return _FakeBegin()

        async def dispose(self):
            return None

    monkeypatch.setattr(main_mod, "engine", _FakeEngine())
    monkeypatch.setattr(
        main_mod,
        "get_storage_client",
        lambda: SimpleNamespace(ensure_bucket=lambda: None),
    )
    monkeypatch.setattr(chatbot_service, "warmup_llm_providers", lambda: [])

    caplog.set_level(logging.DEBUG)

    async def _exercise_lifespan():
        async with main_mod.lifespan(FastAPI()):
            assert isinstance(memory.get_checkpointer(), InMemorySaver)

    _run(_exercise_lifespan())

    assert isinstance(memory.get_checkpointer(), InMemorySaver)
    assert "falling back to InMemorySaver" in caplog.text
    for secret_fragment in (
        "sentinel_user_xyz",
        "sentinel_secret_pw",
        "sentinel_db_name",
        "postgresql+asyncpg://",
        "postgresql://",
    ):
        assert secret_fragment not in caplog.text


# ---------------------------------------------------------------------------
# Condition 2: checkpoint failure AFTER commit gate -> 1 DB write, 0 second email, returns committed_response
# ---------------------------------------------------------------------------
def test_checkpoint_failure_after_commit_gate_no_duplicate_write_or_email(monkeypatch):
    commit_counter = {"commits": 0, "emails": 0, "legacy": 0}

    class _FailAfterCommitCheckpointer(InMemorySaver):
        def __init__(self):
            super().__init__()
            self.aput_calls = 0

        async def aput(self, config, checkpoint, metadata, new_versions):
            self.aput_calls += 1
            if commit_counter["commits"] >= 1:
                raise RuntimeError("simulated postgres checkpoint write failure")
            return await super().aput(config, checkpoint, metadata, new_versions)

    wrapper = _FailAfterCommitCheckpointer()
    monkeypatch.setattr(memory, "_pg_checkpointer", wrapper)
    monkeypatch.setattr(get_settings(), "AGENT_PERSISTENT_CHECKPOINTER", True)

    fake = FakeToolModel(
        script=[
            call(
                "propose_fields",
                {"fields": {"student_full_name": "Asha Rao"}, "evidence": "Asha Rao"},
            ),
            say("Thanks! Recorded Asha Rao."),
        ]
    )
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

    async def _no_legacy(_m):
        commit_counter["legacy"] += 1
        return {"message": "legacy", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", _no_legacy)

    async def _spy_email(*_args, **_kwargs):
        commit_counter["emails"] += 1

    monkeypatch.setattr(email_client.EmailClient, "send", _spy_email)

    session = _Session()
    db = _DB(session)
    svc = chatbot_service.ChatbotService(db)
    orig_commit = svc._commit_agent_turn

    async def _spy_commit(*args, **kwargs):
        commit_counter["commits"] += 1
        return await orig_commit(*args, **kwargs)

    monkeypatch.setattr(svc, "_commit_agent_turn", _spy_commit)

    resp = _run(svc._process_response(session.id, session.parent_id, "Her name is Asha Rao"))

    assert wrapper.aput_calls >= 2
    assert commit_counter["commits"] == 1
    assert db.flushes == 1
    assert commit_counter["legacy"] == 0
    assert commit_counter["emails"] == 0
    assert resp["message"] == "Thanks! Recorded Asha Rao."
    assert resp["application_data"]["student_full_name"] == "Asha Rao"


def test_checkpoint_failure_before_commit_gate_falls_back_to_legacy(monkeypatch):
    class _FailOnReadCheckpointer(InMemorySaver):
        async def aget_tuple(self, _config):
            raise RuntimeError("simulated postgres read failure")

    monkeypatch.setattr(memory, "_pg_checkpointer", _FailOnReadCheckpointer())
    monkeypatch.setattr(get_settings(), "AGENT_PERSISTENT_CHECKPOINTER", True)
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
    monkeypatch.setattr(
        agent_mod,
        "build_model",
        lambda *_: FakeToolModel(script=[say("unused")]),
    )
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

    legacy_calls = []

    async def _legacy(_m):
        legacy_calls.append(1)
        return {"message": "legacy fallback", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", _legacy)

    session = _Session()
    db = _DB(session)
    resp = _run(
        chatbot_service.ChatbotService(db)._process_response(
            session.id, session.parent_id, "Her name is Asha Rao"
        )
    )
    assert legacy_calls == [1]
    assert db.flushes == 1
    assert chatbot_service._app_fields(session.application_data) == {}
    assert resp["message"]


def test_checkpoint_failure_before_commit_falls_back_to_legacy_without_logging_dsn(
    monkeypatch, caplog
):
    sentinel_dsn = (
        "postgresql+asyncpg://sentinel_user_pre:sentinel_pw_pre@127.0.0.1:5433/sentinel_db_pre"
    )

    class _FailWithDsnOnReadCheckpointer(InMemorySaver):
        async def aget_tuple(self, _config):
            raise RuntimeError(f"could not connect to {sentinel_dsn}")

    monkeypatch.setattr(memory, "_pg_checkpointer", _FailWithDsnOnReadCheckpointer())
    monkeypatch.setattr(get_settings(), "AGENT_PERSISTENT_CHECKPOINTER", True)
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
    monkeypatch.setattr(
        agent_mod,
        "build_model",
        lambda *_: FakeToolModel(script=[say("unused")]),
    )
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

    legacy_calls = []

    async def _legacy(_m):
        legacy_calls.append(1)
        return {"message": "legacy fallback", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", _legacy)
    caplog.set_level(logging.DEBUG)

    session = _Session()
    db = _DB(session)
    resp = _run(
        chatbot_service.ChatbotService(db)._process_response(
            session.id, session.parent_id, "Her name is Asha Rao"
        )
    )

    assert legacy_calls == [1]
    assert db.flushes == 1
    assert resp["message"]
    assert "using legacy pipeline" in caplog.text
    for secret_fragment in (
        "sentinel_user_pre",
        "sentinel_pw_pre",
        "sentinel_db_pre",
        "postgresql+asyncpg://",
        "postgresql://",
    ):
        assert secret_fragment not in caplog.text


def test_try_agent_turn_pre_commit_warning_logs_frame_without_dsn(monkeypatch, caplog):
    import inspect

    sentinel_dsn = (
        "postgresql+asyncpg://sentinel_user_frame:sentinel_pw_frame@127.0.0.1:5433/sentinel_db_frame"
    )
    raise_line_box: list[int] = []

    def _raise_with_sentinel_dsn() -> None:
        raise_line_box.append(inspect.currentframe().f_lineno + 1)
        raise RuntimeError(f"cannot reach {sentinel_dsn}")

    async def _failing_agent_turn(*_args, **_kwargs):
        _raise_with_sentinel_dsn()

    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
    monkeypatch.setattr(agent_mod, "run_agent_turn", _failing_agent_turn)

    async def _legacy(_m):
        return {"message": "legacy fallback", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", _legacy)
    caplog.set_level(logging.WARNING)

    session = _Session()
    db = _DB(session)
    resp = _run(
        chatbot_service.ChatbotService(db)._process_response(
            session.id, session.parent_id, "Her name is Asha Rao"
        )
    )

    assert resp["message"]
    assert raise_line_box
    expected_frame = f"{Path(__file__).name}:{raise_line_box[0]} _raise_with_sentinel_dsn"
    assert "RuntimeError" in caplog.text
    assert expected_frame in caplog.text
    assert "using legacy pipeline" in caplog.text
    for secret_fragment in (
        "cannot reach",
        "sentinel_user_frame",
        "sentinel_pw_frame",
        "sentinel_db_frame",
        "postgresql+asyncpg://",
        "postgresql://",
    ):
        assert secret_fragment not in caplog.text


def test_checkpoint_failure_after_commit_does_not_log_dsn(monkeypatch, caplog):
    sentinel_dsn = (
        "postgresql+asyncpg://sentinel_user_post:sentinel_pw_post@127.0.0.1:5433/sentinel_db_post"
    )
    commit_counter = {"commits": 0, "emails": 0, "legacy": 0}

    class _FailWithDsnAfterCommitCheckpointer(InMemorySaver):
        async def aput(self, config, checkpoint, metadata, new_versions):
            if commit_counter["commits"] >= 1:
                raise RuntimeError(f"write failed on {sentinel_dsn}")
            return await super().aput(config, checkpoint, metadata, new_versions)

    monkeypatch.setattr(memory, "_pg_checkpointer", _FailWithDsnAfterCommitCheckpointer())
    monkeypatch.setattr(get_settings(), "AGENT_PERSISTENT_CHECKPOINTER", True)

    fake = FakeToolModel(
        script=[
            call(
                "propose_fields",
                {"fields": {"student_full_name": "Asha Rao"}, "evidence": "Asha Rao"},
            ),
            say("Thanks! Recorded Asha Rao."),
        ]
    )
    monkeypatch.setattr(chatbot_service, "_agent_mode", lambda: "on")
    monkeypatch.setattr(agent_mod, "build_model", lambda *_: fake)
    monkeypatch.setattr(agent_mod, "fallback_middleware", lambda *_: [])

    async def _no_legacy(_m):
        commit_counter["legacy"] += 1
        return {"message": "legacy", "extracted_fields": {}, "topic_complete": False}

    monkeypatch.setattr(chatbot_service, "_call_llm", _no_legacy)

    async def _spy_email(*_args, **_kwargs):
        commit_counter["emails"] += 1

    monkeypatch.setattr(email_client.EmailClient, "send", _spy_email)

    session = _Session()
    db = _DB(session)
    svc = chatbot_service.ChatbotService(db)
    orig_commit = svc._commit_agent_turn

    async def _spy_commit(*args, **kwargs):
        commit_counter["commits"] += 1
        return await orig_commit(*args, **kwargs)

    monkeypatch.setattr(svc, "_commit_agent_turn", _spy_commit)
    caplog.set_level(logging.DEBUG)

    resp = _run(svc._process_response(session.id, session.parent_id, "Her name is Asha Rao"))

    assert commit_counter["commits"] == 1
    assert db.flushes == 1
    assert commit_counter["legacy"] == 0
    assert commit_counter["emails"] == 0
    assert resp["message"] == "Thanks! Recorded Asha Rao."
    for secret_fragment in (
        "sentinel_user_post",
        "sentinel_pw_post",
        "sentinel_db_post",
        "postgresql+asyncpg://",
        "postgresql://",
    ):
        assert secret_fragment not in caplog.text


def test_flag_on_unreachable_postgres_startup_serves_agent_turns_in_memory(
    monkeypatch, caplog
):
    from fastapi import FastAPI
    from app import main as main_mod

    sentinel_dsn = (
        "postgresql+asyncpg://sentinel_user_mem:sentinel_pw_mem@127.0.0.1:1/sentinel_db_mem"
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_PERSISTENT_CHECKPOINTER", True)
    monkeypatch.setattr(settings, "DATABASE_URL", sentinel_dsn)
    monkeypatch.setattr(settings, "AGENT_CHECKPOINT_CONNECT_TIMEOUT", 0.2)

    class _FailingPool:
        def __init__(self, *args, **kwargs):
            pass

        async def open(self, wait=True, timeout=None):
            raise ConnectionRefusedError(f"could not connect to {sentinel_dsn}")

        async def close(self):
            return None

    import psycopg_pool

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", _FailingPool)

    class _FakeConn:
        async def run_sync(self, _fn):
            return None

    class _FakeBegin:
        async def __aenter__(self):
            return _FakeConn()

        async def __aexit__(self, *_exc):
            return False

    class _FakeEngine:
        def begin(self):
            return _FakeBegin()

        async def dispose(self):
            return None

    monkeypatch.setattr(main_mod, "engine", _FakeEngine())
    monkeypatch.setattr(
        main_mod,
        "get_storage_client",
        lambda: SimpleNamespace(ensure_bucket=lambda: None),
    )
    monkeypatch.setattr(chatbot_service, "warmup_llm_providers", lambda: [])

    caplog.set_level(logging.DEBUG)
    session_id = uuid4()
    fake1 = FakeToolModel(script=[say("Hi! What is your child's name?")])
    fake2 = FakeToolModel(script=[say("Got it, thanks!")])

    async def _exercise_lifespan():
        async with main_mod.lifespan(FastAPI()):
            assert isinstance(memory.get_checkpointer(), InMemorySaver)
            await agent_mod.run_agent_turn(
                AgentContext(user_message="First synthetic turn", topic="welcome"),
                session_id,
                [],
                model=fake1,
            )
            await agent_mod.run_agent_turn(
                AgentContext(user_message="Second synthetic turn", topic="welcome"),
                session_id,
                [],
                model=fake2,
            )

    _run(_exercise_lifespan())

    human_msgs = [m.content for m in fake2.seen[-1] if isinstance(m, HumanMessage)]
    assert human_msgs == ["First synthetic turn", "Second synthetic turn"]
    for secret_fragment in (
        "sentinel_user_mem",
        "sentinel_pw_mem",
        "sentinel_db_mem",
        "postgresql+asyncpg://",
        "postgresql://",
    ):
        assert secret_fragment not in caplog.text


# ---------------------------------------------------------------------------
# Condition 4: cleanup script defaults to dry-run; --delete required for deletion
# ---------------------------------------------------------------------------
def test_cleanup_script_dry_run_default_and_explicit_delete(monkeypatch, capsys):
    class _FakeCursor:
        def __init__(self):
            self.queries: list[str] = []
            self._last_mode = ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, sql, params=None):
            self.queries.append(sql)
            if "COUNT(DISTINCT thread_id)" in sql:
                self._last_mode = "total"
            elif "HAVING MAX" in sql:
                self._last_mode = "expired_ids"
            elif "FROM checkpoints WHERE" in sql:
                self._last_mode = "cnt_cp"
            elif "FROM checkpoint_blobs WHERE" in sql:
                self._last_mode = "cnt_bl"
            elif "FROM checkpoint_writes WHERE" in sql:
                self._last_mode = "cnt_wr"

        async def fetchone(self):
            if self._last_mode == "total":
                return {"cnt": 5}
            if self._last_mode == "cnt_cp":
                return {"cnt": 4}
            if self._last_mode == "cnt_bl":
                return {"cnt": 6}
            if self._last_mode == "cnt_wr":
                return {"cnt": 2}
            return {"cnt": 0}

        async def fetchall(self):
            if self._last_mode == "expired_ids":
                return [{"thread_id": "old-1"}, {"thread_id": "old-2"}]
            return []

    class _FakeConn:
        def __init__(self, cur):
            self._cur = cur

        def cursor(self):
            return self._cur

    class _FakeConnCtx:
        def __init__(self, cur):
            self._cur = cur

        async def __aenter__(self):
            return _FakeConn(self._cur)

        async def __aexit__(self, *_exc):
            return False

    class _FakePool:
        def __init__(self):
            self.cur = _FakeCursor()

        async def open(self, wait=True, timeout=None):
            return None

        async def close(self):
            return None

        def connection(self, timeout=None):
            return _FakeConnCtx(self.cur)

    class _FakeSaver:
        def __init__(self):
            self.deleted: list[str] = []

        async def adelete_thread(self, thread_id: str):
            self.deleted.append(thread_id)

    fake_pool = _FakePool()
    fake_saver = _FakeSaver()

    # Dry run via cleanup_old_checkpoints (default delete=False)
    dry_summary = _run(
        memory.cleanup_old_checkpoints(
            retention_days=30,
            pool=fake_pool,
            saver=fake_saver,
        )
    )
    assert dry_summary == {
        "dry_run": True,
        "retention_days": 30,
        "total_threads": 5,
        "expired_threads": 2,
        "expired_checkpoints": 4,
        "expired_blobs": 6,
        "expired_writes": 2,
        "deleted_threads": 0,
    }
    assert fake_saver.deleted == []
    assert not any("DELETE" in q.upper() for q in fake_pool.cur.queries)

    # CLI default (no --delete) must pass delete=False
    seen_cli_args = []

    async def _fake_cleanup(*, retention_days=None, delete=False, **_kwargs):
        seen_cli_args.append((retention_days, delete))
        return {
            "dry_run": not delete,
            "retention_days": retention_days,
            "total_threads": 5,
            "expired_threads": 2,
            "expired_checkpoints": 4,
            "expired_blobs": 6,
            "expired_writes": 2,
            "deleted_threads": 2 if delete else 0,
        }

    monkeypatch.setattr(cleanup_agent_checkpoints, "cleanup_old_checkpoints", _fake_cleanup)
    assert cleanup_agent_checkpoints.main(["--retention-days", "14"]) == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["dry_run"] is True and out_dry["deleted_threads"] == 0
    assert seen_cli_args[-1] == (14, False)

    # Explicit --delete deletes expired threads via adelete_thread
    delete_summary = _run(
        memory.cleanup_old_checkpoints(
            retention_days=30,
            delete=True,
            pool=fake_pool,
            saver=fake_saver,
        )
    )
    assert delete_summary["dry_run"] is False
    assert delete_summary["deleted_threads"] == 2
    assert fake_saver.deleted == ["old-1", "old-2"]

    assert cleanup_agent_checkpoints.main(["--retention-days", "14", "--delete"]) == 0
    out_del = json.loads(capsys.readouterr().out)
    assert out_del["dry_run"] is False and out_del["deleted_threads"] == 2
    assert seen_cli_args[-1] == (14, True)


# ---------------------------------------------------------------------------
# Condition 1 & 5: migration touches only 4 LangGraph tables + include_object autogenerate
# ---------------------------------------------------------------------------
def test_migration_touches_only_langgraph_tables():
    import importlib.util

    mig_path = (
        API_ROOT
        / "migrations"
        / "versions"
        / "20261216_0001_add_langgraph_checkpoint_tables.py"
    )
    spec = importlib.util.spec_from_file_location("lg_mig", mig_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    executed: list[str] = []
    orig_op = mod.op
    mod.op = SimpleNamespace(execute=lambda sql: executed.append(sql))
    try:
        mod.upgrade()
        mod.downgrade()
    finally:
        mod.op = orig_op

    joined = "\n".join(executed).lower()
    for lg_table in memory.LANGGRAPH_CHECKPOINT_TABLES:
        assert lg_table in joined
    import app.models  # noqa: F401

    for app_table in Base.metadata.tables:
        assert app_table.lower() not in joined


def test_alembic_include_object_preserves_app_tables_in_autogenerate():
    import app.models  # noqa: F401

    # Direct predicate checks across all app tables and all LangGraph tables
    for tbl_name, tbl in Base.metadata.tables.items():
        assert memory.alembic_include_object(tbl, tbl_name, "table", False, None) is True
        for idx in tbl.indexes:
            assert memory.alembic_include_object(idx, idx.name, "index", False, None) is True

    for lg_name in memory.LANGGRAPH_CHECKPOINT_TABLES:
        lg_tbl = Table(lg_name, MetaData(), Column("thread_id", String))
        assert memory.alembic_include_object(lg_tbl, lg_name, "table", True, None) is False

    # Autogenerate comparison against an actual DB with the 4 LangGraph tables + partial app schema
    engine = create_engine("sqlite:///:memory:")
    db_meta = MetaData()
    for lg_name in memory.LANGGRAPH_CHECKPOINT_TABLES:
        Table(lg_name, db_meta, Column("id", Integer, primary_key=True))
    Table("existing_app_table", db_meta, Column("id", Integer, primary_key=True))
    db_meta.create_all(engine)

    target_meta = MetaData()
    Table("existing_app_table", target_meta, Column("id", Integer, primary_key=True))
    Table("new_app_table", target_meta, Column("id", Integer, primary_key=True))

    with engine.connect() as conn:
        mc = MigrationContext.configure(
            conn,
            opts={"include_object": memory.alembic_include_object},
        )
        diff = compare_metadata(mc, target_meta)

    diff_text = repr(diff)
    assert "add_table" in diff_text and "new_app_table" in diff_text
    assert "remove_table" not in diff_text
    for lg_name in memory.LANGGRAPH_CHECKPOINT_TABLES:
        assert lg_name not in diff_text

    env_text = (API_ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
    assert "alembic_include_object" in env_text
    assert "include_object=alembic_include_object" in env_text

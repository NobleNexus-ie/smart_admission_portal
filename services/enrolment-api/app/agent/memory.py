"""Conversation memory: LangGraph checkpointer keyed by ``thread_id = session_id``.

The checkpointer holds *messages only*. Application data (fields, topic) stays in
the database session and is re-injected every turn, so a lost checkpoint (process
restart) never loses application state. When a thread has no checkpoint yet, it is
seeded once from ``conversation_history`` using proper message objects; there is no
hand-built text transcript.

By default (``AGENT_PERSISTENT_CHECKPOINTER=False``), ``InMemorySaver`` is used.
When ``AGENT_PERSISTENT_CHECKPOINTER=True``, ``init_checkpointer()`` opens a
dedicated ``AsyncConnectionPool`` + ``AsyncPostgresSaver`` for non-shadow turns;
``shadow:`` threads always stay on ``InMemorySaver``. If Postgres is unreachable
or fails during initialization, it logs the exception class only (never the DSN
or credentials) and falls back to ``InMemorySaver``.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.config import get_settings

logger = logging.getLogger(__name__)

SEED_MAX_MESSAGES = 12
RECURSION_LIMIT = 25

LANGGRAPH_CHECKPOINT_TABLES: frozenset[str] = frozenset(
    {
        "checkpoint_migrations",
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
    }
)

_memory_checkpointer: InMemorySaver | None = None
_pg_pool: Any | None = None
_pg_checkpointer: Any | None = None


def alembic_include_object(
    obj: Any,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    """Exclude LangGraph checkpoint tables and their constraints/indexes from Alembic autogenerate."""
    del reflected, compare_to
    if type_ == "table" and name in LANGGRAPH_CHECKPOINT_TABLES:
        return False
    if type_ in {"index", "unique_constraint", "foreign_key_constraint"}:
        table = getattr(obj, "table", None)
        if getattr(table, "name", None) in LANGGRAPH_CHECKPOINT_TABLES:
            return False
    return True


def normalize_postgres_dsn(url: str) -> str:
    """Convert SQLAlchemy/short Postgres URL schemes to ``postgresql://`` for psycopg."""
    for prefix in (
        "postgresql+asyncpg://",
        "postgresql+psycopg://",
        "postgresql+psycopg2://",
        "postgres://",
    ):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    return url


def _get_memory_checkpointer() -> InMemorySaver:
    global _memory_checkpointer
    if _memory_checkpointer is None:
        _memory_checkpointer = InMemorySaver()
    return _memory_checkpointer


def get_checkpointer(*, shadow: bool = False) -> Any:
    """Return the active checkpointer.

    Shadow turns always use ``InMemorySaver`` so shadow traffic never writes to
    Postgres. Non-shadow turns use ``AsyncPostgresSaver`` when
    ``AGENT_PERSISTENT_CHECKPOINTER`` is enabled and initialized; otherwise they
    fall back to ``InMemorySaver``.
    """
    if shadow:
        return _get_memory_checkpointer()
    if get_settings().AGENT_PERSISTENT_CHECKPOINTER and _pg_checkpointer is not None:
        return _pg_checkpointer
    return _get_memory_checkpointer()


async def init_checkpointer(*, dsn: str | None = None) -> bool:
    """Initialize the Postgres-backed checkpointer if enabled.

    Returns ``True`` when the Postgres checkpointer is active, ``False`` when
    disabled or unavailable (in which case callers fall back to ``InMemorySaver``).
    """
    global _pg_pool, _pg_checkpointer
    settings = get_settings()
    if not settings.AGENT_PERSISTENT_CHECKPOINTER:
        return False
    if _pg_checkpointer is not None:
        return True

    pool: Any | None = None
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        conninfo = normalize_postgres_dsn(dsn or settings.DATABASE_URL)
        pool = AsyncConnectionPool(
            conninfo=conninfo,
            min_size=settings.AGENT_CHECKPOINT_POOL_MIN,
            max_size=settings.AGENT_CHECKPOINT_POOL_MAX,
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        timeout = settings.AGENT_CHECKPOINT_CONNECT_TIMEOUT
        await pool.open(wait=True, timeout=timeout)
        async with pool.connection(timeout=timeout) as conn:
            await conn.execute("SELECT 1")

        saver = AsyncPostgresSaver(pool)
        await saver.setup()

        _pg_pool = pool
        _pg_checkpointer = saver
        logger.info("Persistent Postgres checkpointer initialized")
        return True
    except Exception as exc:  # noqa: BLE001
        if pool is not None:
            try:
                await pool.close()
            except Exception:  # noqa: BLE001
                pass
        _pg_pool = None
        _pg_checkpointer = None
        logger.warning(
            "Persistent checkpointer unavailable (%s); falling back to InMemorySaver",
            type(exc).__name__,
        )
        return False


async def close_checkpointer() -> None:
    """Close the Postgres checkpointer pool if open."""
    global _pg_pool, _pg_checkpointer
    pool = _pg_pool
    _pg_pool = None
    _pg_checkpointer = None
    if pool is not None:
        try:
            await pool.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to close persistent checkpointer pool (%s)",
                type(exc).__name__,
            )


def reset_checkpointer() -> None:
    """Drop all in-memory threads and clear cached checkpointer handles."""
    global _memory_checkpointer, _pg_pool, _pg_checkpointer
    _memory_checkpointer = None
    _pg_pool = None
    _pg_checkpointer = None


def thread_config(session_id: UUID | str, *, prefix: str = "") -> dict[str, Any]:
    return {
        "configurable": {"thread_id": f"{prefix}{session_id}"},
        "recursion_limit": RECURSION_LIMIT,
    }


def history_to_messages(
    history: Iterable[dict[str, Any]], limit: int = SEED_MAX_MESSAGES
) -> list[BaseMessage]:
    """Convert stored ``{"role","content"}`` entries into the last ``limit`` messages."""
    out: list[BaseMessage] = []
    for entry in history or []:
        content = str(entry.get("content") or "")
        if not content:
            continue
        role = entry.get("role")
        if role == "user":
            out.append(HumanMessage(content=content))
        elif role == "assistant":
            out.append(AIMessage(content=content))
    return out[-limit:]


async def thread_is_empty(agent: Any, config: dict[str, Any]) -> bool:
    state = await agent.aget_state(config)
    return not (state.values or {}).get("messages")


_EXPIRED_THREADS_SQL = """
SELECT thread_id
FROM checkpoints
WHERE NULLIF(checkpoint->>'ts', '') IS NOT NULL
GROUP BY thread_id
HAVING MAX((checkpoint->>'ts')::timestamptz) < NOW() - make_interval(days => %s)
ORDER BY thread_id
"""


async def _count_table_rows(cur: Any, table: str, thread_ids: list[str] | None = None) -> int:
    if thread_ids is None:
        await cur.execute(f"SELECT COUNT(*) AS cnt FROM {table}")
    else:
        await cur.execute(
            f"SELECT COUNT(*) AS cnt FROM {table} WHERE thread_id = ANY(%s)",
            (thread_ids,),
        )
    row = await cur.fetchone()
    if row is None:
        return 0
    return int(row["cnt"] if isinstance(row, dict) else row[0])


async def cleanup_old_checkpoints(
    *,
    retention_days: int | None = None,
    delete: bool = False,
    dsn: str | None = None,
    pool: Any | None = None,
    saver: Any | None = None,
) -> dict[str, Any]:
    """Inspect and optionally delete LangGraph checkpoint threads older than ``retention_days``.

    Defaults to dry-run (``delete=False``): counts only, no rows modified.
    """
    settings = get_settings()
    days = settings.AGENT_CHECKPOINT_RETENTION_DAYS if retention_days is None else int(retention_days)
    if days < 0:
        raise ValueError("retention_days must be non-negative")

    owns_pool = False
    active_pool = pool
    active_saver = saver

    try:
        if active_pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import AsyncConnectionPool

            conninfo = normalize_postgres_dsn(dsn or settings.DATABASE_URL)
            active_pool = AsyncConnectionPool(
                conninfo=conninfo,
                min_size=1,
                max_size=2,
                open=False,
                kwargs={
                    "autocommit": True,
                    "prepare_threshold": 0,
                    "row_factory": dict_row,
                },
            )
            await active_pool.open(wait=True, timeout=settings.AGENT_CHECKPOINT_CONNECT_TIMEOUT)
            owns_pool = True

        if active_saver is None:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            active_saver = AsyncPostgresSaver(active_pool)

        async with active_pool.connection(timeout=settings.AGENT_CHECKPOINT_CONNECT_TIMEOUT) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT COUNT(DISTINCT thread_id) AS cnt FROM checkpoints")
                total_row = await cur.fetchone()
                total_threads = int(
                    (total_row["cnt"] if isinstance(total_row, dict) else total_row[0])
                    if total_row is not None
                    else 0
                )

                await cur.execute(_EXPIRED_THREADS_SQL, (days,))
                expired_rows = await cur.fetchall()
                expired_thread_ids = [
                    str(r["thread_id"] if isinstance(r, dict) else r[0])
                    for r in expired_rows
                ]

                expired_checkpoints = 0
                expired_blobs = 0
                expired_writes = 0
                if expired_thread_ids:
                    expired_checkpoints = await _count_table_rows(cur, "checkpoints", expired_thread_ids)
                    expired_blobs = await _count_table_rows(cur, "checkpoint_blobs", expired_thread_ids)
                    expired_writes = await _count_table_rows(cur, "checkpoint_writes", expired_thread_ids)

        deleted_threads = 0
        if delete and expired_thread_ids:
            for tid in expired_thread_ids:
                await active_saver.adelete_thread(tid)
                deleted_threads += 1

        return {
            "dry_run": not delete,
            "retention_days": days,
            "total_threads": total_threads,
            "expired_threads": len(expired_thread_ids),
            "expired_checkpoints": expired_checkpoints,
            "expired_blobs": expired_blobs,
            "expired_writes": expired_writes,
            "deleted_threads": deleted_threads,
        }
    finally:
        if owns_pool and active_pool is not None:
            try:
                await active_pool.close()
            except Exception:  # noqa: BLE001
                pass

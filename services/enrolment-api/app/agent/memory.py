"""Conversation memory: LangGraph checkpointer keyed by ``thread_id = session_id``.

The checkpointer holds *messages only*. Application data (fields, topic) stays in
the database session and is re-injected every turn, so a lost checkpoint (process
restart) never loses application state. When a thread has no checkpoint yet, it is
seeded once from ``conversation_history`` using proper message objects; there is no
hand-built text transcript.

``InMemorySaver`` is process-local. Swap ``get_checkpointer`` for a Postgres saver
(design doc phase 4) without touching callers.
"""
from __future__ import annotations

from typing import Any, Iterable
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

SEED_MAX_MESSAGES = 12
RECURSION_LIMIT = 25

_checkpointer: InMemorySaver | None = None


def get_checkpointer() -> InMemorySaver:
    global _checkpointer
    if _checkpointer is None:
        _checkpointer = InMemorySaver()
    return _checkpointer


def reset_checkpointer() -> None:
    """Drop all threads (tests / explicit session reset)."""
    global _checkpointer
    _checkpointer = None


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

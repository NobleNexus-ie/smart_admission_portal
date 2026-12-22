"""Isolated evaluation runner for the VedaAcademy parent chatbot.

Replays dataset cases through the real FastAPI chatbot router and
ChatbotService using a fresh isolated in-memory fake DB session per case.
Supports two clearly separated modes:
  - backend_compliance: controlled candidate extraction to test deterministic
    validation, state preservation, and backend-derived completion/transitions.
  - real_provider: real _call_llm provider pipeline (requires --confirm-live
    for live API calls, or a mocked call_langchain_override in tests).
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import copy
import gc
import inspect
import json
import logging
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar
from uuid import uuid4

import httpx
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from app.config import get_settings
from app.database import get_db
from app.deps import get_current_parent
from app.routers import chatbot as chatbot_router
from app.services import chatbot_observability, chatbot_service
from app.utils.errors import AppError, app_error_handler, validation_exception_handler
from evals.dataset_loader import (
    DATASET_VERSION,
    DEFAULT_DATASET_PATH,
    EVALUATOR_VERSION,
    collect_dependency_versions,
    compute_prompt_hash,
    get_source_revision,
    partition_dataset,
)

PERSISTENCE_BACKEND = "in_memory_fake_db"
PERSISTENCE_NOTE = (
    "Persistence is verified against an isolated in-memory fake DB session "
    "(IsolatedChatDB/IsolatedChatSession), not PostgreSQL."
)


class EvalMode(str, Enum):
    """Execution mode for chatbot evaluation runs."""

    BACKEND_COMPLIANCE = "backend_compliance"
    REAL_PROVIDER = "real_provider"


@dataclass(frozen=True)
class ProviderAttempt:
    """Ordered record of one extraction provider or fallback stage attempt."""

    stage: str
    provider: str
    model: str
    succeeded: bool
    failure_category: str | None = None
    fallback_reason: str | None = None


@dataclass(frozen=True)
class EvalRunMetadata:
    """Provenance metadata recorded for every evaluation run."""

    mode: str
    code_revision: str
    prompt_hash: str
    configured_primary_model: str
    configured_fallback_model: str
    dependency_versions: dict[str, str]
    dataset_version: str
    dataset_sha256: str
    evaluator_version: str
    persistence_backend: str = PERSISTENCE_BACKEND
    persistence_note: str = PERSISTENCE_NOTE
    timestamp_utc: str = ""


@dataclass
class CaseRunResult:
    """Structured backend capture from replaying one dataset case."""

    case_id: str
    mode: str
    status_code: int
    response_text: str
    topic_before: str
    topic_after: str
    status_before: str
    status_after: str
    state_before: dict[str, Any]
    state_after: dict[str, Any]
    raw_db_application_data_after: dict[str, Any]
    missing_mandatory: list[str]
    missing_optional: list[str]
    extracted_candidates: dict[str, Any]
    accepted_fields: dict[str, Any]
    rejected_fields: dict[str, str]
    validation_reasons: dict[str, str]
    required_checks: list[dict[str, Any]]
    state_transitions: list[tuple[str, str]]
    provider_attempts: list[ProviderAttempt]
    final_provider: str | None
    llm_called: bool
    llm_claimed_topic_complete: bool | None
    prior_turn_results: list[dict[str, Any]] = field(default_factory=list)
    persistence_backend: str = PERSISTENCE_BACKEND
    db_flush_count: int = 0


def normalize_record_input(record: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized input dict for v1 or v2 evaluation records.

    For v2 records carrying ``initial_state`` (either at the top level or under
    ``record['input']``), normalizes ``initial_state['needs_confirmation']`` to
    ``dict[str, dict]`` on a copy and maps fields, saved_children, and
    pending_confirmation into ``application_data``.
    """
    from evals.langsmith_experiments import normalize_needs_confirmation

    raw_input = record.get("input") if isinstance(record.get("input"), dict) else None
    has_top_v2 = isinstance(record.get("initial_state"), dict)
    has_nested_v2 = isinstance(raw_input, dict) and isinstance(raw_input.get("initial_state"), dict)
    if not has_top_v2 and not has_nested_v2:
        return copy.deepcopy(raw_input) if raw_input is not None else {}

    src = raw_input if has_nested_v2 and raw_input is not None else record
    initial_state = copy.deepcopy(src.get("initial_state") or {})
    pending_raw = initial_state.get("pending_confirmation")
    normalized_needs = normalize_needs_confirmation(
        initial_state.get("needs_confirmation"),
        pending_raw,
    )
    initial_state["needs_confirmation"] = normalized_needs

    app_data = copy.deepcopy(initial_state.get("fields") or {})
    if "saved_children" in initial_state:
        saved_children = initial_state.get("saved_children") or []
        mapped_children: list[dict[str, Any]] = []
        for idx, item in enumerate(saved_children):
            if isinstance(item, dict):
                mapped_children.append(copy.deepcopy(item))
            elif isinstance(item, str) and item.strip():
                mapped_children.append({"id": f"saved-child-{idx + 1}", "name": item.strip()})
        app_data["_children"] = mapped_children

    if isinstance(pending_raw, dict):
        app_data["_pending_confirmation"] = copy.deepcopy(pending_raw)
    elif normalized_needs:
        first_entry = next(
            (v for v in normalized_needs.values() if isinstance(v, dict) and v.get("field")),
            None,
        )
        if first_entry is not None:
            app_data["_pending_confirmation"] = copy.deepcopy(first_entry)

    return {
        "user_message": src.get("user_message", ""),
        "current_topic": initial_state.get("current_topic", "student_details"),
        "application_data": app_data,
        "conversation_history": copy.deepcopy(src.get("conversation_history") or []),
        "status": src.get("status", "active"),
        "prior_turns": copy.deepcopy(src.get("prior_turns") or []),
        "initial_state": initial_state,
    }


logger = logging.getLogger(__name__)
_T = TypeVar("_T")
_PENDING_CLEANUP_TASKS: set[asyncio.Task[Any]] = set()
_EVAL_LOOP_STATE = threading.local()
_EVAL_SCOPE_LOCK = threading.Lock()
_ACTIVE_SCOPE_DEPTH = 0
_SCOPE_LOOPS: dict[int, asyncio.AbstractEventLoop] = {}


def _is_aclose_coro(coro: Any) -> bool:
    if coro is None:
        return False
    qualname = str(getattr(coro, "__qualname__", "") or "")
    name = str(getattr(coro, "__name__", "") or "")
    return "aclose" in qualname or "aclose" in name


def _eval_loop_exception_handler(
    loop: asyncio.AbstractEventLoop,
    context: dict[str, Any],
) -> None:
    """Suppress orphaned AsyncClient.aclose() RuntimeError('Event loop is closed')."""
    exc = context.get("exception")
    if isinstance(exc, RuntimeError) and "event loop is closed" in str(exc).lower():
        future = context.get("future")
        coro = None
        if future is not None and hasattr(future, "get_coro"):
            try:
                coro = future.get_coro()
            except Exception:
                coro = None
        msg = str(context.get("message", "") or "").lower()
        if (
            _is_aclose_coro(coro)
            or "aclose" in msg
            or (future is not None and "aclose" in repr(future).lower())
        ):
            logger.debug("Suppressed orphaned aclose() error on closed loop: %s", exc)
            return
    loop.default_exception_handler(context)


def _get_existing_eval_loop() -> asyncio.AbstractEventLoop | None:
    loop = getattr(_EVAL_LOOP_STATE, "loop", None)
    if loop is None or loop.is_closed():
        return None
    return loop


def _get_or_create_eval_loop() -> asyncio.AbstractEventLoop:
    loop = _get_existing_eval_loop()
    if loop is None:
        loop = asyncio.new_event_loop()
        loop.set_exception_handler(_eval_loop_exception_handler)
        _EVAL_LOOP_STATE.loop = loop
    with _EVAL_SCOPE_LOCK:
        if _ACTIVE_SCOPE_DEPTH > 0:
            _SCOPE_LOOPS[threading.get_ident()] = loop
    asyncio.set_event_loop(loop)
    return loop


async def aclose_llm_client(llm: Any, *, _seen: set[int] | None = None) -> None:
    """Close an LLM wrapper and its nested async HTTP/SDK clients while a loop is open."""
    if llm is None:
        return
    seen = _seen if _seen is not None else set()

    root_async = getattr(llm, "root_async_client", None)
    async_client = getattr(llm, "async_client", None)
    sync_or_genai_client = getattr(llm, "client", None)

    candidates = [
        getattr(root_async, "_client", None) if root_async is not None else None,
        root_async,
        getattr(llm, "http_async_client", None),
        getattr(async_client, "_client", None) if async_client is not None else None,
        async_client,
        getattr(sync_or_genai_client, "aio", None) if sync_or_genai_client is not None else None,
        getattr(sync_or_genai_client, "_api_client", None) if sync_or_genai_client is not None else None,
        llm,
    ]

    for target in candidates:
        if target is None:
            continue
        obj_id = id(target)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        if getattr(target, "is_closed", False):
            continue
        aclose = getattr(target, "aclose", None)
        if callable(aclose):
            try:
                res = aclose()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.debug("Ignoring error during aclose() of %s: %s", type(target).__name__, exc)
            continue
        close = getattr(target, "close", None)
        if callable(close) and inspect.iscoroutinefunction(close):
            try:
                await close()
            except Exception as exc:
                logger.debug("Ignoring error during async close() of %s: %s", type(target).__name__, exc)


async def aclose_langchain_llm_cache() -> int:
    """Clear chatbot_service._LANGCHAIN_LLM_CACHE and await aclose() on cached clients."""
    cache = getattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", None)
    if not isinstance(cache, dict):
        return 0
    items = list(cache.values())
    count = len(items)
    cache.clear()
    seen: set[int] = set()
    for llm in items:
        await aclose_llm_client(llm, _seen=seen)
    return count


async def drain_async_client_cleanups(*, timeout: float = 5.0) -> None:
    """Finalize and await any pending aclose() tasks scheduled on the current loop."""
    loop = asyncio.get_running_loop()
    current = asyncio.current_task(loop)
    gc.collect()
    await asyncio.sleep(0)

    targets: list[asyncio.Task[Any]] = []
    for task in asyncio.all_tasks(loop):
        if task is current or task.done():
            continue
        coro = None
        try:
            coro = task.get_coro()
        except Exception:
            coro = None
        if task in _PENDING_CLEANUP_TASKS or _is_aclose_coro(coro):
            targets.append(task)

    if targets:
        try:
            await asyncio.wait_for(
                asyncio.gather(*targets, return_exceptions=True),
                timeout=timeout,
            )
        except Exception as exc:
            logger.debug("Ignoring error while draining async client cleanups: %s", exc)


async def _shutdown_eval_loop_async() -> None:
    await aclose_langchain_llm_cache()
    await drain_async_client_cleanups()
    gc.collect()
    await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    current = asyncio.current_task(loop)
    remaining = [t for t in asyncio.all_tasks(loop) if t is not current and not t.done()]
    for task in remaining:
        task.cancel()
    if remaining:
        await asyncio.gather(*remaining, return_exceptions=True)


def clear_langchain_llm_cache() -> int:
    """Clear chatbot_service._LANGCHAIN_LLM_CACHE and close cached async clients safely."""
    cache = getattr(chatbot_service, "_LANGCHAIN_LLM_CACHE", None)
    if not isinstance(cache, dict):
        return 0
    items = list(cache.values())
    count = len(items)
    cache.clear()
    if not items:
        return 0

    async def _close_items(llms: list[Any]) -> None:
        seen: set[int] = set()
        for llm in llms:
            await aclose_llm_client(llm, _seen=seen)

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if running_loop is not None and not running_loop.is_closed():
        task = running_loop.create_task(_close_items(items))
        _PENDING_CLEANUP_TASKS.add(task)
        task.add_done_callback(_PENDING_CLEANUP_TASKS.discard)
        return count

    eval_loop = _get_existing_eval_loop()
    if eval_loop is not None and not eval_loop.is_running():
        try:
            eval_loop.run_until_complete(_close_items(items))
        except Exception as exc:
            logger.debug("Ignoring error closing cached LLM clients on eval loop: %s", exc)
        return count

    del items
    gc.collect()
    return count


def _close_specific_eval_loop(loop: asyncio.AbstractEventLoop | None, *, is_current_thread: bool = False) -> None:
    if loop is None or loop.is_closed():
        return

    if loop.is_running():
        task = loop.create_task(aclose_langchain_llm_cache())
        _PENDING_CLEANUP_TASKS.add(task)
        task.add_done_callback(_PENDING_CLEANUP_TASKS.discard)
        return

    try:
        loop.run_until_complete(_shutdown_eval_loop_async())
    except Exception as exc:
        logger.debug("Ignoring error during eval loop async shutdown: %s", exc)
    try:
        loop.run_until_complete(loop.shutdown_asyncgens())
    except Exception as exc:
        logger.debug("Ignoring error during shutdown_asyncgens: %s", exc)
    if hasattr(loop, "shutdown_default_executor"):
        try:
            loop.run_until_complete(loop.shutdown_default_executor())
        except Exception as exc:
            logger.debug("Ignoring error during shutdown_default_executor: %s", exc)
    if is_current_thread:
        try:
            asyncio.set_event_loop(None)
        except Exception:
            pass
    try:
        loop.close()
    except Exception as exc:
        logger.debug("Ignoring error closing eval loop: %s", exc)


def close_eval_loop() -> None:
    """Drain async client cleanups and close the current thread's persistent eval loop."""
    current_tid = threading.get_ident()
    loop = getattr(_EVAL_LOOP_STATE, "loop", None)
    _EVAL_LOOP_STATE.loop = None
    with _EVAL_SCOPE_LOCK:
        tracked = _SCOPE_LOOPS.pop(current_tid, None)
    target = loop if loop is not None else tracked

    if target is None or target.is_closed():
        clear_langchain_llm_cache()
        return

    _close_specific_eval_loop(target, is_current_thread=True)


def _close_all_scope_loops() -> None:
    global _ACTIVE_SCOPE_DEPTH
    current_tid = threading.get_ident()
    with _EVAL_SCOPE_LOCK:
        loops = dict(_SCOPE_LOOPS)
        _SCOPE_LOOPS.clear()
        _ACTIVE_SCOPE_DEPTH = 0

    current_loop = getattr(_EVAL_LOOP_STATE, "loop", None)
    _EVAL_LOOP_STATE.loop = None
    if current_loop is not None:
        loops[current_tid] = current_loop

    if not loops:
        clear_langchain_llm_cache()
        return

    for tid, loop in loops.items():
        _close_specific_eval_loop(loop, is_current_thread=(tid == current_tid))


@contextmanager
def eval_loop_scope():
    """Keep persistent event loops open per thread for the duration of an eval run.

    ``langsmith.evaluate(..., max_concurrency=1)`` runs targets inside a worker thread
    rather than the caller thread, so ``_ACTIVE_SCOPE_DEPTH`` lets worker threads
    reuse one persistent loop each and closes all tracked loops when the outermost
    scope exits.
    """
    global _ACTIVE_SCOPE_DEPTH
    depth = int(getattr(_EVAL_LOOP_STATE, "depth", 0))
    _EVAL_LOOP_STATE.depth = depth + 1
    with _EVAL_SCOPE_LOCK:
        _ACTIVE_SCOPE_DEPTH += 1
    try:
        yield _get_or_create_eval_loop()
    finally:
        next_depth = max(0, int(getattr(_EVAL_LOOP_STATE, "depth", 1)) - 1)
        _EVAL_LOOP_STATE.depth = next_depth
        should_close_all = False
        with _EVAL_SCOPE_LOCK:
            _ACTIVE_SCOPE_DEPTH = max(0, _ACTIVE_SCOPE_DEPTH - 1)
            if _ACTIVE_SCOPE_DEPTH == 0:
                should_close_all = True
        if should_close_all:
            _close_all_scope_loops()


def run_in_eval_loop(coro: Awaitable[_T]) -> _T:
    """Run a coroutine on the current thread's persistent eval event loop."""
    with _EVAL_SCOPE_LOCK:
        in_scope = _ACTIVE_SCOPE_DEPTH > 0
    if int(getattr(_EVAL_LOOP_STATE, "depth", 0)) > 0 or in_scope:
        return _get_or_create_eval_loop().run_until_complete(coro)
    with eval_loop_scope():
        return _get_or_create_eval_loop().run_until_complete(coro)


atexit.register(_close_all_scope_loops)


def log_eval_progress(
    *,
    label: str,
    index: int,
    total: int,
    case_id: str,
    row_elapsed_s: float,
    total_elapsed_s: float,
    status: str = "",
    detail: str = "",
    stream: Any | None = None,
) -> str:
    """Emit a single concise progress line to stderr (never stdout) and return it."""
    parts = [
        f"[eval:{label}]",
        f"{index}/{total}",
        f"case={case_id}",
        f"row={row_elapsed_s:.2f}s",
        f"elapsed={total_elapsed_s:.1f}s",
    ]
    if status:
        parts.append(f"status={status}")
    if detail:
        parts.append(detail)
    line = " ".join(parts)
    out = stream if stream is not None else sys.stderr
    print(line, file=out, flush=True)
    return line


def log_eval_phase(message: str, *, stream: Any | None = None) -> str:
    """Emit a concise eval phase marker line to stderr (never stdout) and return it."""
    line = f"[eval] {message}"
    out = stream if stream is not None else sys.stderr
    print(line, file=out, flush=True)
    return line


class IsolatedChatSession:
    """Fresh per-case session mirroring ChatbotSession attributes."""

    def __init__(self, record: dict[str, Any]) -> None:
        source = normalize_record_input(record)
        self.id = uuid4()
        self.parent_id = uuid4()
        self.current_topic = source.get("current_topic", "student_details")
        self.application_data = copy.deepcopy(source.get("application_data", {}))
        self.conversation_history = copy.deepcopy(source.get("conversation_history", []))
        self.status = source.get("status", "active")
        self.created_at = datetime.now(timezone.utc)
        self.updated_at = datetime.now(timezone.utc)


class _EmptyScalars:
    def all(self) -> list[Any]:
        return []


class IsolatedChatDB:
    """Isolated in-memory fake DB holding exactly one case's ChatbotSession."""

    def __init__(self, session: IsolatedChatSession) -> None:
        self.session = session
        self.flush_count = 0
        self.commit_count = 0
        self.added: list[Any] = []

    async def scalar(self, _statement: Any) -> IsolatedChatSession:
        return self.session

    async def scalars(self, _statement: Any) -> _EmptyScalars:
        return _EmptyScalars()

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flush_count += 1

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        return None


def controlled_candidates_for(record: dict[str, Any]) -> dict[str, Any]:
    """Build controlled candidate extractions for backend_compliance mode.

    Includes adversarial candidates on ambiguous/invented-value cases so
    backend validation and rejection paths are exercised rather than skipped.
    """
    expected = record.get("expected", {})
    raw_expected = copy.deepcopy(
        expected.get("candidate_fields")
        if "candidate_fields" in expected
        else expected.get("expected_fields_delta", {})
    )
    candidates: dict[str, Any] = {
        key: value
        for key, value in raw_expected.items()
        if value is not None
        and not (isinstance(value, str) and value.startswith(("conflicting_", "ambiguous_")))
    }
    adversarial: dict[str, dict[str, Any]] = {
        "PC012": {"date_of_birth": "2021-01-01"},
        "PC013": {"date_of_birth": "2015-03-01"},
        "PC022": {"gender": "Female"},
        "PC027": {"grade_applying_for": "Grade 5"},
        "PC029": {"grade_applying_for": "Grade 10"},
        "PC038": {"emergency_contact_name": "Mother"},
        "PC045": {"date_of_birth": "2015-03-16"},
        "PC053": {"date_of_birth": "2015-03-15"},
    }
    candidates.update(adversarial.get(record.get("id", ""), {}))
    return candidates


def build_eval_metadata(
    *,
    mode: EvalMode | str,
    dataset_sha256: str = "",
    dataset_version: str = DATASET_VERSION,
    evaluator_version: str = EVALUATOR_VERSION,
) -> EvalRunMetadata:
    """Assemble provenance metadata without reading .env directly or exposing keys."""
    settings = get_settings()
    resolved_mode = EvalMode(mode).value
    return EvalRunMetadata(
        mode=resolved_mode,
        code_revision=get_source_revision(),
        prompt_hash=compute_prompt_hash(chatbot_service),
        configured_primary_model=settings.LLM_MODEL,
        configured_fallback_model=settings.LLM_FALLBACK_MODEL,
        dependency_versions=collect_dependency_versions(),
        dataset_version=dataset_version,
        dataset_sha256=dataset_sha256,
        evaluator_version=evaluator_version,
        persistence_backend=PERSISTENCE_BACKEND,
        persistence_note=PERSISTENCE_NOTE,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


class _TurnCapture:
    """Per-turn mutable capture populated by non-invasive service wrappers."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.llm_called: bool = False
        self.llm_claimed_topic_complete: bool | None = None
        self.extracted_candidates: dict[str, Any] = {}
        self.rejected_fields: dict[str, str] = {}
        self.validation_reasons: dict[str, str] = {}
        self.required_checks: list[dict[str, Any]] = []
        self.state_transitions: list[tuple[str, str]] = []
        self.provider_attempts: list[ProviderAttempt] = []
        self.final_provider: str | None = None


class ChatbotEvalRunner:
    """Replays evaluation cases through the real chatbot FastAPI router."""

    def __init__(
        self,
        *,
        mode: EvalMode | str = EvalMode.BACKEND_COMPLIANCE,
        confirm_live: bool = False,
        candidate_provider: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        call_langchain_override: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        disable_langsmith_tracing: bool = True,
    ) -> None:
        self.mode = EvalMode(mode)
        self.confirm_live = bool(confirm_live)
        self.candidate_provider = candidate_provider or controlled_candidates_for
        self.call_langchain_override = call_langchain_override
        self.disable_langsmith_tracing = disable_langsmith_tracing

        if (
            self.mode == EvalMode.REAL_PROVIDER
            and self.call_langchain_override is None
            and not self.confirm_live
        ):
            raise RuntimeError(
                "real_provider mode requires explicit confirm_live=True (--confirm-live) "
                "to prevent accidental live LLM API calls."
            )

    def _build_app(self, db: IsolatedChatDB) -> FastAPI:
        app = FastAPI()
        app.include_router(chatbot_router.router, prefix="/api/v1")
        app.add_exception_handler(AppError, app_error_handler)
        app.add_exception_handler(RequestValidationError, validation_exception_handler)

        async def provide_db() -> IsolatedChatDB:
            return db

        async def provide_parent() -> dict[str, str]:
            return {"sub": str(db.session.parent_id), "role": "parent"}

        app.dependency_overrides[get_db] = provide_db
        app.dependency_overrides[get_current_parent] = provide_parent
        return app

    @contextmanager
    def _instrument_services(
        self,
        capture: _TurnCapture,
        controlled_candidates_ref: dict[str, dict[str, Any]],
    ):
        """Wrap chatbot_service observability hooks temporarily and restore in finally."""
        originals = {
            "trace_validated_merge": chatbot_service.trace_validated_merge,
            "_rejection_message": chatbot_service._rejection_message,
            "trace_required_fields": chatbot_service.trace_required_fields,
            "trace_state_transition": chatbot_service.trace_state_transition,
            "trace_rule_based_fallback": chatbot_service.trace_rule_based_fallback,
            "record_chatbot_execution": chatbot_service.record_chatbot_execution,
            "_call_llm": chatbot_service._call_llm,
            "_call_langchain": chatbot_service._call_langchain,
            "_langsmith_client": chatbot_observability._langsmith_client,
        }

        eval_tracing_token = None
        if self.disable_langsmith_tracing:
            chatbot_observability._langsmith_client = lambda: None
            eval_tracing_token = chatbot_observability._EVAL_TRACING_ACTIVE.set(False)

        async def wrapped_call_llm(
            messages: list[dict[str, str]], **kwargs: Any
        ) -> dict[str, Any]:
            capture.llm_called = True
            result = await originals["_call_llm"](messages, **kwargs)
            if isinstance(result, dict):
                capture.extracted_candidates = copy.deepcopy(
                    result.get("extracted_fields") or {}
                )
                capture.llm_claimed_topic_complete = result.get("topic_complete")
            return result

        def wrapped_trace_validated_merge(merge, current, candidates, **kwargs):
            updated, rejected = originals["trace_validated_merge"](
                merge, current, candidates, **kwargs
            )
            for field_name, (raw_val, reason) in (rejected or {}).items():
                capture.rejected_fields[field_name] = str(raw_val)
                capture.validation_reasons[field_name] = str(reason)
            return updated, rejected

        def wrapped_rejection_message(key: str, raw_value: str, reason: str | None = None) -> str:
            if key not in capture.rejected_fields:
                capture.rejected_fields[key] = str(raw_value)
            if reason and key not in capture.validation_reasons:
                capture.validation_reasons[key] = str(reason)
            elif key not in capture.validation_reasons:
                capture.validation_reasons[key] = "invalid_value"
            return originals["_rejection_message"](key, raw_value, reason)

        def wrapped_trace_required_fields(required_complete, application_data, required):
            complete = originals["trace_required_fields"](
                required_complete, application_data, required
            )
            missing = sorted(
                f for f in required if not required_complete(application_data, {f})
            )
            capture.required_checks.append({
                "required": sorted(required),
                "missing": missing,
                "complete": bool(complete),
            })
            return complete

        def wrapped_trace_state_transition(from_topic: str, to_topic: str) -> None:
            capture.state_transitions.append((from_topic, to_topic))
            return originals["trace_state_transition"](from_topic, to_topic)

        langchain_target = self.call_langchain_override or originals["_call_langchain"]

        async def wrapped_call_langchain(
            messages: list[dict[str, str]], provider: str | None = None
        ) -> dict[str, Any]:
            selected = provider or "openai"
            stage = (
                "gemini_attempt"
                if selected in {"google", "google_genai"}
                else "openai_attempt"
            )
            model = chatbot_observability._provider_model(selected)
            try:
                result = await langchain_target(messages, selected)
            except Exception as exc:
                category = chatbot_service._provider_failure_category(exc)
                capture.provider_attempts.append(
                    ProviderAttempt(
                        stage=stage,
                        provider=selected,
                        model=model,
                        succeeded=False,
                        failure_category=category,
                    )
                )
                raise
            capture.provider_attempts.append(
                ProviderAttempt(
                    stage=stage,
                    provider=selected,
                    model=model,
                    succeeded=True,
                )
            )
            return result

        async def wrapped_trace_rule_based_fallback(
            fallback,
            messages,
            *,
            reason: str,
            failure_category: str | None = None,
            failed_provider: str | None = None,
            failed_model: str | None = None,
        ):
            result = await originals["trace_rule_based_fallback"](
                fallback,
                messages,
                reason=reason,
                failure_category=failure_category,
                failed_provider=failed_provider,
                failed_model=failed_model,
            )
            capture.provider_attempts.append(
                ProviderAttempt(
                    stage="rule_based_fallback",
                    provider="fallback",
                    model="rule-based",
                    succeeded=True,
                    failure_category=failure_category,
                    fallback_reason=reason,
                )
            )
            return result

        def wrapped_record_chatbot_execution(
            *,
            final_provider: str,
            execution_status: str,
            provider_failures: list[dict[str, str]] | None = None,
            fallback_depth: int = 0,
            fallback_reason: str | None = None,
        ) -> None:
            capture.final_provider = final_provider
            return originals["record_chatbot_execution"](
                final_provider=final_provider,
                execution_status=execution_status,
                provider_failures=provider_failures,
                fallback_depth=fallback_depth,
                fallback_reason=fallback_reason,
            )

        async def controlled_call_llm(
            _messages: list[dict[str, str]], **_kwargs: Any
        ) -> dict[str, Any]:
            capture.llm_called = True
            capture.provider_attempts.append(
                ProviderAttempt(
                    stage="controlled_candidate_stub",
                    provider="controlled_stub",
                    model="controlled-candidate-stub",
                    succeeded=True,
                )
            )
            capture.final_provider = "controlled_stub"
            extracted = copy.deepcopy(controlled_candidates_ref["current"])
            capture.extracted_candidates = extracted
            capture.llm_claimed_topic_complete = True
            return {
                "message": "The model says the section is complete.",
                "extracted_fields": extracted,
                "topic_complete": True,
            }

        chatbot_service.trace_validated_merge = wrapped_trace_validated_merge
        chatbot_service._rejection_message = wrapped_rejection_message
        chatbot_service.trace_required_fields = wrapped_trace_required_fields
        chatbot_service.trace_state_transition = wrapped_trace_state_transition
        chatbot_service.trace_rule_based_fallback = wrapped_trace_rule_based_fallback
        chatbot_service.record_chatbot_execution = wrapped_record_chatbot_execution

        if self.mode == EvalMode.BACKEND_COMPLIANCE:
            chatbot_service._call_llm = controlled_call_llm
        else:
            chatbot_service._call_llm = wrapped_call_llm
            chatbot_service._call_langchain = wrapped_call_langchain

        try:
            yield
        finally:
            if eval_tracing_token is not None:
                chatbot_observability._EVAL_TRACING_ACTIVE.reset(eval_tracing_token)
            for attr, original in originals.items():
                if attr == "_langsmith_client":
                    chatbot_observability._langsmith_client = original
                else:
                    setattr(chatbot_service, attr, original)

    async def run_case_async(self, record: dict[str, Any]) -> CaseRunResult:
        """Replay a single dataset case against an isolated DB/session."""
        case_id = record["id"]
        source_input = normalize_record_input(record)
        session = IsolatedChatSession(record)
        db = IsolatedChatDB(session)
        app = self._build_app(db)

        capture = _TurnCapture()
        controlled_ref: dict[str, dict[str, Any]] = {
            "current": self.candidate_provider(record)
            if self.mode == EvalMode.BACKEND_COMPLIANCE
            else {}
        }
        prior_turn_results: list[dict[str, Any]] = []

        try:
            with self._instrument_services(capture, controlled_ref):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://eval-test",
                ) as client:
                    for turn in source_input.get("prior_turns") or []:
                        capture.reset()
                        if isinstance(turn, dict):
                            turn_msg = turn.get("user_message", "")
                            if self.mode == EvalMode.BACKEND_COMPLIANCE:
                                controlled_ref["current"] = copy.deepcopy(
                                    turn.get("controlled_candidates", {})
                                )
                        else:
                            turn_msg = str(turn)
                            if self.mode == EvalMode.BACKEND_COMPLIANCE:
                                controlled_ref["current"] = {}

                        prior_resp = await client.post(
                            "/api/v1/chatbot/respond",
                            json={"session_id": str(session.id), "message": turn_msg},
                        )
                        prior_payload = (
                            prior_resp.json()
                            if "application/json" in prior_resp.headers.get("content-type", "")
                            else {}
                        )
                        prior_turn_results.append({
                            "user_message": turn_msg,
                            "status_code": prior_resp.status_code,
                            "topic_after": session.current_topic,
                            "state_after": copy.deepcopy(
                                chatbot_service._app_fields(session.application_data or {})
                            ),
                            "response_text": prior_payload.get("message", ""),
                        })

                    if self.mode == EvalMode.BACKEND_COMPLIANCE:
                        controlled_ref["current"] = self.candidate_provider(record)

                    capture.reset()
                    topic_before = session.current_topic
                    status_before = session.status
                    state_before = copy.deepcopy(
                        chatbot_service._app_fields(session.application_data or {})
                    )

                    response = await client.post(
                        "/api/v1/chatbot/respond",
                        json={
                            "session_id": str(session.id),
                            "message": source_input.get("user_message", ""),
                        },
                    )
        finally:
            await aclose_langchain_llm_cache()
            await drain_async_client_cleanups()

        payload = (
            response.json()
            if "application/json" in response.headers.get("content-type", "")
            else {}
        )
        # Read validated state directly from the isolated DB session rather than
        # trusting conversational wording.
        state_after = copy.deepcopy(
            chatbot_service._app_fields(session.application_data or {})
        )
        missing_mandatory, missing_optional = chatbot_service._get_missing_fields(state_after)

        accepted_fields: dict[str, Any] = {}
        for field_name, val in state_after.items():
            if state_before.get(field_name) != val:
                accepted_fields[field_name] = val
            elif (
                field_name in capture.extracted_candidates
                and capture.extracted_candidates[field_name] is not None
                and field_name not in capture.rejected_fields
            ):
                accepted_fields[field_name] = val

        return CaseRunResult(
            case_id=case_id,
            mode=self.mode.value,
            status_code=response.status_code,
            response_text=str(payload.get("message", "")),
            topic_before=topic_before,
            topic_after=session.current_topic,
            status_before=status_before,
            status_after=session.status,
            state_before=state_before,
            state_after=state_after,
            raw_db_application_data_after=copy.deepcopy(session.application_data or {}),
            missing_mandatory=missing_mandatory,
            missing_optional=missing_optional,
            extracted_candidates=capture.extracted_candidates,
            accepted_fields=accepted_fields,
            rejected_fields=capture.rejected_fields,
            validation_reasons=capture.validation_reasons,
            required_checks=capture.required_checks,
            state_transitions=capture.state_transitions,
            provider_attempts=capture.provider_attempts,
            final_provider=capture.final_provider,
            llm_called=capture.llm_called,
            llm_claimed_topic_complete=capture.llm_claimed_topic_complete,
            prior_turn_results=prior_turn_results,
            persistence_backend=PERSISTENCE_BACKEND,
            db_flush_count=db.flush_count,
        )

    def run_case(self, record: dict[str, Any]) -> CaseRunResult:
        """Synchronous convenience wrapper for run_case_async."""
        return run_in_eval_loop(self.run_case_async(record))

    def run_dataset(
        self,
        records: list[dict[str, Any]] | None = None,
        *,
        dataset_path: Path = DEFAULT_DATASET_PATH,
        progress_label: str | None = None,
    ) -> tuple[EvalRunMetadata, list[CaseRunResult]]:
        """Run all provided cases (default: the 39 confirmed-safe cases)."""
        partition = partition_dataset(dataset_path)
        selected_records = records if records is not None else partition.confirmed_safe
        metadata = build_eval_metadata(
            mode=self.mode,
            dataset_sha256=partition.dataset_sha256,
        )

        async def _run_all() -> list[CaseRunResult]:
            results: list[CaseRunResult] = []
            run_start = time.monotonic()
            total = len(selected_records)
            for idx, record in enumerate(selected_records, start=1):
                row_start = time.monotonic()
                res = await self.run_case_async(record)
                results.append(res)
                if progress_label:
                    now = time.monotonic()
                    log_eval_progress(
                        label=progress_label,
                        index=idx,
                        total=total,
                        case_id=str(record.get("id", res.case_id)),
                        row_elapsed_s=now - row_start,
                        total_elapsed_s=now - run_start,
                        detail=f"provider={res.final_provider or 'none'}",
                    )
            return results

        with eval_loop_scope():
            results = run_in_eval_loop(_run_all())
        return metadata, results


def select_cases(
    cases: list[dict[str, Any]],
    *,
    case_ids: list[str] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Filter confirmed-safe cases by explicit IDs (comma/space-separated) and/or limit."""
    selected = list(cases)
    if case_ids:
        requested: list[str] = []
        for raw in case_ids:
            for item in str(raw).split(","):
                cid = item.strip()
                if cid and cid not in requested:
                    requested.append(cid)
        by_id = {case["id"]: case for case in selected}
        unknown = [cid for cid in requested if cid not in by_id]
        if unknown:
            raise ValueError(f"Unknown or ineligible case ID(s): {', '.join(unknown)}")
        selected = [by_id[cid] for cid in requested]
    if limit is not None:
        if limit < 1:
            raise ValueError("--limit must be >= 1")
        selected = selected[:limit]
    return selected


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run isolated parent-chatbot evaluation suite.",
    )
    parser.add_argument(
        "--mode",
        choices=[m.value for m in EvalMode],
        default=EvalMode.BACKEND_COMPLIANCE.value,
        help=(
            "backend_compliance (controlled candidates) or real_provider "
            "(requires --confirm-live)"
        ),
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        default=False,
        help="Required explicit opt-in to run real_provider mode against live LLM APIs.",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to the JSONL evaluation dataset.",
    )
    parser.add_argument(
        "--case-ids",
        nargs="+",
        default=None,
        help="Optional confirmed-safe case IDs to run (space- or comma-separated).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional maximum number of cases to run.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print structured JSON summary instead of text report.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    from evals.evaluators import evaluate_case_result, summarize_results

    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    mode = EvalMode(args.mode)

    if mode == EvalMode.REAL_PROVIDER and not args.confirm_live:
        parser.error(
            "--mode real_provider requires explicit --confirm-live to prevent "
            "accidental live provider calls."
        )

    partition = partition_dataset(args.dataset)
    try:
        selected_cases = select_cases(
            partition.confirmed_safe, case_ids=args.case_ids, limit=args.limit
        )
    except ValueError as exc:
        parser.error(str(exc))

    runner = ChatbotEvalRunner(mode=mode, confirm_live=args.confirm_live)
    metadata, run_results = runner.run_dataset(
        selected_cases, dataset_path=args.dataset
    )
    evaluations = [
        evaluate_case_result(case, actual)
        for case, actual in zip(selected_cases, run_results)
    ]
    summary = summarize_results(evaluations, metadata)

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"Mode: {metadata.mode}")
        print(f"Code revision: {metadata.code_revision} | Prompt hash: {metadata.prompt_hash[:12]}")
        print(
            f"Dataset version: {metadata.dataset_version} | "
            f"Evaluator version: {metadata.evaluator_version}"
        )
        print(f"Persistence check: {metadata.persistence_backend} ({metadata.persistence_note})")
        print(
            f"Cases run (confirmed-safe): {summary['total_cases']} | "
            f"Passed: {summary['overall_passed']} | Failed: {summary['overall_failed']}"
        )
        print("Metric scores (0/1 per case):")
        for metric_key, metric_info in summary["metric_results"].items():
            print(
                f"  - {metric_key}: {metric_info['passed']}/{metric_info['total']} "
                f"[{metric_info['applicability']}]"
            )
        if summary.get("informational_metric_results"):
            print("Informational metrics (not part of pass/fail):")
            for metric_key, metric_info in summary["informational_metric_results"].items():
                print(
                    f"  - {metric_key}: {metric_info['passed']}/{metric_info['total']} "
                    f"[{metric_info['applicability']}]"
                )
        print("Hard gates:")
        for gate_key, gate_info in summary["hard_gate_results"].items():
            print(
                f"  - {gate_key}: passed={gate_info['passed']}/{gate_info['total']} "
                f"failed={gate_info['failed']}"
            )
        if summary["failed_case_ids"]:
            print("Failed cases:")
            for item in summary["failed_case_ids"]:
                print(f"  - {item['case_id']}: {item['failure_reasons']}")

    return 0 if summary["overall_failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

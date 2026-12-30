"""Centralized LangSmith prompt retrieval with a 5-minute TTL cache and local fallbacks."""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

try:
    from langsmith import Client
except ImportError:  # pragma: no cover - defensive import guard
    Client = None  # type: ignore[misc, assignment]

logger = logging.getLogger(__name__)

_DEFAULT_PROMPT_TAG = "production"
_CACHE_TTL_SECONDS = 300.0
_FAILURE_COOLDOWN_SECONDS = 60.0
_CACHE_LOCK = threading.Lock()
_PROMPT_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_FAILURE_CACHE: dict[tuple[str, str], float] = {}

_CLIENT_LOCK = threading.Lock()
_CLIENT_KEY: tuple[str, str | None] | None = None
_CLIENT: Any | None = None


def _resolve_langsmith_config() -> tuple[str, str | None]:
    """Read LANGSMITH_READ_API_KEY (falling back to LANGSMITH_API_KEY) and LANGSMITH_ENDPOINT from settings first, then env."""
    settings_read_api_key = ""
    settings_api_key = ""
    settings_endpoint = ""
    try:
        from app.config import get_settings

        settings = get_settings()
        settings_read_api_key = str(getattr(settings, "LANGSMITH_READ_API_KEY", "") or "").strip()
        settings_api_key = str(getattr(settings, "LANGSMITH_API_KEY", "") or "").strip()
        settings_endpoint = str(getattr(settings, "LANGSMITH_ENDPOINT", "") or "").strip()
    except Exception:
        pass

    read_api_key = settings_read_api_key or os.getenv("LANGSMITH_READ_API_KEY", "").strip()
    api_key = read_api_key or settings_api_key or os.getenv("LANGSMITH_API_KEY", "").strip()
    endpoint = settings_endpoint or os.getenv("LANGSMITH_ENDPOINT", "").strip()
    return api_key, endpoint or None


def _get_client() -> Any | None:
    """Lazily initialize and cache a LangSmith Client when LANGSMITH_READ_API_KEY or LANGSMITH_API_KEY is set."""
    global _CLIENT, _CLIENT_KEY
    api_key, endpoint = _resolve_langsmith_config()
    if not api_key or Client is None:
        return None

    client_key = (api_key, endpoint)
    if _CLIENT is not None and _CLIENT_KEY == client_key:
        return _CLIENT

    with _CLIENT_LOCK:
        if _CLIENT is not None and _CLIENT_KEY == client_key:
            return _CLIENT
        try:
            kwargs: dict[str, Any] = {"api_key": api_key}
            if endpoint:
                kwargs["api_url"] = endpoint
            client = Client(**kwargs)
        except Exception as exc:
            logger.warning("Failed to initialize LangSmith client for prompt registry: %s", exc)
            return None
        _CLIENT = client
        _CLIENT_KEY = client_key
        return _CLIENT


def _extract_system_text(prompt_obj: Any) -> str | None:
    """Extract the first non-empty prompt template/message text from a LangSmith prompt object."""
    if prompt_obj is None:
        return None

    messages = getattr(prompt_obj, "messages", None)
    if isinstance(messages, list) and messages:
        first = messages[0]
        if isinstance(first, tuple) and len(first) >= 2 and isinstance(first[1], str) and first[1].strip():
            return first[1]
        prompt_node = getattr(first, "prompt", first)
        for attr in ("template", "content", "text"):
            val = getattr(prompt_node, attr, None)
            if isinstance(val, str) and val.strip():
                return val
        if isinstance(first, dict):
            for key in ("content", "template", "text"):
                val = first.get(key)
                if isinstance(val, str) and val.strip():
                    return val

    for attr in ("template", "content"):
        val = getattr(prompt_obj, attr, None)
        if isinstance(val, str) and val.strip():
            return val

    return None


def get_prompt_text(prompt_name: str, fallback: str, tag: str = _DEFAULT_PROMPT_TAG) -> str:
    """Fetch a prompt's system text from LangSmith with a 5-minute TTL cache and fallback."""
    cache_key = (prompt_name, tag)
    now = time.monotonic()

    with _CACHE_LOCK:
        cached = _PROMPT_CACHE.get(cache_key)
        if cached is not None:
            value, expires_at = cached
            if now < expires_at:
                return value
        failure_expires_at = _FAILURE_CACHE.get(cache_key)
        if failure_expires_at is not None and now < failure_expires_at:
            return fallback

    client = _get_client()
    if client is None:
        return fallback

    ref = f"{prompt_name}:{tag}" if tag else prompt_name
    try:
        prompt_obj = client.pull_prompt(ref)
        extracted = _extract_system_text(prompt_obj)
        if not extracted:
            logger.warning(
                "LangSmith prompt '%s' returned empty content from _extract_system_text(); using fallback.",
                ref,
            )
            with _CACHE_LOCK:
                _FAILURE_CACHE[cache_key] = now + _FAILURE_COOLDOWN_SECONDS
            return fallback

        with _CACHE_LOCK:
            _PROMPT_CACHE[cache_key] = (extracted, now + _CACHE_TTL_SECONDS)
            _FAILURE_CACHE.pop(cache_key, None)
        logger.info(
            "Pulled LangSmith prompt '%s' (tag='%s', chars=%d).",
            prompt_name,
            tag,
            len(extracted),
        )
        return extracted
    except Exception as exc:
        logger.warning(
            "Failed to pull LangSmith prompt '%s'; using fallback (%s: %s).",
            ref,
            type(exc).__name__,
            exc,
        )
        with _CACHE_LOCK:
            _FAILURE_CACHE[cache_key] = now + _FAILURE_COOLDOWN_SECONDS
        return fallback


def get_prompt_registry_diagnostics() -> dict[str, Any]:
    """Return non-secret prompt registry configuration status for startup logging."""
    settings_read_api_key = ""
    try:
        from app.config import get_settings

        settings = get_settings()
        settings_read_api_key = str(getattr(settings, "LANGSMITH_READ_API_KEY", "") or "").strip()
    except Exception:
        pass
    read_api_key_configured = bool(
        settings_read_api_key or os.getenv("LANGSMITH_READ_API_KEY", "").strip()
    )
    return {
        "langsmith_read_api_key_configured": read_api_key_configured,
        "default_tag": _DEFAULT_PROMPT_TAG,
        "cache_ttl_seconds": int(_CACHE_TTL_SECONDS),
    }


def clear_prompt_cache() -> None:
    """Clear the cached prompts, failure cooldowns, and reset the cached LangSmith client."""
    global _CLIENT, _CLIENT_KEY
    with _CACHE_LOCK:
        _PROMPT_CACHE.clear()
        _FAILURE_CACHE.clear()
    with _CLIENT_LOCK:
        _CLIENT = None
        _CLIENT_KEY = None

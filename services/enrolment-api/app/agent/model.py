"""Chat models for the agent: ChatOpenAI primary, ChatGoogleGenerativeAI fallback.

Temperature is 0. Models are built lazily and only when a key is configured, so
importing this module never touches the network.

Fallback note: ``create_agent`` binds tools itself, and a ``RunnableWithFallbacks``
(``primary.with_fallbacks([...])``) cannot be tool-bound. ``build_model`` therefore
returns the primary model and ``fallback_middleware`` wires the fallback through
``ModelFallbackMiddleware``, which gives the same primary -> fallback order.
``build_model_with_fallbacks`` is provided for plain (non-tool) calls.
"""
from __future__ import annotations

from typing import Any

from langchain.agents.middleware import ModelFallbackMiddleware
from langchain_core.language_models.chat_models import BaseChatModel

from app.config import Settings, get_settings

TEMPERATURE = 0


class AgentUnavailable(RuntimeError):
    """Raised when the agent cannot run (e.g. no provider key); caller uses the legacy path."""


def build_openai_model(settings: Settings | None = None) -> BaseChatModel:
    s = settings or get_settings()
    if not s.OPENAI_API_KEY:
        raise AgentUnavailable("OpenAI API key is not configured")
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=s.LLM_MODEL,
        api_key=s.OPENAI_API_KEY,
        temperature=TEMPERATURE,
        max_tokens=s.AGENT_MAX_TOKENS,
        request_timeout=s.LLM_TIMEOUT,
        max_retries=max(0, s.LLM_MAX_RETRIES),
    )


def build_gemini_model(settings: Settings | None = None) -> BaseChatModel:
    s = settings or get_settings()
    if not s.GOOGLE_API_KEY:
        raise AgentUnavailable("Google API key is not configured")
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=s.LLM_FALLBACK_MODEL,
        google_api_key=s.GOOGLE_API_KEY,
        temperature=TEMPERATURE,
        max_output_tokens=s.AGENT_MAX_TOKENS,
        timeout=float(s.LLM_TIMEOUT),
        max_retries=max(0, s.LLM_MAX_RETRIES),
    )


def build_models(settings: Settings | None = None) -> list[BaseChatModel]:
    """Configured models in priority order (OpenAI first, Gemini second)."""
    s = settings or get_settings()
    models: list[BaseChatModel] = []
    if s.OPENAI_API_KEY:
        models.append(build_openai_model(s))
    if s.GOOGLE_API_KEY:
        models.append(build_gemini_model(s))
    if not models:
        raise AgentUnavailable("No LLM provider is configured")
    return models


def build_model(settings: Settings | None = None) -> BaseChatModel:
    """Primary model for ``create_agent`` (Gemini only if OpenAI is not configured)."""
    return build_models(settings)[0]


def fallback_middleware(settings: Settings | None = None) -> list[Any]:
    """``ModelFallbackMiddleware`` for the secondary model, or [] if there is none."""
    models = build_models(settings)
    return [ModelFallbackMiddleware(*models[1:])] if len(models) > 1 else []


def build_model_with_fallbacks(settings: Settings | None = None):
    """``primary.with_fallbacks([secondary])`` for plain, non-tool calls."""
    models = build_models(settings)
    return models[0].with_fallbacks(models[1:]) if len(models) > 1 else models[0]


def provider_name_for_model(model: Any) -> str | None:
    """Identify the canonical provider name ('openai' or 'google') for a chat model."""
    if model is None:
        return None
    if isinstance(model, str):
        low = model.lower()
        if "openai" in low or low.startswith("gpt"):
            return "openai"
        if "google" in low or "gemini" in low:
            return "google"
        return None
    cls_names = " ".join(c.__name__.lower() for c in type(model).__mro__)
    llm_type = str(getattr(model, "_llm_type", "") or "").lower()
    combined = f"{cls_names} {llm_type}"
    if "openai" in combined:
        return "openai"
    if "google" in combined or "gemini" in combined:
        return "google"
    model_id = str(getattr(model, "model_name", None) or getattr(model, "model", None) or "").lower()
    if model_id.startswith(("gpt", "o1", "o3", "o4")):
        return "openai"
    if "gemini" in model_id:
        return "google"
    return None

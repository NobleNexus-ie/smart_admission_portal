import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.database import Base, engine
from app.middleware.profile_gate import ProfileGateMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.routers import (
    ai_assist,
    analytics,
    applications,
    auth,
    auth_staff,
    chatbot,
    children,
    drafts,
    health,
    multi_submit,
    notification_preferences,
    onboarding,
    parents,
    school_compare,
    schools,
    staff_applications,
    staff_school,
)
from app.services.storage_client import get_storage_client
from app.utils.errors import (
    AppError,
    app_error_handler,
    http_exception_handler,
    validation_exception_handler,
)

# Ensure models are registered on Base.metadata
import app.models  # noqa: F401

logger = logging.getLogger(__name__)


def _configure_app_logging() -> None:
    """Ensure app.* INFO and WARNING logs reach stderr under Uvicorn/Docker."""
    app_logger = logging.getLogger("app")
    if app_logger.level == logging.NOTSET or app_logger.level > logging.INFO:
        app_logger.setLevel(logging.INFO)
    app_logger.propagate = True

    root_logger = logging.getLogger()
    has_console_handler = any(
        isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
        and type(h).__name__ != "LogCaptureHandler"
        for h in (*app_logger.handlers, *root_logger.handlers)
    )
    if not has_console_handler:
        handler = logging.StreamHandler()
        handler.setLevel(logging.INFO)
        handler.setFormatter(
            logging.Formatter("%(levelname)s:     %(name)s - %(message)s")
        )
        app_logger.addHandler(handler)


_configure_app_logging()
settings = get_settings()
security = HTTPBearer(auto_error=False)


_LANGSMITH_FLUSH_TIMEOUT_SECONDS = 5.0


def _check_agent_imports() -> bool:
    """Verify agent dependencies can be imported at startup when AGENT_MODE != off."""
    from app.services.chatbot_observability import normalized_agent_mode

    if normalized_agent_mode() == "off":
        return True
    try:
        import app.agent.agent  # noqa: F401
        import app.agent.model  # noqa: F401
        import app.agent.tools  # noqa: F401
        return True
    except Exception as exc:
        logger.warning(
            "Agent imports unavailable (%s); falling back to legacy pipeline",
            type(exc).__name__,
        )
        return False


def _log_chatbot_runtime_diagnostics() -> None:
    """Log non-secret chatbot runtime, LLM provider, and LangSmith tracing config."""
    from app.services.chatbot_observability import (
        _langsmith_env_config,
        normalized_agent_mode,
    )
    from app.services.prompt_registry import get_prompt_registry_diagnostics

    s = get_settings()
    mode = normalized_agent_mode()
    providers = []
    if s.OPENAI_API_KEY:
        providers.append("openai")
    if s.GOOGLE_API_KEY:
        providers.append("google")
    ls_enabled, ls_key, ls_project, _ = _langsmith_env_config()
    tracing_active = bool(ls_enabled and ls_key)

    logger.info(
        "Chatbot runtime config: agent_mode=%s llm_providers=%s llm_model=%s fallback_model=%s llm_timeout=%ss langsmith_tracing=%s langsmith_project=%s",
        mode,
        providers or ["none"],
        s.LLM_MODEL,
        s.LLM_FALLBACK_MODEL,
        s.LLM_TIMEOUT,
        tracing_active,
        ls_project,
    )
    pr_diag = get_prompt_registry_diagnostics()
    logger.info(
        "Prompt registry config: langsmith_read_api_key_configured=%s tag=%s ttl=%ss",
        pr_diag["langsmith_read_api_key_configured"],
        pr_diag["default_tag"],
        pr_diag["cache_ttl_seconds"],
    )
    if mode == "off":
        logger.warning(
            "AGENT_MODE=off; /api/v1/chatbot/respond will use the legacy pipeline instead of the live LangChain agent graph. Set AGENT_MODE=on to enable the agent."
        )
    if not providers:
        logger.warning(
            "No LLM API keys configured (OPENAI_API_KEY / GOOGLE_API_KEY); chatbot will run in rule-based fixed-prompt fallback mode."
        )
    if not tracing_active and (
        os.environ.get("LANGCHAIN_TRACING_V2") or os.environ.get("LANGCHAIN_API_KEY")
    ):
        logger.warning(
            "LANGCHAIN_TRACING_V2/LANGCHAIN_API_KEY are ignored by this service; set LANGSMITH_TRACING=true and LANGSMITH_API_KEY to enable LangSmith tracing."
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _configure_app_logging()
    # Create tables if they do not exist
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("Database tables ensured")

    if isinstance(engine, AsyncEngine):
        try:
            from app.services.school_seed import ensure_default_schools_seeded

            async with AsyncSession(engine, expire_on_commit=False) as seed_session:
                seeded = await ensure_default_schools_seeded(seed_session)
                if seeded:
                    logger.info(
                        "Auto-seeded %d default schools (schools table was empty)",
                        seeded,
                    )
        except Exception as exc:
            logger.warning("Default school auto-seed skipped (%s)", type(exc).__name__)

    try:
        get_storage_client().ensure_bucket()
    except Exception as exc:
        logger.warning("MinIO bucket ensure failed (will retry on upload): %s", exc)

    try:
        from app.services.chatbot_service import warmup_llm_providers

        warmed = warmup_llm_providers()
        logger.info("LLM providers warmed up: %s", ", ".join(warmed) if warmed else "none")
    except Exception as exc:
        logger.warning("LLM warmup skipped: %s", exc)

    _check_agent_imports()
    _log_chatbot_runtime_diagnostics()

    try:
        from app.agent.memory import init_checkpointer

        await init_checkpointer()
    except Exception as exc:
        logger.warning(
            "Persistent checkpointer init skipped (%s); using InMemorySaver",
            type(exc).__name__,
        )

    yield
    try:
        from app.agent.memory import close_checkpointer

        await close_checkpointer()
    except Exception as exc:
        logger.warning("Persistent checkpointer close failed (%s)", type(exc).__name__)
    try:
        from app.services.chatbot_observability import _langsmith_client

        client = _langsmith_client()
        if client is not None:
            await asyncio.wait_for(
                asyncio.to_thread(client.flush),
                timeout=_LANGSMITH_FLUSH_TIMEOUT_SECONDS,
            )
    except Exception as exc:
        logger.warning("LangSmith flush failed on shutdown: %s", exc)
    await engine.dispose()


app = FastAPI(
    title="VedaAcademy Enrolment API",
    description="Phase 1 MVP — School admissions enrolment microservice",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(ProfileGateMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        settings.FRONTEND_URL,
        "http://localhost:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3001",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)

API_PREFIX = "/api/v1"

app.include_router(health.router)
app.include_router(auth.router, prefix=API_PREFIX)
app.include_router(auth_staff.router, prefix=API_PREFIX)
app.include_router(parents.router, prefix=API_PREFIX)
app.include_router(school_compare.router, prefix=API_PREFIX)
app.include_router(schools.router, prefix=API_PREFIX)
app.include_router(multi_submit.router, prefix=API_PREFIX)
app.include_router(drafts.router, prefix=API_PREFIX)
app.include_router(applications.router, prefix=API_PREFIX)
app.include_router(staff_applications.router, prefix=API_PREFIX)
app.include_router(staff_school.router, prefix=API_PREFIX)
app.include_router(chatbot.router, prefix=API_PREFIX)
app.include_router(analytics.router, prefix=API_PREFIX)
app.include_router(notification_preferences.router, prefix=API_PREFIX)
app.include_router(children.router, prefix=API_PREFIX)
app.include_router(onboarding.router, prefix=API_PREFIX)
app.include_router(ai_assist.router, prefix=API_PREFIX)


@app.get("/api/v1/files/{file_path:path}")
async def serve_local_file(
    file_path: str,
    token: str | None = None,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    from app.services.storage_client import LocalStorageClient, get_storage_client
    from app.utils.tokens import safe_decode_token

    authed = False
    if credentials and credentials.scheme.lower() == "bearer":
        payload = safe_decode_token(credentials.credentials)
        if payload and payload.get("type") == "access":
            authed = True
    if not authed and token:
        payload = safe_decode_token(token)
        if payload and payload.get("type") == "access":
            authed = True
    if not authed:
        raise StarletteHTTPException(status_code=401, detail="Authentication required")

    client = get_storage_client()
    if not isinstance(client, LocalStorageClient):
        raise StarletteHTTPException(status_code=404, detail="Not found")

    full = (client.root / file_path).resolve()
    if not str(full).startswith(str(client.root.resolve())):
        raise StarletteHTTPException(status_code=403, detail="Access denied")
    if not full.exists() or not full.is_file():
        raise StarletteHTTPException(status_code=404, detail="File not found")
    return FileResponse(full)

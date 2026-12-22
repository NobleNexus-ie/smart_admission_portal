from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = "postgresql+asyncpg://enrolment:enrolment@localhost:5433/enrolment"
    REDIS_URL: str = "redis://localhost:6380/0"

    JWT_SECRET: str = "change-me-to-a-long-random-secret-in-production"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    SMTP_HOST: str = "localhost"
    SMTP_PORT: int = 1025
    EMAIL_FROM: str = "noreply@smartschooladmissions.com"

    S3_ENDPOINT: str = "http://localhost:9000"
    S3_ACCESS_KEY: str = "minioadmin"
    S3_SECRET_KEY: str = "minioadmin"
    S3_BUCKET: str = "enrolment-docs"
    S3_REGION: str = "us-east-1"

    PLATFORM_API_KEY: str = "platform-dev-key-change-me"
    FRONTEND_URL: str = "http://localhost:3001"
    REQUIRE_ID_PROOF: bool = True

    LLM_MODEL: str = "gpt-4o-mini"
    LLM_FALLBACK_MODEL: str = "gemini-2.5-flash"
    OPENAI_API_KEY: str = ""
    GOOGLE_API_KEY: str = ""
    LLM_TIMEOUT: int = 15
    LLM_MAX_RETRIES: int = 1
    # Agent runtime for /chatbot/respond. "off" (default) = legacy pipeline,
    # "shadow" = agent runs on a copy with writes disabled, "on" (also true/1/yes) = agent answers.
    AGENT_MODE: str = "off"
    AGENT_MAX_TOOL_CALLS: int = 8
    AGENT_MAX_TOKENS: int = 400
    AGENT_CONFIRM_SINGLE_WORD_NAME: bool = False
    AGENT_STRICT_FIELD_VALIDATION: bool = False
    AGENT_INTL_PHONE_VALIDATION: bool = False
    DEFAULT_PHONE_REGION: str = "IN"
    AGENT_PERSISTENT_CHECKPOINTER: bool = False
    AGENT_CHECKPOINT_POOL_MIN: int = 1
    AGENT_CHECKPOINT_POOL_MAX: int = 5
    AGENT_CHECKPOINT_CONNECT_TIMEOUT: float = 5.0
    AGENT_CHECKPOINT_RETENTION_DAYS: int = 30
    APP_ENV: str = "dev"
    LANGSMITH_TRACING: bool = False
    LANGSMITH_API_KEY: str = ""
    LANGSMITH_PROJECT: str = "VedaAcademy-Parent-Chatbot"
    LANGSMITH_ENDPOINT: str = ""
    LANGSMITH_REDACT_TRACES: bool = True
    CHATBOT_MAX_MESSAGES_PER_SESSION: int = 50
    CHATBOT_MAX_SESSIONS_PER_DAY: int = 20

    # DOB / grade-age validation (policy-pending defaults)
    APP_TIMEZONE: str = "Asia/Kolkata"
    MIN_PLAUSIBLE_AGE_YEARS: int = 2
    MAX_PLAUSIBLE_AGE_YEARS: int = 22
    ADMISSION_SESSION_YEAR: int = 2027
    ADMISSION_CUTOFF_MONTH_DAY: str = "03-31"
    GRADE_MIN_AGE: dict[str, int] = Field(
        default_factory=lambda: {
            "Nursery": 3,
            "LKG": 4,
            "UKG": 5,
            "Grade 1": 6,
            "Grade 2": 7,
            "Grade 3": 8,
            "Grade 4": 9,
            "Grade 5": 10,
            "Grade 6": 11,
            "Grade 7": 12,
            "Grade 8": 13,
            "Grade 9": 14,
            "Grade 10": 15,
            "Grade 11": 16,
            "Grade 12": 17,
        }
    )
    RELAXATION_MONTHS: int = 1
    AGE_GRADE_MODE: Literal["warn", "block"] = "warn"

    BCRYPT_ROUNDS: int = 12
    MAX_UPLOAD_BYTES: int = 5 * 1024 * 1024
    ALLOWED_MIME_TYPES: tuple[str, ...] = (
        "application/pdf",
        "image/jpeg",
        "image/png",
    )

    @model_validator(mode="after")
    def _enforce_prod_trace_redaction(self) -> "Settings":
        if (self.APP_ENV or "").strip().lower() in {"prod", "production"}:
            self.LANGSMITH_REDACT_TRACES = True
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()

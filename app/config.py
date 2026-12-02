"""
backend/app/config.py
=====================
Vocai — centralised, validated application settings.

Every environment-driven value used by the backend (FastAPI workers, Celery
workers, Alembic) is declared here exactly once, validated at process start,
and exposed through the cached ``settings`` singleton. A misconfigured
deployment fails immediately with ONE error that lists every problem, instead
of failing halfway through a live call.

Conventions
-----------
* Secrets are ``SecretStr``: they never appear in ``repr()``, tracebacks or
  logs. Call ``.get_secret_value()`` only at the point of use.
* Connection URLs embed passwords, so they are excluded from ``repr()``.
* Values coupled to the DB schema or fixed by the product spec are ``Final``
  module constants, not env vars. Overriding them without a migration would
  corrupt data (e.g. the pgvector dimension).
* Optional variables left blank in ``.env`` (``GEMINI_API_KEY=``) are treated
  as unset (``None``), never as an empty secret.

Section 11 / Rule 3 (Groq key initialisation)
---------------------------------------------
The Groq SDK, and several other provider SDKs, read their API key from
``os.environ`` when the client is *instantiated*. pydantic-settings loads
``.env`` into this object but does NOT write it back to ``os.environ``, so
``_export_sdk_environment()`` copies provider keys into the process
environment at import time. ``main.py`` and ``celery_app.py`` must import this
module before any module that constructs an SDK client.
"""

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import (
    AliasChoices,
    EmailStr,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = [
    "BACKEND_DIR",
    "EMBEDDING_DIMENSION",
    "ENV_FILE",
    "MIN_SECRET_LENGTH",
    "WEBHOOK_RETRY_DELAYS_SECONDS",
    "AppEnv",
    "LogLevel",
    "Settings",
    "TelephonyProvider",
    "get_settings",
    "settings",
]

# ─────────────────────────────────────────────────────────────────────────────
# Paths & fixed constants
# ─────────────────────────────────────────────────────────────────────────────

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent.parent
"""``vocai/backend``. Resolved from this file so ``.env`` is found no matter
which directory uvicorn, PM2, Celery or Alembic was started from."""

ENV_FILE: Final[Path] = BACKEND_DIR / ".env"

EMBEDDING_DIMENSION: Final[int] = 384
"""Output size of all-MiniLM-L6-v2. MUST equal ``knowledge_chunks.embedding vector(384)``."""

WEBHOOK_RETRY_DELAYS_SECONDS: Final[tuple[int, ...]] = (1, 5, 30, 300, 1800)
"""Customer-webhook backoff ladder 1s → 5s → 30s → 5m → 30m; after the last step the delivery is FAILED."""

MIN_SECRET_LENGTH: Final[int] = 32
"""Minimum length for HMAC signing secrets (JWT, OTP). Generate with ``openssl rand -hex 32``."""

AppEnv = Literal["development", "staging", "production", "test"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
TelephonyProvider = Literal["twilio", "plivo", "exotel", "zegocloud"]
TelephonyProvider = str

_ZEPTOMAIL_TOKEN_PREFIX: Final[str] = "zoho-enczapikey"

# Provider SDKs that read their key from os.environ at client instantiation.
_SDK_ENV_KEYS: Final[tuple[str, ...]] = (
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPGRAM_API_KEY",
    "ELEVENLABS_API_KEY",
    "CARTESIA_API_KEY",
    "SARVAM_API_KEY",
)


class Settings(BaseSettings):
    """All runtime configuration for the Vocai backend, loaded from env / ``.env``."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        validate_default=True,
        # Validation errors must never echo raw input: it contains every secret.
        hide_input_in_errors=True,
    )

    # ── Application ──────────────────────────────────────────────────────────
    APP_NAME: str = "Vocai"
    APP_ENV: AppEnv = "development"
    APP_DEBUG: bool = False
    APP_BASE_URL: str = "http://localhost:8000"
    FRONTEND_URL: str = "http://localhost:3000"
    CORS_ORIGINS: str = ""  # Comma-separated extra origins; FRONTEND_URL is always allowed.
    API_V1_PREFIX: str = "/api/v1"
    PLATFORM_API_PREFIX: str = "/api/platform"
    DEFAULT_TIMEZONE: str = "Asia/Kolkata"
    LOG_LEVEL: LogLevel = "INFO"
    LOG_JSON: bool = False  # Structured JSON logs for production log shipping.

    # ── PostgreSQL 15 + pgvector ─────────────────────────────────────────────
    DATABASE_URL: str = Field(repr=False)  # postgresql+asyncpg://user:pass@host:5432/db
    # Per-process pool. Budget: (uvicorn workers x (POOL_SIZE + MAX_OVERFLOW))
    # + Celery usage must stay below PostgreSQL max_connections (default 100).
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=5, ge=0, le=50)
    DB_POOL_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    DB_POOL_RECYCLE_SECONDS: int = Field(default=1800, ge=60)
    DB_STATEMENT_TIMEOUT_MS: int = Field(default=30_000, ge=0)  # 0 disables the timeout.
    DB_ECHO: bool = False

    # ── Redis 7 (cache, OTP store, rate limits, concurrency counters) ────────
    REDIS_URL: str = Field(repr=False)  # redis:// or rediss://
    REDIS_MAX_CONNECTIONS: int = Field(default=50, ge=1)
    REDIS_SOCKET_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0)
    REDIS_KEY_PREFIX: str = Field(default="vocai", min_length=1, max_length=32)
    CELERY_BROKER_URL: str | None = Field(default=None, repr=False)  # Defaults to REDIS_URL.
    CELERY_RESULT_BACKEND: str | None = Field(default=None, repr=False)  # Defaults to REDIS_URL.

    # ── JWT System 1: Org Panel (Section 4) ──────────────────────────────────
    JWT_SECRET_KEY: SecretStr
    JWT_ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"  # HMAC only: blocks alg confusion.
    JWT_EXPIRE_MINUTES: int = Field(default=1440, ge=5)
    JWT_REFRESH_SECRET_KEY: SecretStr
    JWT_REFRESH_EXPIRE_DAYS: int = Field(default=7, ge=1, le=90)
    JWT_ISSUER: str = "vocai"

    # ── JWT System 2: Super Admin Panel (Section 4) ──────────────────────────
    SUPER_ADMIN_JWT_SECRET: SecretStr
    SUPER_ADMIN_JWT_EXPIRE_MINUTES: int = Field(default=480, ge=5)

    # ── Hashing & encryption (Section 10) ────────────────────────────────────
    BCRYPT_ROUNDS: int = Field(default=12, ge=10, le=15)
    FERNET_KEY: SecretStr  # Fernet (AES-128-CBC + HMAC) key for agent_tools.auth_value_encrypted.

    # ── Email delivery: ZeptoMail ────────────────────────────────────────────
    # "console" logs emails (incl. OTPs) instead of sending. Forbidden in production.
    EMAIL_BACKEND: Literal["zeptomail", "console"] = "zeptomail"
    # Host depends on the data centre your ZeptoMail account lives in:
    # India → https://api.zeptomail.in/v1.1 · US → https://api.zeptomail.com/v1.1
    ZEPTOMAIL_API_BASE_URL: str = "https://api.zeptomail.in/v1.1"
    ZEPTOMAIL_SEND_MAIL_TOKEN: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("ZEPTOMAIL_SEND_MAIL_TOKEN", "ZEPTOMAIL_TOKEN"),
    )  # Mail Agent → SMTP/API → API tab.
    ZEPTOMAIL_FROM_EMAIL: EmailStr | None = None  # Must belong to a verified ZeptoMail domain.
    ZEPTOMAIL_FROM_NAME: str = "Vocai"
    ZEPTOMAIL_BOUNCE_ADDRESS: EmailStr | None = None
    ZEPTOMAIL_OTP_TEMPLATE_KEY: str | None = None  # Optional: use a ZeptoMail template instead of inline HTML.
    ZEPTOMAIL_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=60)
    ZEPTOMAIL_MAX_RETRIES: int = Field(default=2, ge=0, le=5)

    # ── Email OTP login (stored in Redis) ────────────────────────────────────
    OTP_LENGTH: int = Field(default=6, ge=4, le=10)
    OTP_TTL_SECONDS: int = Field(default=300, ge=60, le=1800)
    OTP_MAX_VERIFY_ATTEMPTS: int = Field(default=5, ge=1, le=10)
    OTP_RESEND_COOLDOWN_SECONDS: int = Field(default=60, ge=10, le=600)
    OTP_MAX_SENDS_PER_HOUR: int = Field(default=5, ge=1, le=20)
    OTP_LOCKOUT_SECONDS: int = Field(default=900, ge=60, le=86_400)
    OTP_HMAC_SECRET: SecretStr  # OTPs are stored in Redis as HMAC-SHA256 digests, never plaintext.

    # ── Onboarding: new organizations start on a trial subscription ──────────
    DEFAULT_TRIAL_PLAN_NAME: str = "Starter"  # Must exist in `plans` (created by scripts/seed.py).
    TRIAL_PERIOD_DAYS: int = Field(default=14, ge=1, le=90)

    # ── Rate limiting: Redis sliding window (Section 10.6) ───────────────────
    RATE_LIMIT_AUTH_PER_MINUTE: int = Field(default=100, ge=1)  # Per client IP on /auth/*.
    RATE_LIMIT_API_PER_MINUTE: int = Field(default=1000, ge=1)  # Per organization on /api/v1/*.

    # ── LLM provider chain — swap providers/models with config only ─────────
    # Ordered "provider:model" entries. The LLM router tries them in turn,
    # skipping any whose circuit breaker is open or whose token quota is below
    # LLM_QUOTA_SWITCH_THRESHOLD. Built-in providers (all OpenAI-compatible
    # HTTP APIs): groq | openai | gemini | custom. Rule 5: Gemini = gemini-2.5-flash / gemini-3.6-flash.
    LLM_CHAIN: str = "claude:claude-3-5-haiku-20241022,gemini:gemini-3.6-flash,openai:gpt-4o-mini,groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b"
    LLM_QUOTA_SWITCH_THRESHOLD: float = Field(default=0.15, gt=0, lt=1)  # Cascade below 15% remaining.
    LLM_DEFAULT_MAX_TOKENS: int = Field(default=150, ge=16, le=4096)
    LLM_DEFAULT_TEMPERATURE: float = Field(default=0.7, ge=0, le=2)
    LLM_REQUEST_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=120)
    GROQ_API_KEY: SecretStr | None = None
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    OPENAI_API_KEY: SecretStr | None = None
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    GEMINI_API_KEY: SecretStr | None = None
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    ANTHROPIC_API_KEY: SecretStr | None = None
    ANTHROPIC_BASE_URL: str = "https://api.anthropic.com"
    ANTHROPIC_WORKSPACE_ID: str | None = None
    # Any other OpenAI-compatible server (vLLM, Ollama, Azure OpenAI, Together, a
    # fine-tuned model...): set these and use "custom:<model>" in LLM_CHAIN.
    CUSTOM_LLM_BASE_URL: str | None = None
    CUSTOM_LLM_API_KEY: SecretStr | None = None

    # ── STT: Deepgram Nova-3 (primary) → Groq Whisper (fallback) ─────────────
    STT_PROVIDER: str = "deepgram"  # Primary STT ("deepgram" | "groq")
    DEEPGRAM_API_KEY: SecretStr | None = None
    DEEPGRAM_MODEL: str = "nova-3"
    GROQ_STT_MODEL: str = "whisper-large-v3-turbo"

    # ── TTS: Cartesia Sonic-2 / Sarvam AI (Indian) → Orpheus / ElevenLabs (fallback) ─
    TTS_PROVIDER: str = "cartesia"  # Primary TTS ("cartesia" | "sarvam" | "groq" | "elevenlabs")
    CARTESIA_API_KEY: SecretStr | None = None
    CARTESIA_MODEL_ID: str = "sonic-2"  # Model, not voice.
    CARTESIA_VOICE_ID: str | None = None  # Cartesia voice UUID used when an agent has none.
    SARVAM_API_KEY: SecretStr | None = None
    SARVAM_TTS_MODEL: str = "bulbul:v3"
    SARVAM_DEFAULT_SPEAKER: str = "priya"
    SARVAM_DEFAULT_LANGUAGE: str = "hi-IN"  # hi-IN, mr-IN, en-IN
    GROQ_TTS_MODEL: str = "canopylabs/orpheus-v1-english"
    ELEVENLABS_API_KEY: SecretStr | None = None
    ELEVENLABS_MODEL_ID: str = "eleven_flash_v2_5"
    ELEVENLABS_DEFAULT_VOICE_ID: str | None = None  # Voice used when falling back mid-call.

    # ── RAG / embeddings (Section 12 — swappable via EMBEDDING_PROVIDER) ─────
    # Built-in providers: "openai" | "gemini" | "custom" | "sentence-transformers"
    EMBEDDING_PROVIDER: str = "openai"
    OPENAI_EMBEDDING_MODEL: str = "text-embedding-3-small"
    EMBEDDING_MODEL_NAME: str = "sentence-transformers/all-MiniLM-L6-v2"
    EMBEDDING_DEVICE: str = "cpu"
    EMBEDDING_BATCH_SIZE: int = Field(default=32, ge=1, le=512)
    CUSTOM_EMBEDDING_BASE_URL: str | None = None
    CUSTOM_EMBEDDING_API_KEY: SecretStr | None = None
    RAG_TOP_K: int = Field(default=3, ge=1, le=20)
    RAG_CHUNK_SIZE_WORDS: int = Field(default=400, ge=50, le=2000)
    RAG_CHUNK_OVERLAP_WORDS: int = Field(default=50, ge=0, le=500)

    # ── Telephony providers (swappable via DEFAULT_TELEPHONY_PROVIDER) ───────
    DEFAULT_TELEPHONY_PROVIDER: TelephonyProvider = "exotel"
    # Public HTTPS base URL that Twilio / Plivo / Exotel call back on. Must be the
    # exact external URL (Twilio request signatures are computed against it).
    TWILIO_WEBHOOK_BASE_URL: str = "http://localhost:8000"
    TWILIO_ACCOUNT_SID: str | None = None
    TWILIO_AUTH_TOKEN: SecretStr | None = None
    EXOTEL_API_KEY: SecretStr | None = None
    EXOTEL_API_TOKEN: SecretStr | None = None
    EXOTEL_ACCOUNT_SID: str | None = None
    EXOTEL_SUBDOMAIN: str = "api.exotel.com"  # Mumbai-cluster accounts use api.in.exotel.com.
    PLIVO_AUTH_ID: str | None = None
    PLIVO_AUTH_TOKEN: SecretStr | None = None

        # ── Real-Time Communication / WebRTC Voice Provider ─────────────────────
    DEFAULT_RTC_PROVIDER: str = "none"  # e.g. "livekit", "agora", "daily", or "none"

    # ── Dialer: CPS caps & concurrency ceilings ──────────────────────────────
    # Calls-per-second per provider account. Raise only to your contracted CPS.
    TWILIO_CPS: int = Field(default=1, ge=1, le=100)
    PLIVO_CPS: int = Field(default=1, ge=1, le=100)
    EXOTEL_CPS: int = Field(default=1, ge=1, le=100)
    # Max simultaneous live calls per provider account (activeCalls_global ceiling).
    TWILIO_MAX_CONCURRENT_CALLS: int = Field(default=30, ge=1)
    PLIVO_MAX_CONCURRENT_CALLS: int = Field(default=30, ge=1)
    EXOTEL_MAX_CONCURRENT_CALLS: int = Field(default=30, ge=1)
    # Hard ceiling for THIS host across all providers. Each live call holds a
    # WebSocket plus STT/LLM/TTS streams; tune after load-testing the instance.
    INSTANCE_MAX_CONCURRENT_CALLS: int = Field(default=40, ge=1)
    CALL_SLOT_TTL_SECONDS: int = Field(default=7200, ge=600)  # Leaked-slot safety TTL (spec: 2h).

    # ── Provider resilience: 429/503 backoff & circuit breaker ───────────────
    PROVIDER_RETRY_MAX_ATTEMPTS: int = Field(default=3, ge=0, le=10)
    PROVIDER_RETRY_BASE_DELAY_SECONDS: float = Field(default=0.5, gt=0, le=30)
    PROVIDER_CIRCUIT_FAILURE_THRESHOLD: int = Field(default=5, ge=1)
    PROVIDER_CIRCUIT_RECOVERY_SECONDS: int = Field(default=60, ge=5)

    # ── Agent tools: SSRF-protected outbound HTTP ────────────────────────────
    TOOL_HTTP_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0, le=30)

    # ── AWS S3 (recordings, KB uploads) ──────────────────────────────────────
    # Leave both keys empty on EC2 to use the instance IAM role (recommended).
    AWS_ACCESS_KEY_ID: str | None = None
    AWS_SECRET_ACCESS_KEY: SecretStr | None = None
    AWS_S3_BUCKET: str = "vocai-uploads"
    AWS_REGION: str = "ap-south-1"
    S3_PRESIGNED_URL_EXPIRE_SECONDS: int = Field(default=3600, ge=60, le=604_800)

    # ── Payment gateways & Metering Rates ────────────────────────────────────
    RAZORPAY_KEY_ID: str | None = None
    RAZORPAY_KEY_SECRET: SecretStr | None = None
    RAZORPAY_WEBHOOK_SECRET: SecretStr | None = None  # Separate from KEY_SECRET in Razorpay.
    STRIPE_SECRET_KEY: SecretStr | None = None
    STRIPE_WEBHOOK_SECRET: SecretStr | None = None
    COST_PER_1M_LLM_TOKENS_USD: float = Field(default=0.30, ge=0)
    COST_PER_STT_MINUTE_USD: float = Field(default=0.0043, ge=0)
    COST_PER_1K_TTS_CHARS_USD: float = Field(default=0.038, ge=0)

    # ═════════════════════════════════════════════════════════════════════════
    # Field-level validators
    # ═════════════════════════════════════════════════════════════════════════

    @model_validator(mode="before")
    @classmethod
    def _blank_optionals_to_none(cls, data: Any) -> Any:
        """Treat ``KEY=`` (blank) in .env as unset for every optional field."""
        if not isinstance(data, dict):
            return data
        cleaned = dict(data)
        for name, field in cls.model_fields.items():
            if field.is_required() or field.default is not None:
                continue
            for key in (name, name.lower()):
                value = cleaned.get(key)
                if isinstance(value, str) and not value.strip():
                    cleaned[key] = None
        return cleaned

    @field_validator("DATABASE_URL")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        value = value.strip()
        if urlsplit(value).scheme != "postgresql+asyncpg":
            raise ValueError("DATABASE_URL must use the async driver: postgresql+asyncpg://user:pass@host:5432/db")
        return value

    @field_validator("REDIS_URL", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND")
    @classmethod
    def _validate_redis_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if urlsplit(value).scheme not in {"redis", "rediss", "unix"}:
            raise ValueError(f"{info.field_name} must start with redis://, rediss:// or unix://")
        return value

    @field_validator(
        "APP_BASE_URL",
        "FRONTEND_URL",
        "TWILIO_WEBHOOK_BASE_URL",
        "ZEPTOMAIL_API_BASE_URL",
        "GROQ_BASE_URL",
        "OPENAI_BASE_URL",
        "GEMINI_BASE_URL",
        "CUSTOM_LLM_BASE_URL",
        "CUSTOM_EMBEDDING_BASE_URL",
    )
    @classmethod
    def _normalise_http_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError(f"{info.field_name} must be an absolute http(s) URL, got {value!r}")
        return value

    @field_validator("API_V1_PREFIX", "PLATFORM_API_PREFIX")
    @classmethod
    def _normalise_path_prefix(cls, value: str, info: ValidationInfo) -> str:
        value = "/" + value.strip().strip("/")
        if value == "/":
            raise ValueError(f"{info.field_name} must not be empty")
        return value

    @field_validator("EXOTEL_SUBDOMAIN")
    @classmethod
    def _normalise_exotel_subdomain(cls, value: str) -> str:
        value = value.strip().lower()
        for scheme in ("https://", "http://"):
            if value.startswith(scheme):
                value = value[len(scheme) :]
        return value.rstrip("/")

    @field_validator("LLM_CHAIN")
    @classmethod
    def _validate_llm_chain(cls, value: str) -> str:
        entries = [entry.strip() for entry in value.split(",") if entry.strip()]
        if not entries:
            raise ValueError("LLM_CHAIN must contain at least one provider:model entry")
        for entry in entries:
            provider, sep, model = entry.partition(":")
            if not sep or not model.strip() or not re.fullmatch(r"[a-z0-9_-]+", provider.strip()):
                raise ValueError(f"LLM_CHAIN entry {entry!r} must look like 'groq:openai/gpt-oss-120b'")
        return ",".join(entries)

    @field_validator("FERNET_KEY")
    @classmethod
    def _validate_fernet_key(cls, value: SecretStr) -> SecretStr:
        try:
            Fernet(value.get_secret_value().encode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "FERNET_KEY must be a url-safe base64-encoded 32-byte key. Generate one with: "
                'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
            ) from exc
        return value

    @field_validator("ZEPTOMAIL_SEND_MAIL_TOKEN", mode="before")
    @classmethod
    def _strip_zeptomail_token_prefix(cls, value: Any) -> Any:
        """Accept the token as copied from the ZeptoMail console, with or without
        the ``Zoho-enczapikey`` scheme; the mail service adds the scheme itself."""
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if not isinstance(value, str):
            return value
        token = value.strip()
        if token.lower().startswith(_ZEPTOMAIL_TOKEN_PREFIX):
            token = token[len(_ZEPTOMAIL_TOKEN_PREFIX) :].strip()
        return token or None

    # ═════════════════════════════════════════════════════════════════════════
    # Cross-field validation: collects EVERY problem, raises once.
    # ═════════════════════════════════════════════════════════════════════════

    @model_validator(mode="after")
    def _validate_consistency(self) -> "Settings":
        errors: list[str] = []

        # Signing secrets: long enough, and never shared between systems.
        signing_secrets: dict[str, SecretStr] = {
            "JWT_SECRET_KEY": self.JWT_SECRET_KEY,
            "JWT_REFRESH_SECRET_KEY": self.JWT_REFRESH_SECRET_KEY,
            "SUPER_ADMIN_JWT_SECRET": self.SUPER_ADMIN_JWT_SECRET,
            "OTP_HMAC_SECRET": self.OTP_HMAC_SECRET,
        }
        for name, secret in signing_secrets.items():
            if len(secret.get_secret_value()) < MIN_SECRET_LENGTH:
                errors.append(f"{name} must be at least {MIN_SECRET_LENGTH} characters (use: openssl rand -hex 32)")
        raw_values = [secret.get_secret_value() for secret in signing_secrets.values()]
        if len(set(raw_values)) != len(raw_values):
            errors.append(
                "JWT_SECRET_KEY, JWT_REFRESH_SECRET_KEY, SUPER_ADMIN_JWT_SECRET and OTP_HMAC_SECRET "
                "must all be different (Section 4: org and platform JWT systems must never mix)"
            )

        # Algorithmic invariants.
        if self.RAG_CHUNK_OVERLAP_WORDS >= self.RAG_CHUNK_SIZE_WORDS:
            errors.append("RAG_CHUNK_OVERLAP_WORDS must be smaller than RAG_CHUNK_SIZE_WORDS")
        if self.OTP_RESEND_COOLDOWN_SECONDS >= self.OTP_TTL_SECONDS:
            errors.append("OTP_RESEND_COOLDOWN_SECONDS must be smaller than OTP_TTL_SECONDS")

        # AWS static credentials: both or neither (neither = EC2 instance role).
        if (self.AWS_ACCESS_KEY_ID is None) != (self.AWS_SECRET_ACCESS_KEY is None):
            errors.append("Set both AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, or neither")

        # CORS origins must be real origins.
        for origin in self.cors_origins:
            if origin == "*":
                continue
            parts = urlsplit(origin)
            if parts.scheme not in {"http", "https"} or not parts.netloc or parts.path:
                errors.append(f"CORS origin {origin!r} must look like https://app.example.com")

        # ZeptoMail is the configured backend → it must be usable.
        if self.EMAIL_BACKEND == "zeptomail":
            if self.ZEPTOMAIL_SEND_MAIL_TOKEN is None:
                errors.append("ZEPTOMAIL_SEND_MAIL_TOKEN is required when EMAIL_BACKEND=zeptomail")
            if self.ZEPTOMAIL_FROM_EMAIL is None:
                errors.append("ZEPTOMAIL_FROM_EMAIL is required when EMAIL_BACKEND=zeptomail")

        if self.is_production:
            errors.extend(self._production_errors())

        if errors:
            raise ValueError("Invalid Vocai configuration:\n  - " + "\n  - ".join(errors))
        return self

    def _production_errors(self) -> list[str]:
        """Rules that only apply when APP_ENV=production."""
        errors: list[str] = []
        if self.APP_DEBUG:
            errors.append("APP_DEBUG must be false in production")
        if self.DB_ECHO:
            errors.append("DB_ECHO must be false in production (it logs every query and bound parameter)")
        if self.EMAIL_BACKEND == "console":
            errors.append("EMAIL_BACKEND=console is not allowed in production (it logs OTPs)")
        for name in ("APP_BASE_URL", "FRONTEND_URL", "TWILIO_WEBHOOK_BASE_URL", "ZEPTOMAIL_API_BASE_URL"):
            if not getattr(self, name).startswith("https://"):
                errors.append(f"{name} must use https:// in production")
        if "*" in self.cors_origins:
            errors.append("CORS_ORIGINS must not contain '*' in production")
        # Voice pipeline requires its primary LLM, STT, and TTS providers configured.
        primary_provider = self.llm_chain[0][0]
        if not self.llm_provider_configured(primary_provider):
            errors.append(f"Primary LLM provider {primary_provider!r} (first LLM_CHAIN entry) has no credentials")
        if self.DEEPGRAM_API_KEY is None and self.GROQ_API_KEY is None:
            errors.append("At least one STT provider (DEEPGRAM_API_KEY or GROQ_API_KEY) is required in production")
        if (
            self.CARTESIA_API_KEY is None
            and self.SARVAM_API_KEY is None
            and self.ELEVENLABS_API_KEY is None
            and self.GROQ_API_KEY is None
        ):
            errors.append(
                "At least one TTS provider (CARTESIA_API_KEY, SARVAM_API_KEY, ELEVENLABS_API_KEY, or GROQ_API_KEY) is required in production"
            )
        return errors

    # ═════════════════════════════════════════════════════════════════════════
    # Derived values
    # ═════════════════════════════════════════════════════════════════════════

    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def is_test(self) -> bool:
        return self.APP_ENV == "test"

    @property
    def cors_origins(self) -> list[str]:
        """FRONTEND_URL plus any extra CORS_ORIGINS, de-duplicated, order preserved."""
        origins: list[str] = [self.FRONTEND_URL]
        for raw in self.CORS_ORIGINS.split(","):
            origin = raw.strip().rstrip("/")
            if origin and origin not in origins:
                origins.append(origin)
        return origins

    @property
    def celery_broker_url(self) -> str:
        return self.CELERY_BROKER_URL or self.REDIS_URL

    @property
    def celery_result_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.REDIS_URL

    @property
    def voice_ws_base_url(self) -> str:
        """Public WebSocket base for provider media streams, e.g. ``wss://api.example.com``."""
        base = self.TWILIO_WEBHOOK_BASE_URL
        if base.startswith("https://"):
            return "wss://" + base.removeprefix("https://")
        return "ws://" + base.removeprefix("http://")

    @property
    def llm_chain(self) -> list[tuple[str, str]]:
        """``LLM_CHAIN`` parsed into ordered ``(provider, model)`` pairs."""
        pairs: list[tuple[str, str]] = []
        for entry in self.LLM_CHAIN.split(","):
            provider, _, model = entry.partition(":")
            pairs.append((provider.strip(), model.strip()))
        return pairs

    def llm_provider_configured(self, provider: str) -> bool:
        """True if the built-in provider has the credentials it needs."""
        return {
            "groq": self.GROQ_API_KEY is not None,
            "openai": self.OPENAI_API_KEY is not None,
            "gemini": self.GEMINI_API_KEY is not None,
            "custom": self.CUSTOM_LLM_BASE_URL is not None,
            "claude": self.ANTHROPIC_API_KEY is not None,
            "anthropic": self.ANTHROPIC_API_KEY is not None,
        }.get(provider, False)

    def telephony_provider_configured(self, provider: str) -> bool:
        """True if the given telephony provider has API credentials configured."""
        p = provider.lower().strip()
        from app.telephony.base import get_telephony_provider
        try:
            adapter = get_telephony_provider(p)
            return adapter.is_configured()
        except Exception:
            return False

    def provider_cps(self, provider: str) -> int:
        """Calls-per-second cap for a telephony provider account."""
        return {
            "twilio": self.TWILIO_CPS,
            "plivo": self.PLIVO_CPS,
            "exotel": self.EXOTEL_CPS,
        }.get(provider.lower().strip(), 1)

    def provider_max_concurrent_calls(self, provider: str) -> int:
        """Effective global ceiling: the provider account limit, capped by this host's capacity."""
        account_limit = {
            "twilio": self.TWILIO_MAX_CONCURRENT_CALLS,
            "plivo": self.PLIVO_MAX_CONCURRENT_CALLS,
            "exotel": self.EXOTEL_MAX_CONCURRENT_CALLS,
        }.get(provider.lower().strip(), 30)
        return min(account_limit, self.INSTANCE_MAX_CONCURRENT_CALLS)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide cached settings. Tests may call ``get_settings.cache_clear()``."""
    return Settings()  # type: ignore[call-arg]  # required fields come from env / .env


def _export_sdk_environment(cfg: Settings) -> None:
    """Section 11 / Rule 3: make provider keys visible to SDKs that read ``os.environ``
    at client instantiation. Never overwrites a value already set in the real environment."""
    for key in _SDK_ENV_KEYS:
        secret: SecretStr | None = getattr(cfg, key)
        if secret is not None and not os.environ.get(key):
            os.environ[key] = secret.get_secret_value()


settings: Settings = get_settings()
_export_sdk_environment(settings)

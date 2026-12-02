"""
AI provider registry — the ONLY place that knows concrete provider classes.

Change a model or provider order ............ edit ``LLM_CHAIN`` in .env
Point at any OpenAI-compatible server ........ set CUSTOM_LLM_BASE_URL (+ key), use "custom:<model>"
Add a new vendor with its own protocol ....... write an ``LLMProvider`` adapter and call
                                              ``register_llm_provider("vendor", factory)``

API processes use the module-level :data:`ai_registry` (started/stopped by
the FastAPI lifespan). Celery tasks, which run each task under a fresh event
loop, use ``async with task_ai_registry() as ai:``.
"""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
from pydantic import SecretStr

from app.ai.interfaces import EmbeddingProvider, LLMProvider
from app.ai.llm_router import LLMRouter, ModelRoute
from app.ai.providers.anthropic import AnthropicLLM
from app.ai.providers.openai_compatible import OpenAICompatibleLLM
from app.ai.providers.openai_embeddings import OpenAIEmbeddings
from app.ai.providers.sentence_transformer import SentenceTransformerEmbeddings
from app.config import EMBEDDING_DIMENSION, Settings, settings
from app.redis_client import redis

logger = logging.getLogger(__name__)

LLMProviderFactory = Callable[[Settings, httpx.AsyncClient], LLMProvider | None]
"""Build an LLM provider from settings, or return None when it is not configured."""

EmbeddingProviderFactory = Callable[[Settings, httpx.AsyncClient], EmbeddingProvider]
"""Build an Embedding provider from settings."""

_llm_factories: dict[str, LLMProviderFactory] = {}
_embedding_factories: dict[str, EmbeddingProviderFactory] = {}


def register_llm_provider(name: str, factory: LLMProviderFactory) -> None:
    """Extension point: make ``name`` usable in ``LLM_CHAIN``."""
    _llm_factories[name.lower().strip()] = factory


def registered_llm_providers() -> list[str]:
    return sorted(_llm_factories)


def register_embedding_provider(name: str, factory: EmbeddingProviderFactory) -> None:
    """Extension point: make ``name`` usable as ``EMBEDDING_PROVIDER`` in .env."""
    _embedding_factories[name.lower().strip()] = factory


def registered_embedding_providers() -> list[str]:
    return sorted(_embedding_factories)


def _openai_compatible(
    name: str, *, base_url_field: str, api_key_field: str, supports_user_field: bool
) -> LLMProviderFactory:
    def factory(cfg: Settings, client: httpx.AsyncClient) -> LLMProvider | None:
        base_url: str | None = getattr(cfg, base_url_field)
        api_key: SecretStr | None = getattr(cfg, api_key_field)
        if not base_url or not cfg.llm_provider_configured(name):
            return None
        return OpenAICompatibleLLM(
            name=name,
            base_url=base_url,
            api_key=api_key,
            http_client=client,
            default_timeout_seconds=cfg.LLM_REQUEST_TIMEOUT_SECONDS,
            supports_user_field=supports_user_field,
        )

    return factory


register_llm_provider(
    "groq",
    _openai_compatible("groq", base_url_field="GROQ_BASE_URL", api_key_field="GROQ_API_KEY", supports_user_field=True),
)
register_llm_provider(
    "openai",
    _openai_compatible(
        "openai", base_url_field="OPENAI_BASE_URL", api_key_field="OPENAI_API_KEY", supports_user_field=True
    ),
)
register_llm_provider(
    "gemini",
    _openai_compatible(
        "gemini", base_url_field="GEMINI_BASE_URL", api_key_field="GEMINI_API_KEY", supports_user_field=False
    ),
)
register_llm_provider(
    "custom",
    _openai_compatible(
        "custom", base_url_field="CUSTOM_LLM_BASE_URL", api_key_field="CUSTOM_LLM_API_KEY", supports_user_field=False
    ),
)
register_llm_provider(
    "claude",
    lambda cfg, client: (
        AnthropicLLM(
            name="claude",
            base_url=cfg.ANTHROPIC_BASE_URL,
            api_key=cfg.ANTHROPIC_API_KEY,
            workspace_id=cfg.ANTHROPIC_WORKSPACE_ID,
            http_client=client,
            default_timeout_seconds=cfg.LLM_REQUEST_TIMEOUT_SECONDS,
            default_max_tokens=cfg.LLM_DEFAULT_MAX_TOKENS,
        )
        if cfg.ANTHROPIC_API_KEY
        else None
    ),
)
register_llm_provider(
    "anthropic",
    lambda cfg, client: (
        AnthropicLLM(
            name="anthropic",
            base_url=cfg.ANTHROPIC_BASE_URL,
            api_key=cfg.ANTHROPIC_API_KEY,
            workspace_id=cfg.ANTHROPIC_WORKSPACE_ID,
            http_client=client,
            default_timeout_seconds=cfg.LLM_REQUEST_TIMEOUT_SECONDS,
            default_max_tokens=cfg.LLM_DEFAULT_MAX_TOKENS,
        )
        if cfg.ANTHROPIC_API_KEY
        else None
    ),
)

register_embedding_provider(
    "openai",
    lambda cfg, client: OpenAIEmbeddings(
        name="openai",
        api_key=cfg.OPENAI_API_KEY,
        base_url=cfg.OPENAI_BASE_URL,
        model_name=cfg.OPENAI_EMBEDDING_MODEL,
        dimension=EMBEDDING_DIMENSION,
        batch_size=cfg.EMBEDDING_BATCH_SIZE,
        http_client=client,
        timeout_seconds=cfg.LLM_REQUEST_TIMEOUT_SECONDS,
    ),
)
register_embedding_provider(
    "gemini",
    lambda cfg, client: OpenAIEmbeddings(
        name="gemini",
        api_key=cfg.GEMINI_API_KEY,
        base_url=cfg.GEMINI_BASE_URL,
        model_name=cfg.OPENAI_EMBEDDING_MODEL,
        dimension=EMBEDDING_DIMENSION,
        batch_size=cfg.EMBEDDING_BATCH_SIZE,
        http_client=client,
        timeout_seconds=cfg.LLM_REQUEST_TIMEOUT_SECONDS,
    ),
)
register_embedding_provider(
    "custom",
    lambda cfg, client: OpenAIEmbeddings(
        name="custom",
        api_key=cfg.CUSTOM_EMBEDDING_API_KEY or cfg.CUSTOM_LLM_API_KEY,
        base_url=cfg.CUSTOM_EMBEDDING_BASE_URL or cfg.CUSTOM_LLM_BASE_URL or cfg.OPENAI_BASE_URL,
        model_name=cfg.OPENAI_EMBEDDING_MODEL,
        dimension=EMBEDDING_DIMENSION,
        batch_size=cfg.EMBEDDING_BATCH_SIZE,
        http_client=client,
        timeout_seconds=cfg.LLM_REQUEST_TIMEOUT_SECONDS,
    ),
)
register_embedding_provider(
    "sentence-transformers",
    lambda cfg, _client: SentenceTransformerEmbeddings(
        model_name=cfg.EMBEDDING_MODEL_NAME,
        dimension=EMBEDDING_DIMENSION,
        device=cfg.EMBEDDING_DEVICE,
        batch_size=cfg.EMBEDDING_BATCH_SIZE,
    ),
)


class AIRegistry:
    """Owns the shared HTTP client, the LLM router and the embedding provider."""

    def __init__(self, cfg: Settings = settings) -> None:
        self._cfg = cfg
        self._http_client: httpx.AsyncClient | None = None
        self._llm_router: LLMRouter | None = None
        self._embeddings: EmbeddingProvider | None = None

    async def startup(self) -> None:
        if self._http_client is not None:
            return
        cfg = self._cfg
        self._http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.LLM_REQUEST_TIMEOUT_SECONDS, connect=5.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
        providers: dict[str, LLMProvider] = {}
        for provider_name, _model in cfg.llm_chain:
            if provider_name in providers:
                continue
            factory = _llm_factories.get(provider_name)
            if factory is None:
                logger.error("LLM_CHAIN references unknown provider %r", provider_name)
                continue
            provider = factory(cfg, self._http_client)
            if provider is not None:
                providers[provider_name] = provider
        chain = [ModelRoute(provider=p, model=m) for p, m in cfg.llm_chain]
        self._llm_router = LLMRouter(
            providers=providers,
            chain=chain,
            redis=redis,
            failure_threshold=cfg.PROVIDER_CIRCUIT_FAILURE_THRESHOLD,
            recovery_seconds=cfg.PROVIDER_CIRCUIT_RECOVERY_SECONDS,
            quota_switch_threshold=cfg.LLM_QUOTA_SWITCH_THRESHOLD,
            max_retries=cfg.PROVIDER_RETRY_MAX_ATTEMPTS,
            retry_base_delay_seconds=cfg.PROVIDER_RETRY_BASE_DELAY_SECONDS,
            default_temperature=cfg.LLM_DEFAULT_TEMPERATURE,
            default_max_tokens=cfg.LLM_DEFAULT_MAX_TOKENS,
        )
        emb_key = cfg.EMBEDDING_PROVIDER.lower().strip()
        emb_factory = _embedding_factories.get(emb_key) or _embedding_factories["openai"]
        self._embeddings = emb_factory(cfg, self._http_client)
        active = [route.key for route in self._llm_router.chain]
        logger.info(
            "AI registry ready. LLM chain: %s | Embeddings: %s (%dd)",
            " -> ".join(active) if active else "(none configured)",
            self._embeddings.name,
            self._embeddings.dimension,
        )

    async def shutdown(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
        self._http_client = None
        self._llm_router = None

    @property
    def llm_router(self) -> LLMRouter:
        if self._llm_router is None:
            raise RuntimeError("AIRegistry not started; call `await ai_registry.startup()` first")
        return self._llm_router

    @property
    def embeddings(self) -> EmbeddingProvider:
        if self._embeddings is None:
            raise RuntimeError("AIRegistry not started; call `await ai_registry.startup()` first")
        return self._embeddings


ai_registry = AIRegistry()


def get_llm_router() -> LLMRouter:
    """FastAPI dependency."""
    return ai_registry.llm_router


def get_embedding_provider() -> EmbeddingProvider:
    """FastAPI dependency."""
    return ai_registry.embeddings


@asynccontextmanager
async def task_ai_registry() -> AsyncIterator[AIRegistry]:
    """Per-task registry for Celery tasks running under ``asyncio.run()``."""
    registry = AIRegistry()
    await registry.startup()
    try:
        yield registry
    finally:
        await registry.shutdown()

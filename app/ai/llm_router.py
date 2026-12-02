"""
LLM router: one call site, many providers.

``LLMRouter.chat()`` walks the configured chain (``LLM_CHAIN``), e.g.::

    groq:openai/gpt-oss-120b → groq:openai/gpt-oss-20b → gemini:gemini-3.6-flash → openai:gpt-4o-mini

For each route it:

1. skips the route if its circuit breaker is open (shared across workers);
2. skips it if the provider last reported < ``LLM_QUOTA_SWITCH_THRESHOLD`` of
   its token quota remaining (the spec's "switch below 15%" cascade);
3. calls it with bounded retry + jittered backoff for 429/5xx/timeouts;
4. on failure records it on the breaker and falls through to the next route.

The LAST route is always attempted even if its breaker is open or quota is
low — degraded service beats no service. Quota is tracked per provider account
(the key is shared by every tenant), not per organization.
"""

import inspect
import logging
import re
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.ai.errors import AIProviderError, AllProvidersFailedError
from app.ai.interfaces import LLMProvider
from app.ai.resilience import CircuitBreaker, retry_with_backoff
from app.ai.types import ChatMessage, LLMResponse, ToolDefinition
from app.redis_client import global_key

logger = logging.getLogger(__name__)


def _key_safe(value: str) -> str:
    return re.sub(r"[:\s]", "_", value)


@dataclass(frozen=True, slots=True)
class ModelRoute:
    provider: str
    model: str

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"

    @classmethod
    def parse(cls, value: str, *, default_provider: str) -> "ModelRoute":
        """``"groq:openai/gpt-oss-20b"`` → (groq, openai/gpt-oss-20b); a bare model name
        uses ``default_provider`` (agents store just ``{"model": "openai/gpt-oss-120b"}``)."""
        value = value.strip()
        provider, sep, model = value.partition(":")
        if sep and re.fullmatch(r"[a-z0-9_-]+", provider) and model:
            return cls(provider=provider, model=model)
        return cls(provider=default_provider, model=value)


class LLMRouter:
    def __init__(
        self,
        *,
        providers: Mapping[str, LLMProvider],
        chain: Sequence[ModelRoute],
        redis: Redis,
        failure_threshold: int,
        recovery_seconds: int,
        quota_switch_threshold: float,
        max_retries: int,
        retry_base_delay_seconds: float,
        default_temperature: float,
        default_max_tokens: int,
    ) -> None:
        self._providers = dict(providers)
        self._chain = [route for route in chain if route.provider in self._providers]
        skipped = [route.key for route in chain if route.provider not in self._providers]
        if skipped:
            logger.warning("LLM routes skipped (provider not configured): %s", ", ".join(skipped))
        self._redis = redis
        self._failure_threshold = failure_threshold
        self._recovery_seconds = recovery_seconds
        self._quota_switch_threshold = quota_switch_threshold
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay_seconds
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._breakers: dict[str, CircuitBreaker] = {}

    @property
    def chain(self) -> list[ModelRoute]:
        return list(self._chain)

    @property
    def default_provider(self) -> str:
        return self._chain[0].provider if self._chain else ""

    def breaker_for(self, route: ModelRoute) -> CircuitBreaker:
        breaker = self._breakers.get(route.key)
        if breaker is None:
            breaker = CircuitBreaker(
                self._redis,
                f"llm/{_key_safe(route.provider)}/{_key_safe(route.model)}",
                failure_threshold=self._failure_threshold,
                recovery_seconds=self._recovery_seconds,
            )
            self._breakers[route.key] = breaker
        return breaker

    def _quota_key(self, route: ModelRoute) -> str:
        return global_key("ai", "quota", _key_safe(route.provider), _key_safe(route.model))

    async def _quota_low(self, route: ModelRoute) -> bool:
        if time.monotonic() < CircuitBreaker._redis_down_until:
            return False
        try:
            raw = await self._redis.get(self._quota_key(route))
        except RedisError:
            CircuitBreaker._redis_down_until = time.monotonic() + 30.0
            return False
        return raw is not None and float(raw) < self._quota_switch_threshold

    async def _remember_quota(self, route: ModelRoute, response: LLMResponse) -> None:
        if time.monotonic() < CircuitBreaker._redis_down_until:
            return
        ratio = response.rate_limit.remaining_ratio
        if ratio is None:
            return
        ttl = max(1, int(response.rate_limit.reset_seconds or 60))
        try:
            await self._redis.set(self._quota_key(route), f"{ratio:.4f}", ex=ttl)
        except RedisError:
            CircuitBreaker._redis_down_until = time.monotonic() + 30.0
            logger.warning("Could not store quota for %s", route.key)

    def _ordered_routes(self, preferred: ModelRoute | str | None) -> list[ModelRoute]:
        if preferred is None:
            return self.chain
        if isinstance(preferred, str):
            preferred = ModelRoute.parse(preferred, default_provider=self.default_provider)
        if preferred.provider not in self._providers:
            logger.warning("Preferred LLM route %s has no configured provider; using chain", preferred.key)
            return self.chain
        return [preferred, *[route for route in self._chain if route != preferred]]

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        preferred: ModelRoute | str | None = None,
        max_retries: int | None = None,
        user: str | None = None,
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        """Complete a chat through the first healthy route.

        ``preferred`` (e.g. an agent's ``llm_config["model"]``) is tried first.
        Pass ``max_retries=0`` on the real-time voice path, where falling back
        immediately is faster than retrying.
        """
        routes = self._ordered_routes(preferred)
        if not routes:
            raise AllProvidersFailedError(
                ["No LLM provider has credentials: set GROQ_API_KEY (or another provider in LLM_CHAIN) in .env"]
            )
        failures: list[str] = []
        attempted: list[str] = []
        retries = self._max_retries if max_retries is None else max_retries

        for index, route in enumerate(routes):
            is_last = index == len(routes) - 1
            breaker = self.breaker_for(route)
            if not is_last and await breaker.is_open():
                failures.append(f"{route.key}: circuit open")
                continue
            if not is_last and await self._quota_low(route):
                failures.append(f"{route.key}: quota below threshold")
                continue

            provider = self._providers[route.provider]
            attempted.append(route.key)

            async def _call(provider: LLMProvider = provider, route: ModelRoute = route) -> LLMResponse:
                return await provider.chat(
                    messages,
                    model=route.model,
                    tools=tools,
                    tool_choice=tool_choice,
                    temperature=self._default_temperature if temperature is None else temperature,
                    max_tokens=self._default_max_tokens if max_tokens is None else max_tokens,
                    response_format=response_format,
                    user=user,
                    timeout_seconds=timeout_seconds,
                )

            try:
                response = await retry_with_backoff(
                    _call, max_attempts=retries, base_delay_seconds=self._retry_base_delay
                )
            except AIProviderError as exc:
                if exc.trips_breaker:
                    await breaker.record_failure()
                failures.append(f"{route.key}: {exc}")
                logger.warning("LLM route %s failed (%s); falling back", route.key, exc.__class__.__name__)
                continue

            await breaker.record_success()
            await self._remember_quota(route, response)
            if index > 0:
                logger.info("LLM served by fallback route %s", route.key)
            return replace(response, attempted_routes=attempted)

        raise AllProvidersFailedError(failures)

    async def stream_chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        preferred: ModelRoute | str | None = None,
        user: str | None = None,
        timeout_seconds: float | None = None,
    ) -> AsyncIterator[str]:
        """Stream chat tokens through the first healthy route."""
        routes = self._ordered_routes(preferred)
        if not routes:
            raise AllProvidersFailedError(
                ["No LLM provider has credentials: set GROQ_API_KEY (or another provider in LLM_CHAIN) in .env"]
            )
        failures: list[str] = []

        for index, route in enumerate(routes):
            is_last = index == len(routes) - 1
            breaker = self.breaker_for(route)
            if not is_last and await breaker.is_open():
                failures.append(f"{route.key}: circuit open")
                continue
            if not is_last and await self._quota_low(route):
                failures.append(f"{route.key}: quota below threshold")
                continue

            provider = self._providers[route.provider]
            if hasattr(provider, "stream_chat"):
                try:
                    stream = provider.stream_chat(
                        messages,
                        model=route.model,
                        temperature=self._default_temperature if temperature is None else temperature,
                        max_tokens=self._default_max_tokens if max_tokens is None else max_tokens,
                        user=user,
                        timeout_seconds=timeout_seconds,
                    )
                    if inspect.iscoroutine(stream):
                        stream = await stream

                    async for token in stream:
                        yield token
                    await breaker.record_success()
                    return
                except AIProviderError as exc:
                    if exc.trips_breaker:
                        await breaker.record_failure()
                    failures.append(f"{route.key}: {exc}")
                    logger.warning("LLM route %s stream failed (%s); falling back", route.key, exc.__class__.__name__)
                    continue
                except Exception as exc:
                    failures.append(f"{route.key}: {exc}")
                    logger.warning("LLM route %s stream failed (%s); falling back", route.key, exc)
                    continue
            else:
                try:
                    resp = await provider.chat(
                        messages,
                        model=route.model,
                        temperature=self._default_temperature if temperature is None else temperature,
                        max_tokens=self._default_max_tokens if max_tokens is None else max_tokens,
                        user=user,
                        timeout_seconds=timeout_seconds,
                    )
                    if resp.content:
                        yield resp.content
                    await breaker.record_success()
                    await self._remember_quota(route, resp)
                    return
                except AIProviderError as exc:
                    if exc.trips_breaker:
                        await breaker.record_failure()
                    failures.append(f"{route.key}: {exc}")
                    logger.warning("LLM route %s chat failed (%s); falling back", route.key, exc.__class__.__name__)
                    continue

        raise AllProvidersFailedError(failures)

    async def status(self) -> list[dict[str, Any]]:
        """Operational view of every route: breaker state and last known quota."""
        report: list[dict[str, Any]] = []
        for position, route in enumerate(self._chain):
            snapshot = await self.breaker_for(route).snapshot()
            try:
                quota = await self._redis.get(self._quota_key(route))
            except RedisError:
                quota = None
            report.append(
                {
                    "position": position,
                    "route": route.key,
                    "circuit": snapshot.get("state"),
                    "reopens_in_seconds": snapshot.get("reopens_in_seconds", 0),
                    "recent_failures": snapshot.get("recent_failures", 0),
                    "quota_remaining_ratio": float(quota) if quota is not None else None,
                }
            )
        return report

"""LLM router behaviour with fake providers and an in-memory Redis stand-in."""

from collections.abc import Sequence
from typing import Any

import pytest

from app.ai.errors import (
    AllProvidersFailedError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from app.ai.llm_router import LLMRouter, ModelRoute
from app.ai.types import ChatMessage, LLMResponse, RateLimitInfo


class FakeRedis:
    """Implements just the commands the router and circuit breaker use."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def exists(self, *keys: str) -> int:
        return sum(key in self.data for key in keys)

    async def delete(self, *keys: str) -> int:
        return sum(self.data.pop(key, None) is not None for key in keys)

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def set(self, key: str, value: Any, ex: int | None = None) -> bool:
        self.data[key] = value
        return True

    async def ttl(self, key: str) -> int:
        return 60 if key in self.data else -2

    async def eval(
        self,
        _script: str,
        _numkeys: int,
        failures_key: str,
        open_key: str,
        _window: int,
        threshold: int,
        _recovery: int,
    ) -> int:
        self.data[failures_key] = int(self.data.get(failures_key, 0)) + 1
        if self.data[failures_key] >= threshold:
            self.data[open_key] = "1"
            self.data.pop(failures_key, None)
            return 1
        return 0


class FakeProvider:
    def __init__(self, name: str, behaviour: dict[str, Exception | str]) -> None:
        self.name = name
        self.behaviour = behaviour
        self.calls: list[str] = []

    async def chat(self, messages: Sequence[ChatMessage], *, model: str, **_: Any) -> LLMResponse:
        self.calls.append(model)
        outcome = self.behaviour[model]
        if isinstance(outcome, Exception):
            raise outcome
        return LLMResponse(
            content=outcome,
            provider=self.name,
            model=model,
            rate_limit=RateLimitInfo(remaining_tokens=50, limit_tokens=1000, reset_seconds=30),
        )


def make_router(providers: dict[str, FakeProvider], chain: list[str], redis: FakeRedis) -> LLMRouter:
    return LLMRouter(
        providers=providers,
        chain=[ModelRoute.parse(item, default_provider="groq") for item in chain],
        redis=redis,  # type: ignore[arg-type]
        failure_threshold=2,
        recovery_seconds=60,
        quota_switch_threshold=0.15,
        max_retries=0,
        retry_base_delay_seconds=0.01,
        default_temperature=0.7,
        default_max_tokens=150,
    )


MESSAGES: list[ChatMessage] = [{"role": "user", "content": "hi"}]


async def test_primary_success() -> None:
    groq = FakeProvider("groq", {"big": "hello"})
    router = make_router({"groq": groq}, ["groq:big"], FakeRedis())
    response = await router.chat(MESSAGES)
    assert response.content == "hello" and response.attempted_routes == ["groq:big"]


async def test_falls_back_when_primary_rate_limited() -> None:
    groq = FakeProvider("groq", {"big": ProviderRateLimitError("429", provider="groq", model="big")})
    gemini = FakeProvider("gemini", {"flash": "from gemini"})
    router = make_router({"groq": groq, "gemini": gemini}, ["groq:big", "gemini:flash"], FakeRedis())
    response = await router.chat(MESSAGES)
    assert response.provider == "gemini"
    assert response.attempted_routes == ["groq:big", "gemini:flash"]


async def test_circuit_opens_and_skips_failing_route() -> None:
    redis = FakeRedis()
    groq = FakeProvider("groq", {"big": ProviderUnavailableError("503", provider="groq", model="big")})
    openai = FakeProvider("openai", {"mini": "ok"})
    router = make_router({"groq": groq, "openai": openai}, ["groq:big", "openai:mini"], redis)
    await router.chat(MESSAGES)
    await router.chat(MESSAGES)  # second failure opens the breaker (threshold=2)
    await router.chat(MESSAGES)
    assert groq.calls == ["big", "big"]  # third request skipped groq entirely


async def test_bad_request_does_not_trip_breaker() -> None:
    redis = FakeRedis()
    groq = FakeProvider("groq", {"big": ProviderRequestError("400", provider="groq", model="big")})
    openai = FakeProvider("openai", {"mini": "ok"})
    router = make_router({"groq": groq, "openai": openai}, ["groq:big", "openai:mini"], redis)
    for _ in range(3):
        await router.chat(MESSAGES)
    assert groq.calls == ["big", "big", "big"]


async def test_low_quota_switches_to_next_route() -> None:
    redis = FakeRedis()
    groq = FakeProvider("groq", {"big": "first"})
    openai = FakeProvider("openai", {"mini": "second"})
    router = make_router({"groq": groq, "openai": openai}, ["groq:big", "openai:mini"], redis)
    first = await router.chat(MESSAGES)  # reports 50/1000 = 5% remaining
    second = await router.chat(MESSAGES)
    assert first.provider == "groq" and second.provider == "openai"


async def test_preferred_route_is_tried_first() -> None:
    groq = FakeProvider("groq", {"big": "groq"})
    openai = FakeProvider("openai", {"mini": "openai"})
    router = make_router({"groq": groq, "openai": openai}, ["groq:big", "openai:mini"], FakeRedis())
    response = await router.chat(MESSAGES, preferred="openai:mini")
    assert response.provider == "openai"


async def test_all_routes_fail() -> None:
    groq = FakeProvider("groq", {"big": ProviderUnavailableError("down", provider="groq", model="big")})
    router = make_router({"groq": groq}, ["groq:big"], FakeRedis())
    with pytest.raises(AllProvidersFailedError):
        await router.chat(MESSAGES)


def test_model_route_parsing() -> None:
    assert ModelRoute.parse("openai/gpt-oss-120b", default_provider="groq") == ModelRoute("groq", "openai/gpt-oss-120b")
    assert ModelRoute.parse("custom:llama3.1:8b", default_provider="groq") == ModelRoute("custom", "llama3.1:8b")


async def test_openai_embeddings_384_dimensions() -> None:
    import httpx
    from pydantic import SecretStr
    from app.ai.providers.openai_embeddings import OpenAIEmbeddings

    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        data = [
            {"index": i, "embedding": [float(i + 1) / 100.0] * 384}
            for i in range(len(body["input"]))
        ]
        return httpx.Response(200, json={"object": "list", "data": data, "model": body["model"]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        embedder = OpenAIEmbeddings(
            api_key=SecretStr("sk-test-key"),
            model_name="text-embedding-3-small",
            dimension=384,
            batch_size=2,
            http_client=client,
        )
        vecs = await embedder.embed(["hello world", "second chunk", "third chunk"])
        assert len(vecs) == 3
        assert all(len(v) == 384 for v in vecs)
        assert len(captured_payloads) == 2
        assert captured_payloads[0]["dimensions"] == 384
        assert captured_payloads[0]["model"] == "text-embedding-3-small"
        assert captured_payloads[0]["input"] == ["hello world", "second chunk"]
        assert captured_payloads[1]["input"] == ["third chunk"]

        qvec = await embedder.embed_query("search query")
        assert len(qvec) == 384


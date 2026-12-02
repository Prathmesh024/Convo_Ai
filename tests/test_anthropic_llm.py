"""
Tests for AnthropicLLM provider adapter and automatic router cascade to Gemini on limit exceeded.
"""

import json
from collections.abc import AsyncIterator
from typing import Any
import httpx
import pytest
from pydantic import SecretStr

from app.ai.errors import (
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderUnavailableError,
)
from app.ai.llm_router import LLMRouter, ModelRoute
from app.ai.providers.anthropic import AnthropicLLM
from app.ai.types import ChatMessage, LLMResponse, ToolDefinition
from tests.test_llm_router import FakeRedis


def make_mock_client(handler) -> httpx.AsyncClient:
    transport = httpx.MockTransport(handler)
    return httpx.AsyncClient(transport=transport)


@pytest.mark.asyncio
async def test_anthropic_chat_success() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        assert request.headers.get("x-api-key") == "sk-ant-test-key"
        assert request.headers.get("anthropic-version") == "2023-06-01"

        payload = json.loads(request.content)
        assert payload["model"] == "claude-3-5-haiku-20241022"
        assert payload["system"] == "You are a helpful assistant."
        assert payload["messages"] == [{"role": "user", "content": "Hello Claude!"}]

        body = {
            "id": "msg_123",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-haiku-20241022",
            "content": [{"type": "text", "text": "Hello! How can I help you?"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 15, "output_tokens": 20},
        }
        headers = {
            "anthropic-ratelimit-tokens-remaining": "50000",
            "anthropic-ratelimit-tokens-limit": "100000",
            "anthropic-ratelimit-tokens-reset": "15s",
        }
        return httpx.Response(200, json=body, headers=headers)

    client = make_mock_client(handler)
    provider = AnthropicLLM(
        name="claude",
        api_key=SecretStr("sk-ant-test-key"),
        http_client=client,
    )

    messages: list[ChatMessage] = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Hello Claude!"},
    ]

    resp = await provider.chat(messages, model="claude-3-5-haiku")
    assert resp.provider == "claude"
    assert resp.content == "Hello! How can I help you?"
    assert resp.usage.prompt_tokens == 15
    assert resp.usage.completion_tokens == 20
    assert resp.usage.total_tokens == 35
    assert resp.rate_limit.remaining_tokens == 50000
    assert resp.rate_limit.limit_tokens == 100000
    assert resp.rate_limit.remaining_ratio == 0.5


@pytest.mark.asyncio
async def test_anthropic_chat_tools() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert len(payload["tools"]) == 1
        assert payload["tools"][0]["name"] == "book_appointment"

        body = {
            "id": "msg_tool_456",
            "type": "message",
            "role": "assistant",
            "model": "claude-3-5-haiku-20241022",
            "content": [
                {
                    "type": "tool_use",
                    "id": "call_abc",
                    "name": "book_appointment",
                    "input": {"time": "10:00 AM", "date": "tomorrow"},
                }
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 25, "output_tokens": 30},
        }
        return httpx.Response(200, json=body)

    client = make_mock_client(handler)
    provider = AnthropicLLM(
        name="claude",
        api_key=SecretStr("sk-ant-test-key"),
        http_client=client,
    )

    tools: list[ToolDefinition] = [
        {
            "type": "function",
            "function": {
                "name": "book_appointment",
                "description": "Book a doctor visit",
                "parameters": {"type": "object", "properties": {"time": {"type": "string"}}},
            },
        }
    ]

    resp = await provider.chat(
        [{"role": "user", "content": "Book me for 10am tomorrow"}],
        model="claude-3-5-haiku",
        tools=tools,
    )
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "book_appointment"
    assert resp.tool_calls[0].id == "call_abc"
    args = json.loads(resp.tool_calls[0].arguments)
    assert args["time"] == "10:00 AM"


@pytest.mark.asyncio
async def test_anthropic_streaming() -> None:
    sse_lines = [
        b'event: message_start\r\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"claude-3-5-haiku-20241022"}}\r\n\r\n',
        b'event: content_block_start\r\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\r\n\r\n',
        b'event: content_block_delta\r\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Certainly,"}}\r\n\r\n',
        b'event: content_block_delta\r\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" how can I help?"}}\r\n\r\n',
        b'event: content_block_stop\r\ndata: {"type":"content_block_stop","index":0}\r\n\r\n',
        b'event: message_delta\r\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":8}}\r\n\r\n',
        b'event: message_stop\r\ndata: {"type":"message_stop"}\r\n\r\n',
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"".join(sse_lines))

    client = make_mock_client(handler)
    provider = AnthropicLLM(
        name="claude",
        api_key=SecretStr("sk-ant-test-key"),
        http_client=client,
    )

    tokens = []
    async for tok in provider.stream_chat([{"role": "user", "content": "Hi"}], model="claude-3-5-haiku"):
        tokens.append(tok)

    assert tokens == ["Certainly,", " how can I help?"]


@pytest.mark.asyncio
async def test_anthropic_error_mapping() -> None:
    # 429 -> ProviderRateLimitError
    client_429 = make_mock_client(
        lambda req: httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "Tokens exceeded"}})
    )
    p_429 = AnthropicLLM(name="claude", api_key=SecretStr("k"), http_client=client_429)
    with pytest.raises(ProviderRateLimitError) as exc:
        await p_429.chat([{"role": "user", "content": "hi"}], model="claude-3-5-haiku")
    assert "Tokens exceeded" in str(exc.value)

    # 529 -> ProviderUnavailableError (Overloaded)
    client_529 = make_mock_client(
        lambda req: httpx.Response(529, json={"error": {"type": "overloaded_error", "message": "Overloaded"}})
    )
    p_529 = AnthropicLLM(name="claude", api_key=SecretStr("k"), http_client=client_529)
    with pytest.raises(ProviderUnavailableError):
        await p_529.chat([{"role": "user", "content": "hi"}], model="claude-3-5-haiku")

    # 401 -> ProviderAuthError
    client_401 = make_mock_client(
        lambda req: httpx.Response(401, json={"error": {"type": "authentication_error", "message": "Bad API key"}})
    )
    p_401 = AnthropicLLM(name="claude", api_key=SecretStr("k"), http_client=client_401)
    with pytest.raises(ProviderAuthError):
        await p_401.chat([{"role": "user", "content": "hi"}], model="claude-3-5-haiku")


@pytest.mark.asyncio
async def test_claude_to_gemini_automatic_cascade_on_limit_exceeded() -> None:
    """
    Test that when Claude rate limit is exceeded (HTTP 429), the LLMRouter
    automatically trips the circuit breaker and shifts to Gemini seamlessly.
    """
    # Claude client returns 429 Rate Limit Exceeded
    claude_client = make_mock_client(
        lambda req: httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "Rate limit exceeded"}})
    )
    claude_provider = AnthropicLLM(
        name="claude",
        api_key=SecretStr("sk-ant-test"),
        http_client=claude_client,
    )

    # Gemini client returns 200 OK (with SSE when streaming)
    async def gemini_handler(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        if payload.get("stream"):
            sse = b'data: {"choices":[{"delta":{"content":"Gemini answered your query!"}}]}\r\n\r\ndata: [DONE]\r\n\r\n'
            return httpx.Response(200, content=sse)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "Gemini answered your query!"}}],
                "model": "gemini-3.6-flash",
                "usage": {"total_tokens": 20},
            },
        )

    from app.ai.providers.openai_compatible import OpenAICompatibleLLM

    gemini_client = make_mock_client(gemini_handler)
    gemini_provider = OpenAICompatibleLLM(
        name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key=SecretStr("gemini-test-key"),
        http_client=gemini_client,
        default_timeout_seconds=5.0,
    )

    redis = FakeRedis()
    router = LLMRouter(
        providers={"claude": claude_provider, "gemini": gemini_provider},
        chain=[
            ModelRoute.parse("claude:claude-3-5-haiku", default_provider="claude"),
            ModelRoute.parse("gemini:gemini-3.6-flash", default_provider="gemini"),
        ],
        redis=redis,  # type: ignore[arg-type]
        failure_threshold=1,
        recovery_seconds=60,
        quota_switch_threshold=0.15,
        max_retries=0,
        retry_base_delay_seconds=0.01,
        default_temperature=0.7,
        default_max_tokens=150,
    )

    # 1. Non-streaming call: Claude 429 fails -> shifts to Gemini!
    resp = await router.chat([{"role": "user", "content": "Hello"}])
    assert resp.provider == "gemini"
    assert resp.content == "Gemini answered your query!"
    assert resp.attempted_routes == ["claude:claude-3-5-haiku", "gemini:gemini-3.6-flash"]

    # 2. Verify subsequent call skips Claude entirely (circuit open) and goes straight to Gemini
    resp2 = await router.chat([{"role": "user", "content": "Second query"}])
    assert resp2.provider == "gemini"
    assert resp2.attempted_routes == ["gemini:gemini-3.6-flash"]

    # 3. Test streaming cascade: reset breaker, Claude streams 429 -> shifts to Gemini streaming
    await redis.delete("vocai:circuit:llm/claude/claude-3-5-haiku:open")

    stream_tokens = []
    async for token in router.stream_chat([{"role": "user", "content": "Stream query"}]):
        stream_tokens.append(token)
    assert "".join(stream_tokens) == "Gemini answered your query!"

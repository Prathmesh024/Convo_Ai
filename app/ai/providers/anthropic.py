"""
Anthropic Claude LLM provider adapter.

Connects to https://api.anthropic.com/v1/messages using httpx.
Supports:
  - Claude 3.5 Haiku, Claude 3.5 Sonnet, Claude 3 Opus
  - OpenAI-to-Anthropic chat message translation (system prompt, alternating roles, tool definitions)
  - Real-time token streaming with SSE event parsing (content_block_delta / text_delta)
  - Automatic quota & rate-limit header parsing (anthropic-ratelimit-*)
  - Automatic fallback on HTTP 429 (Rate limit) and HTTP 529 (Overloaded)
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
from pydantic import SecretStr

from app.ai.errors import (
    AIProviderError,
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from app.ai.providers.openai_compatible import _int_header, parse_duration_seconds
from app.ai.types import (
    ChatMessage,
    LLMResponse,
    LLMUsage,
    RateLimitInfo,
    ToolCall,
    ToolDefinition,
)

logger = logging.getLogger(__name__)

# Model aliases for convenience
_MODEL_ALIASES: dict[str, str] = {
    "claude-3-5-haiku": "claude-3-5-haiku-20241022",
    "claude-3-5-sonnet": "claude-3-5-sonnet-20241022",
    "claude-3-haiku": "claude-3-haiku-20240307",
    "claude-3-opus": "claude-3-opus-20240229",
}

ANTHROPIC_API_VERSION = "2023-06-01"


class AnthropicLLM:
    """LLMProvider implementation for Anthropic Claude messages API."""

    def __init__(
        self,
        *,
        name: str = "claude",
        base_url: str = "https://api.anthropic.com",
        api_key: SecretStr | None,
        workspace_id: str | None = None,
        http_client: httpx.AsyncClient,
        default_timeout_seconds: float = 10.0,
        default_max_tokens: int = 1024,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self._url = f"{base_url.rstrip('/')}/v1/messages"
        self._api_key = api_key
        self._workspace_id = workspace_id
        self._client = http_client
        self._default_timeout = default_timeout_seconds
        self._default_max_tokens = default_max_tokens
        self._extra_headers = extra_headers or {}

    def _prepare_payload(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        tools: Sequence[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        stream: bool = False,
    ) -> dict[str, Any]:
        actual_model = _MODEL_ALIASES.get(model, model)

        # 1. Separate system prompt from conversational user/assistant messages
        system_prompts: list[str] = []
        anthropic_messages: list[dict[str, Any]] = []

        for msg in messages:
            role = msg.get("role")
            content = msg.get("content") or ""

            if role == "system":
                if content.strip():
                    system_prompts.append(content.strip())
            elif role == "tool":
                # Convert tool response into Anthropic's tool_result user message
                anthropic_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": msg.get("tool_call_id") or "",
                                "content": content,
                            }
                        ],
                    }
                )
            elif role == "assistant":
                tool_calls = msg.get("tool_calls") or []
                if tool_calls:
                    content_blocks: list[dict[str, Any]] = []
                    if content:
                        content_blocks.append({"type": "text", "text": content})
                    for call in tool_calls:
                        fn = call.get("function") or {}
                        try:
                            args = json.loads(fn.get("arguments") or "{}")
                        except Exception:
                            args = {}
                        content_blocks.append(
                            {
                                "type": "tool_use",
                                "id": call.get("id") or "",
                                "name": fn.get("name") or "",
                                "input": args,
                            }
                        )
                    anthropic_messages.append({"role": "assistant", "content": content_blocks})
                else:
                    anthropic_messages.append({"role": "assistant", "content": content})
            else:  # "user"
                anthropic_messages.append({"role": "user", "content": content})

        # Ensure conversation starts with user message if not empty
        if anthropic_messages and anthropic_messages[0]["role"] != "user":
            anthropic_messages.insert(0, {"role": "user", "content": "Hello"})

        # Anthropic requires strictly alternating user/assistant messages: merge adjacent same-role messages
        merged_messages: list[dict[str, Any]] = []
        for m in anthropic_messages:
            if not merged_messages:
                merged_messages.append(m)
                continue
            prev = merged_messages[-1]
            if prev["role"] == m["role"] and isinstance(prev["content"], str) and isinstance(m["content"], str):
                prev["content"] = f"{prev['content']}\n\n{m['content']}"
            else:
                merged_messages.append(m)

        payload: dict[str, Any] = {
            "model": actual_model,
            "messages": merged_messages or [{"role": "user", "content": "Hello"}],
            "max_tokens": max_tokens or self._default_max_tokens,
        }

        if system_prompts:
            payload["system"] = "\n\n".join(system_prompts)

        if temperature is not None:
            payload["temperature"] = temperature

        if stream:
            payload["stream"] = True

        # Translate tools if provided
        if tools:
            anthropic_tools = []
            for t in tools:
                fn = t.get("function") or {}
                anthropic_tools.append(
                    {
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
            payload["tools"] = anthropic_tools

            if tool_choice:
                if isinstance(tool_choice, str):
                    if tool_choice == "auto":
                        payload["tool_choice"] = {"type": "auto"}
                    elif tool_choice in ("any", "required"):
                        payload["tool_choice"] = {"type": "any"}
                elif isinstance(tool_choice, dict) and "function" in tool_choice:
                    fn_name = tool_choice["function"].get("name")
                    if fn_name:
                        payload["tool_choice"] = {"type": "tool", "name": fn_name}

        return payload

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": ANTHROPIC_API_VERSION,
            **self._extra_headers,
        }
        if self._api_key is not None:
            headers["x-api-key"] = self._api_key.get_secret_value()
        if self._workspace_id:
            headers["anthropic-workspace-id"] = self._workspace_id
        return headers

    async def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        tools: Sequence[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        user: str | None = None,
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        """Call Claude non-streaming and return standardized LLMResponse."""
        payload = self._prepare_payload(
            messages,
            model=model,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )

        headers = self._headers()
        started = time.perf_counter()
        timeout = timeout_seconds or self._default_timeout

        try:
            response = await self._client.post(self._url, json=payload, headers=headers, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("request timed out", provider=self.name, model=model) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(f"transport error: {exc}", provider=self.name, model=model) from exc

        latency_ms = int((time.perf_counter() - started) * 1000)

        if response.status_code >= 400:
            raise self._error_for(response, model)

        try:
            data = response.json()
        except Exception as exc:
            raise ProviderUnavailableError("malformed response body", provider=self.name, model=model) from exc

        # Extract text and tool calls from Claude content blocks
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for block in data.get("content") or []:
            block_type = block.get("type")
            if block_type == "text":
                text_parts.append(block.get("text") or "")
            elif block_type == "tool_use":
                call_id = str(block.get("id") or "")
                fn_name = str(block.get("name") or "")
                raw_input = block.get("input") or {}
                tool_calls.append(
                    ToolCall(
                        id=call_id,
                        name=fn_name,
                        arguments=json.dumps(raw_input) if isinstance(raw_input, dict) else str(raw_input),
                    )
                )

        combined_text = "\n".join(text_parts).strip() if text_parts else None
        usage_data = data.get("usage") or {}
        prompt_tokens = int(usage_data.get("input_tokens") or 0)
        completion_tokens = int(usage_data.get("output_tokens") or 0)

        # Parse Anthropic rate limit headers (anthropic-ratelimit-*)
        rate_info = RateLimitInfo(
            remaining_tokens=_int_header(response.headers, "anthropic-ratelimit-tokens-remaining"),
            limit_tokens=_int_header(response.headers, "anthropic-ratelimit-tokens-limit"),
            reset_seconds=parse_duration_seconds(response.headers.get("anthropic-ratelimit-tokens-reset")),
        )

        return LLMResponse(
            content=combined_text,
            provider=self.name,
            model=str(data.get("model") or model),
            tool_calls=tool_calls,
            finish_reason=data.get("stop_reason"),
            usage=LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            rate_limit=rate_info,
            latency_ms=latency_ms,
        )

    async def stream_chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        user: str | None = None,
        timeout_seconds: float | None = None,
    ) -> AsyncIterator[str]:
        """Stream Claude response tokens in real-time as they arrive."""
        payload = self._prepare_payload(
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )

        headers = self._headers()
        timeout = timeout_seconds or self._default_timeout

        try:
            async with self._client.stream(
                "POST", self._url, json=payload, headers=headers, timeout=timeout
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise self._error_for(response, model)

                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data: "):
                        continue

                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break

                    try:
                        event_data = json.loads(data_str)
                    except Exception:
                        continue

                    event_type = event_data.get("type")
                    if event_type == "content_block_delta":
                        delta = event_data.get("delta") or {}
                        if delta.get("type") == "text_delta":
                            text = delta.get("text")
                            if text:
                                yield text
                    elif event_type == "error":
                        err = event_data.get("error") or {}
                        raise ProviderUnavailableError(
                            str(err.get("message") or "Claude stream error"),
                            provider=self.name,
                            model=model,
                        )
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("request timed out", provider=self.name, model=model) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(f"transport error: {exc}", provider=self.name, model=model) from exc

    def _error_for(self, response: httpx.Response, model: str) -> AIProviderError:
        detail = response.text[:300]
        try:
            body = response.json()
            if isinstance(body, dict):
                error_obj = body.get("error")
                if isinstance(error_obj, dict) and error_obj.get("message"):
                    detail = str(error_obj["message"])[:300]
        except ValueError:
            pass

        status = response.status_code
        message = f"HTTP {status}: {detail}"
        common = {"provider": self.name, "model": model, "status_code": status}

        if status == 429:
            retry_after = parse_duration_seconds(response.headers.get("retry-after"))
            return ProviderRateLimitError(message, retry_after_seconds=retry_after, **common)
        if status in (401, 403):
            return ProviderAuthError(message, **common)
        if status in (500, 502, 503, 504, 529):
            # 529 = Anthropic Overloaded (falls back to next LLM in chain)
            return ProviderUnavailableError(message, **common)
        return ProviderRequestError(message, **common)

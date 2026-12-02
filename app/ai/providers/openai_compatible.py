"""
One adapter for every OpenAI-compatible chat-completions API.

Groq (``https://api.groq.com/openai/v1``), OpenAI, Google Gemini's
OpenAI-compatible endpoint, and self-hosted servers (vLLM, Ollama, LM Studio,
Azure/Together/Fireworks gateways) all speak the same ``/chat/completions``
protocol, including function calling. Talking to them over plain ``httpx``
means:

* switching vendor is a base-URL + key change, not a new SDK;
* one code path for tool calling, errors, timeouts and quota headers;
* no SDK reading keys from ``os.environ`` at import time (Section 11 / Rule 3
  becomes moot for LLM calls).
"""

import json
import logging
import re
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
from app.ai.types import ChatMessage, LLMResponse, LLMUsage, RateLimitInfo, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration_seconds(value: str | None) -> float | None:
    """Parse provider durations such as ``"7.66s"``, ``"2m59.5s"``, ``"120ms"`` or ``"30"``."""
    if not value:
        return None
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    parts = _DURATION_PART.findall(value)
    if not parts:
        return None
    multiplier = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
    return sum(float(amount) * multiplier[unit] for amount, unit in parts)


def _int_header(headers: httpx.Headers, name: str) -> int | None:
    raw = headers.get(name)
    try:
        return int(float(raw)) if raw is not None else None
    except ValueError:
        return None


class OpenAICompatibleLLM:
    """``LLMProvider`` implementation for any OpenAI-compatible endpoint."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: SecretStr | None,
        http_client: httpx.AsyncClient,
        default_timeout_seconds: float,
        supports_user_field: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._api_key = api_key
        self._client = http_client
        self._default_timeout = default_timeout_seconds
        self._supports_user_field = supports_user_field
        self._extra_headers = extra_headers or {}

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
        # Transparently map sunsetted Gemini models to active generation
        if self.name == "gemini" and model in ("gemini-2.5-flash", "models/gemini-2.5-flash"):
            model = "gemini-3.6-flash"

        payload: dict[str, Any] = {"model": model, "messages": list(messages)}
        if tools:
            payload["tools"] = list(tools)
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format is not None:
            payload["response_format"] = response_format
        if user and self._supports_user_field:
            payload["user"] = user

        headers = {"Content-Type": "application/json", **self._extra_headers}
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value()}"

        started = time.perf_counter()
        try:
            response = await self._client.post(
                self._url, json=payload, headers=headers, timeout=timeout_seconds or self._default_timeout
            )
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("request timed out", provider=self.name, model=model) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(f"transport error: {exc}", provider=self.name, model=model) from exc
        latency_ms = int((time.perf_counter() - started) * 1000)

        if response.status_code >= 400:
            raise self._error_for(response, model)

        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice.get("message") or {}
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderUnavailableError("malformed response body", provider=self.name, model=model) from exc

        tool_calls: list[ToolCall] = []
        for raw_call in message.get("tool_calls") or []:
            function = raw_call.get("function") or {}
            if function.get("name"):
                tool_calls.append(
                    ToolCall(
                        id=str(raw_call.get("id") or ""),
                        name=str(function["name"]),
                        arguments=str(function.get("arguments") or "{}"),
                    )
                )

        usage_raw = data.get("usage") or {}
        return LLMResponse(
            content=message.get("content"),
            provider=self.name,
            model=str(data.get("model") or model),
            tool_calls=tool_calls,
            finish_reason=choice.get("finish_reason"),
            usage=LLMUsage(
                prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                completion_tokens=int(usage_raw.get("completion_tokens") or 0),
                total_tokens=int(usage_raw.get("total_tokens") or 0),
            ),
            rate_limit=RateLimitInfo(
                remaining_tokens=_int_header(response.headers, "x-ratelimit-remaining-tokens"),
                limit_tokens=_int_header(response.headers, "x-ratelimit-limit-tokens"),
                reset_seconds=parse_duration_seconds(response.headers.get("x-ratelimit-reset-tokens")),
            ),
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
        """Stream response tokens as they arrive in real-time."""
        # Transparently map sunsetted Gemini models to active generation
        if self.name == "gemini" and model in ("gemini-2.5-flash", "models/gemini-2.5-flash"):
            model = "gemini-3.6-flash"

        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "stream": True,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if self._supports_user_field and user:
            payload["user"] = user

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value()}"
        headers.update(self._extra_headers)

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
                        chunk = json.loads(data_str)
                        choices = chunk.get("choices") or []
                        if choices:
                            delta = choices[0].get("delta") or {}
                            content = delta.get("content")
                            if content:
                                yield content
                    except Exception:
                        continue
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("request timed out", provider=self.name, model=model) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(f"transport error: {exc}", provider=self.name, model=model) from exc

    def _error_for(self, response: httpx.Response, model: str) -> AIProviderError:
        detail = response.text[:300]
        try:
            body = response.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and error.get("message"):
                detail = str(error["message"])[:300]
            elif isinstance(body, list) and body and isinstance(body[0], dict):  # Gemini wraps errors in a list
                detail = str((body[0].get("error") or {}).get("message") or detail)[:300]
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
        if status >= 500:
            return ProviderUnavailableError(message, **common)
        return ProviderRequestError(message, **common)

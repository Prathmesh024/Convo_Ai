"""Provider-neutral data types (OpenAI chat format is the lingua franca)."""

from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict


class ChatMessage(TypedDict):
    """One message in OpenAI chat format — accepted by every provider adapter."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None
    name: NotRequired[str]
    tool_call_id: NotRequired[str]
    tool_calls: NotRequired[list[dict[str, Any]]]


class ToolDefinition(TypedDict):
    """Function tool in OpenAI format: {"type": "function", "function": {name, description, parameters}}."""

    type: Literal["function"]
    function: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # Raw JSON string as produced by the model; validate before use.


@dataclass(frozen=True, slots=True)
class LLMUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass(frozen=True, slots=True)
class RateLimitInfo:
    """Token quota reported by the provider (x-ratelimit-* headers), if any."""

    remaining_tokens: int | None = None
    limit_tokens: int | None = None
    reset_seconds: float | None = None

    @property
    def remaining_ratio(self) -> float | None:
        if self.remaining_tokens is None or not self.limit_tokens:
            return None
        return max(0.0, min(1.0, self.remaining_tokens / self.limit_tokens))


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str | None
    provider: str
    model: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: LLMUsage = field(default_factory=LLMUsage)
    rate_limit: RateLimitInfo = field(default_factory=RateLimitInfo)
    latency_ms: int = 0
    attempted_routes: list[str] = field(default_factory=list)  # e.g. ["groq:openai/gpt-oss-120b"]

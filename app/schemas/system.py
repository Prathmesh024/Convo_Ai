"""Super Admin system/ops schemas (AI provider status and smoke test)."""

from typing import Any

from pydantic import Field

from app.schemas.common import APIModel


class LLMRouteStatus(APIModel):
    position: int
    route: str
    circuit: str | None
    reopens_in_seconds: int | None = 0
    recent_failures: int | None = 0
    quota_remaining_ratio: float | None


class AIStatusResponse(APIModel):
    registered_providers: list[str]
    configured_chain: list[str]
    active_routes: list[LLMRouteStatus]


class LLMTestRequest(APIModel):
    prompt: str = Field(min_length=1, max_length=2000)
    system_prompt: str | None = Field(default=None, max_length=4000)
    route: str | None = Field(default=None, description='Force a route first, e.g. "gemini:gemini-3.6-flash".')
    max_tokens: int = Field(default=150, ge=1, le=1024)


class LLMTestResponse(APIModel):
    content: str | None
    provider: str
    model: str
    latency_ms: int
    attempted_routes: list[str]
    usage: dict[str, Any]

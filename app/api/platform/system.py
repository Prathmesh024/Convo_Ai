"""Super Admin ops endpoints: inspect and smoke-test the AI provider chain."""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.ai.errors import AllProvidersFailedError
from app.ai.llm_router import LLMRouter
from app.ai.registry import get_llm_router, registered_llm_providers
from app.ai.types import ChatMessage
from app.api.deps import require_super_admin
from app.config import settings
from app.core.exceptions import ServiceUnavailableError
from app.schemas.system import AIStatusResponse, LLMRouteStatus, LLMTestRequest, LLMTestResponse

router = APIRouter(prefix="/system", tags=["System (Super Admin)"], dependencies=[Depends(require_super_admin)])

Router = Annotated[LLMRouter, Depends(get_llm_router)]


@router.get("/ai", response_model=AIStatusResponse, summary="LLM chain, circuit breakers and quotas")
async def ai_status(llm: Router) -> AIStatusResponse:
    return AIStatusResponse(
        registered_providers=registered_llm_providers(),
        configured_chain=[f"{provider}:{model}" for provider, model in settings.llm_chain],
        active_routes=[LLMRouteStatus(**row) for row in await llm.status()],
    )


@router.post("/ai/test", response_model=LLMTestResponse, summary="Send a prompt through the LLM router")
async def ai_test(payload: LLMTestRequest, llm: Router) -> LLMTestResponse:
    messages: list[ChatMessage] = []
    if payload.system_prompt:
        messages.append({"role": "system", "content": payload.system_prompt})
    messages.append({"role": "user", "content": payload.prompt})
    try:
        response = await llm.chat(messages, max_tokens=payload.max_tokens, preferred=payload.route)
    except AllProvidersFailedError as exc:
        raise ServiceUnavailableError(
            "No LLM provider could serve the request", code="LLM_UNAVAILABLE", details={"failures": exc.failures}
        ) from exc
    return LLMTestResponse(
        content=response.content,
        provider=response.provider,
        model=response.model,
        latency_ms=response.latency_ms,
        attempted_routes=response.attempted_routes,
        usage={
            "prompt_tokens": response.usage.prompt_tokens,
            "completion_tokens": response.usage.completion_tokens,
            "total_tokens": response.usage.total_tokens,
        },
    )

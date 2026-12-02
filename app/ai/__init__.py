"""
Pluggable AI layer.

Application code depends ONLY on the contracts in :mod:`app.ai.interfaces`
and on :func:`app.ai.registry.get_llm_router` / ``get_embedding_provider``,
never on a vendor SDK. Swapping a model or provider is a configuration change
(``LLM_CHAIN`` in ``.env``); adding a brand-new vendor is one adapter class
plus one ``register_llm_provider(...)`` call. See ``app/ai/registry.py``.
"""

from app.ai.errors import (
    AIProviderError,
    AllProvidersFailedError,
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderUnavailableError,
)
from app.ai.interfaces import EmbeddingProvider, LLMProvider, SpeechToTextProvider, TextToSpeechProvider
from app.ai.llm_router import LLMRouter, ModelRoute
from app.ai.types import ChatMessage, LLMResponse, LLMUsage, RateLimitInfo, ToolCall, ToolDefinition

__all__ = [
    "AIProviderError",
    "AllProvidersFailedError",
    "ChatMessage",
    "EmbeddingProvider",
    "LLMProvider",
    "LLMResponse",
    "LLMRouter",
    "LLMUsage",
    "ModelRoute",
    "ProviderAuthError",
    "ProviderRateLimitError",
    "ProviderRequestError",
    "ProviderUnavailableError",
    "RateLimitInfo",
    "SpeechToTextProvider",
    "TextToSpeechProvider",
    "ToolCall",
    "ToolDefinition",
]

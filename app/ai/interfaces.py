"""
Contracts every AI provider implements. Code outside ``app.ai`` must depend on
these Protocols only, so implementations can be swapped freely.
"""

from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol, runtime_checkable

from app.ai.types import ChatMessage, LLMResponse, ToolDefinition


@runtime_checkable
class LLMProvider(Protocol):
    """A chat-completions backend (one vendor account, many models)."""

    name: str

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
    ) -> LLMResponse: ...

    async def stream_chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        user: str | None = None,
        timeout_seconds: float | None = None,
    ) -> AsyncIterator[str]: ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Text → fixed-size vectors. ``dimension`` MUST match ``vector(384)`` in the DB."""

    name: str
    dimension: int

    async def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


@runtime_checkable
class SpeechToTextProvider(Protocol):
    """Audio → text (contract for the voice pipeline: Groq Whisper, Deepgram)."""

    name: str

    async def transcribe(self, audio: bytes, *, sample_rate: int, language: str | None = None) -> str: ...


@runtime_checkable
class TextToSpeechProvider(Protocol):
    """Text → audio stream (contract for the voice pipeline: Orpheus, Cartesia, ElevenLabs)."""

    name: str

    def synthesize(self, text: str, *, voice_id: str, sample_rate: int) -> AsyncIterator[bytes]: ...

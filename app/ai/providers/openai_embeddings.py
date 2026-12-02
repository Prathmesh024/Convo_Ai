"""
OpenAI embeddings provider (``text-embedding-3-small``, 384 dimensions).

Uses OpenAI's native ``dimensions=384`` Matryoshka truncation parameter on the
``/v1/embeddings`` endpoint so vectors match ``knowledge_chunks.embedding vector(384)``
with zero database schema changes and automatic L2 normalisation.
"""

from collections.abc import Sequence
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


class OpenAIEmbeddings:
    """``EmbeddingProvider`` backed by OpenAI's (or any OpenAI-compatible) ``/v1/embeddings`` REST API."""

    def __init__(
        self,
        *,
        name: str = "openai",
        api_key: SecretStr | None,
        base_url: str = "https://api.openai.com/v1",
        model_name: str = "text-embedding-3-small",
        dimension: int = 384,
        batch_size: int = 128,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.name = name
        self.model_name = model_name
        self.dimension = dimension
        self._api_key = api_key
        self._url = f"{base_url.rstrip('/')}/embeddings"
        self._batch_size = max(1, batch_size)
        self._client = http_client
        self._timeout = timeout_seconds

    async def _embed_batch(self, client: httpx.AsyncClient, batch: list[str]) -> list[list[float]]:
        if self._api_key is None or not self._api_key.get_secret_value().strip():
            raise ProviderAuthError(
                "OPENAI_API_KEY is not configured for OpenAI embeddings",
                provider=self.name,
                model=self.model_name,
                status_code=401,
            )

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key.get_secret_value()}",
        }
        payload: dict[str, Any] = {
            "model": self.model_name,
            "input": batch,
            "dimensions": self.dimension,
            "encoding_format": "float",
        }

        try:
            response = await client.post(
                self._url,
                json=payload,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError(
                "OpenAI embeddings request timed out",
                provider=self.name,
                model=self.model_name,
            ) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailableError(
                f"OpenAI embeddings transport error: {exc}",
                provider=self.name,
                model=self.model_name,
            ) from exc

        if response.status_code >= 400:
            raise self._error_for(response)

        try:
            data = response.json()
            items = sorted(data["data"], key=lambda item: int(item["index"]))
            vectors = [[float(x) for x in item["embedding"]] for item in items]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderUnavailableError(
                "Malformed OpenAI embeddings response body",
                provider=self.name,
                model=self.model_name,
            ) from exc

        if vectors and len(vectors[0]) != self.dimension:
            raise AIProviderError(
                f"{self.model_name} returned {len(vectors[0])}-dim vectors, expected {self.dimension}",
                provider=self.name,
                model=self.model_name,
            )
        return vectors

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        cleaned = [t.replace("\n", " ").strip() or " " for t in texts]
        if not cleaned:
            return []

        results: list[list[float]] = []
        if self._client is not None:
            for start in range(0, len(cleaned), self._batch_size):
                batch = cleaned[start : start + self._batch_size]
                results.extend(await self._embed_batch(self._client, batch))
            return results

        async with httpx.AsyncClient(timeout=self._timeout) as temp_client:
            for start in range(0, len(cleaned), self._batch_size):
                batch = cleaned[start : start + self._batch_size]
                results.extend(await self._embed_batch(temp_client, batch))
        return results

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Alias for ``embed`` used by document ingestion services."""
        return await self.embed(texts)

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed([text])
        return vectors[0]

    def _error_for(self, response: httpx.Response) -> AIProviderError:
        detail = response.text[:300]
        try:
            body = response.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and error.get("message"):
                detail = str(error["message"])[:300]
        except ValueError:
            pass
        status = response.status_code
        message = f"HTTP {status}: {detail}"
        common = {"provider": self.name, "model": self.model_name, "status_code": status}
        if status == 429:
            return ProviderRateLimitError(message, **common)
        if status in (401, 403):
            return ProviderAuthError(message, **common)
        if status >= 500:
            return ProviderUnavailableError(message, **common)
        return ProviderRequestError(message, **common)

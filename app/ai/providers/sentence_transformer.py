"""
Local CPU embeddings with sentence-transformers (all-MiniLM-L6-v2, 384 dims).

* The model is loaded ONCE per process and reused (loading takes seconds;
  never instantiate it per query).
* Encoding is CPU-bound, so it runs in a worker thread.
* Vectors are L2-normalised, so cosine distance (``<=>``) ranks correctly.
* The heavy dependency (PyTorch) is only imported when first used; install it
  with ``pip install -r requirements-ai.txt``.
"""

import threading
from collections.abc import Sequence
from typing import Any

from starlette.concurrency import run_in_threadpool

from app.ai.errors import AIProviderError


class SentenceTransformerEmbeddings:
    """``EmbeddingProvider`` backed by a local sentence-transformers model."""

    name = "sentence-transformers"

    def __init__(self, *, model_name: str, dimension: int, device: str = "cpu", batch_size: int = 32) -> None:
        self.model_name = model_name
        self.dimension = dimension
        self._device = device
        self._batch_size = batch_size
        self._model: Any = None
        self._lock = threading.Lock()

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                try:
                    from sentence_transformers import SentenceTransformer
                except ImportError as exc:
                    raise AIProviderError(
                        "sentence-transformers is not installed. Run: pip install -r requirements-ai.txt",
                        provider=self.name,
                        model=self.model_name,
                    ) from exc
                model = SentenceTransformer(self.model_name, device=self._device)
                actual = model.get_sentence_embedding_dimension()
                if actual != self.dimension:
                    raise AIProviderError(
                        f"{self.model_name} produces {actual}-dim vectors but the database expects {self.dimension}",
                        provider=self.name,
                        model=self.model_name,
                    )
                self._model = model
        return self._model

    def _encode(self, texts: list[str]) -> list[list[float]]:
        model = self._load()
        vectors = model.encode(
            texts,
            batch_size=self._batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return vectors.astype(float).tolist()

    async def warmup(self) -> None:
        """Load the model ahead of the first request (call at worker start-up)."""
        await run_in_threadpool(self._load)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        batch = [text for text in texts]
        if not batch:
            return []
        return await run_in_threadpool(self._encode, batch)

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Alias for ``embed`` used by document ingestion services."""
        return await self.embed(texts)

    async def embed_query(self, text: str) -> list[float]:
        return (await self.embed([text]))[0]

"""
Custom column types.

``EmbeddingVector`` — pgvector column that works WITH the asyncpg binary codec.

Section 11 / Rule 6 registers pgvector's binary codec on every asyncpg
connection. pgvector's stock SQLAlchemy ``Vector`` type, however, converts
values to the *text* form ``'[0.1, 0.2]'`` before binding, which that binary
codec then rejects. This subclass binds a ``pgvector.Vector`` object instead
(encoded by the codec), validates the dimension up front, and always returns
``list[float]`` from queries.

The same rule applies to raw SQL: with ``CAST(:vec AS vector)`` (Rule 2) pass
the embedding as a list, never as ``str(embedding)``.
"""

from typing import Any

import numpy as np
from pgvector.sqlalchemy import Vector
try:
    from pgvector import Vector as PgVectorValue
except ImportError:
    from pgvector.utils import Vector as PgVectorValue


class EmbeddingVector(Vector):
    cache_ok = True

    def bind_processor(self, dialect: Any) -> Any:
        dim = self.dim

        def process(value: Any) -> PgVectorValue | None:
            if value is None:
                return None
            vector = value if isinstance(value, PgVectorValue) else PgVectorValue(value)
            if dim is not None and vector.dimensions() != dim:
                raise ValueError(f"expected {dim} dimensions, got {vector.dimensions()}")
            return vector

        return process

    def result_processor(self, dialect: Any, coltype: Any) -> Any:
        def process(value: Any) -> list[float] | None:
            if value is None:
                return None
            if isinstance(value, np.ndarray):
                return value.astype(float).tolist()
            if isinstance(value, PgVectorValue):
                return value.to_list()
            if isinstance(value, str):  # codec not registered (e.g. during migrations)
                return [float(part) for part in value.strip("[]").split(",") if part]
            return [float(part) for part in value]

        return process

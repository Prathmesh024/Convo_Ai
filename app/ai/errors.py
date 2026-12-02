"""
Provider error taxonomy. Adapters translate vendor failures into these so the
router can decide, uniformly, whether to retry, fall back, or trip a breaker.

=========================  =========  ============  =============
Error                      Retry?     Fall back?    Trips breaker
=========================  =========  ============  =============
ProviderRateLimitError     yes        yes           yes
ProviderUnavailableError   yes        yes           yes
ProviderAuthError          no         yes           yes
ProviderRequestError       no         yes           no
=========================  =========  ============  =============
"""


class AIProviderError(Exception):
    """Base class for all AI provider failures."""

    retryable: bool = False
    trips_breaker: bool = True

    def __init__(self, message: str, *, provider: str = "", model: str = "", status_code: int | None = None) -> None:
        super().__init__(message)
        self.provider = provider
        self.model = model
        self.status_code = status_code


class ProviderRateLimitError(AIProviderError):
    """HTTP 429 / quota exhausted."""

    retryable = True

    def __init__(self, message: str, *, retry_after_seconds: float | None = None, **kwargs: object) -> None:
        super().__init__(message, **kwargs)  # type: ignore[arg-type]
        self.retry_after_seconds = retry_after_seconds


class ProviderUnavailableError(AIProviderError):
    """5xx, timeouts, connection errors."""

    retryable = True


class ProviderAuthError(AIProviderError):
    """401/403 — bad or missing credentials. Misconfiguration: never retried."""


class ProviderRequestError(AIProviderError):
    """400/404/422 — this provider rejected the request (unknown model, bad tool schema)."""

    trips_breaker = False


class AllProvidersFailedError(AIProviderError):
    """Every route in the chain failed; ``failures`` lists "route: reason"."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__(
            "All LLM providers failed: " + "; ".join(failures) if failures else "No LLM providers configured"
        )
        self.failures = failures

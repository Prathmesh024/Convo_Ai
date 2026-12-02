"""
Pluggable Real-Time Communication (WebRTC / In-App Voice) Provider registry.

Supports swapping in any WebRTC operator (e.g. LiveKit, Agora, Daily.co, Twilio Voice WebRTC)
with zero changes to API routes or business logic.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable
from app.config import settings
from app.core.exceptions import AppError


@runtime_checkable
class RTCProviderAdapter(Protocol):
    """Contract that every in-app WebRTC voice provider must implement."""

    name: str

    def is_configured(self) -> bool:
        """Return True if credentials/API keys for this provider are present."""
        ...

    async def generate_token(
        self,
        *,
        user_id: str,
        room_id: str,
        effective_time_sec: int = 3600,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Generate auth token / session config for client WebRTC connection.

        Returns a dictionary containing at minimum:
          - "token": str
          - optional "server_url": str
          - optional "app_id": str | int
          - optional "extra": dict
        """
        ...


class NoOpRTCProvider:
    """Default fallback when no WebRTC operator is configured."""

    name = "none"

    def is_configured(self) -> bool:
        return False

    async def generate_token(self, **kwargs: Any) -> dict[str, Any]:
        raise AppError(
            "No WebRTC voice operator is currently configured on this server.",
            status_code=501,
            code="RTC_PROVIDER_NOT_CONFIGURED",
        )


_rtc_providers: dict[str, RTCProviderAdapter] = {
    "none": NoOpRTCProvider(),
}


def register_rtc_provider(name: str, adapter: RTCProviderAdapter) -> None:
    """Register a new WebRTC provider adapter under ``name``."""
    _rtc_providers[name.lower().strip()] = adapter


def registered_rtc_providers() -> list[str]:
    """Return all registered WebRTC provider names."""
    return sorted(_rtc_providers)


def get_rtc_provider(provider_name: str | None = None) -> RTCProviderAdapter:
    """Resolve an RTC provider adapter (defaults to settings.DEFAULT_RTC_PROVIDER)."""
    name = (provider_name or settings.DEFAULT_RTC_PROVIDER or "none").lower().strip()
    adapter = _rtc_providers.get(name)
    if adapter is None:
        raise AppError(
            f"Unsupported RTC operator {name!r}. Registered operators: {', '.join(registered_rtc_providers())}",
            status_code=400,
            code="UNSUPPORTED_RTC_PROVIDER",
        )
    return adapter
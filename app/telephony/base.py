"""
Pluggable Telephony Provider contract & registry.

Switching telephony providers or adding a new gateway (e.g. Ozonetel, Knowlarity,
Telnyx, Vobiz) requires ZERO changes to campaign tasks or call services:
  * Set ``DEFAULT_TELEPHONY_PROVIDER=exotel|twilio|plivo`` in ``.env``, OR
  * Implement :class:`TelephonyProviderAdapter` and call
    :func:`register_telephony_provider`.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import AppError
from app.models.enums import TelephonyProviderName


@runtime_checkable
class TelephonyProviderAdapter(Protocol):
    """Contract every telephony provider adapter implements."""

    name: str

    def is_configured(self) -> bool:
        """Return True if required API credentials for this provider are present in settings."""
        ...

    async def dial_outbound(
        self,
        *,
        call_id: str,
        to_number: str,
        from_number: str,
        record: bool = True,
        contact_id: str | None = None,
        db: AsyncSession | None = None,
        redis: Redis | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> str:
        """Initiate an outbound call and return the provider's CallSid / RequestUUID."""
        ...

    async def hangup(
        self,
        *,
        call_id: str,
        call_sid: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> bool:
        """Terminate an active call."""
        ...


from collections.abc import Callable

_telephony_providers: dict[str, TelephonyProviderAdapter] = {}


def register_telephony_provider(
    name: str,
    adapter_or_factory: TelephonyProviderAdapter | Callable[[], TelephonyProviderAdapter],
) -> None:
    """Register a telephony provider adapter (instance or zero-arg factory) under ``name``."""
    adapter = adapter_or_factory() if callable(adapter_or_factory) else adapter_or_factory
    _telephony_providers[name.lower().strip()] = adapter


def registered_telephony_providers() -> list[str]:
    """Return sorted list of registered telephony provider names."""
    return sorted(_telephony_providers)


def get_telephony_provider(
    provider: TelephonyProviderName | str | None = None,
) -> TelephonyProviderAdapter:
    """Resolve a registered telephony provider adapter (defaults to ``settings.DEFAULT_TELEPHONY_PROVIDER``)."""
    if provider is None:
        key = settings.DEFAULT_TELEPHONY_PROVIDER.lower().strip()
    elif isinstance(provider, TelephonyProviderName):
        key = provider.value.lower().strip()
    else:
        key = str(provider).lower().strip()

    adapter = _telephony_providers.get(key)
    if adapter is None:
        raise AppError(
            f"Unsupported telephony provider {key!r}. Registered providers: {', '.join(registered_telephony_providers())}",
            status_code=400,
            code="UNSUPPORTED_TELEPHONY_PROVIDER",
        )
    return adapter


async def hangup_call(
    call_id: str,
    provider: TelephonyProviderName | str | None = None,
    *,
    call_sid: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Terminate an active call via the specified or default telephony provider."""
    try:
        adapter = get_telephony_provider(provider)
        return await adapter.hangup(
            call_id=call_id,
            call_sid=call_sid,
            http_client=http_client,
        )
    except Exception:
        return False

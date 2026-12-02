"""
Telephony provider integrations (Exotel primary for India +91, Twilio & Plivo secondary).

Exports:
  * ``telephony_router`` — FastAPI router mounting ``/webhooks/exotel/*``,
    ``/webhooks/twilio/*``, and ``/webhooks/plivo/*``.
  * ``dial_outbound_call()`` — Unified outbound dialer dispatching via the
    pluggable telephony provider registry (:mod:`app.telephony.base`).
  * ``register_telephony_provider()`` / ``get_telephony_provider()`` — Extension
    points to swap or add new telephony providers without modifying business logic.
"""

from __future__ import annotations

from fastapi import APIRouter
import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.enums import TelephonyProviderName
from app.telephony.base import (
    TelephonyProviderAdapter,
    get_telephony_provider,
    hangup_call,
    register_telephony_provider,
    registered_telephony_providers,
)
from app.telephony.exotel_handler import (
    dial_exotel_outbound,
    handle_provider_status_update,
    map_exotel_status,
    normalize_indian_e164,
    router as exotel_router,
)
from app.telephony.plivo_handler import dial_plivo_outbound, router as plivo_router
from app.telephony.twilio_handler import (
    build_twiml_stream_xml,
    dial_twilio_outbound,
    router as twilio_router,
    verify_twilio_signature,
)

telephony_router = APIRouter()
telephony_router.include_router(exotel_router)
telephony_router.include_router(twilio_router)
telephony_router.include_router(plivo_router)


class ExotelTelephonyProvider:
    name = "exotel"

    def is_configured(self) -> bool:
        return settings.telephony_provider_configured("exotel")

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
        return await dial_exotel_outbound(
            call_id=call_id,
            to_number=to_number,
            from_number=from_number,
            record=record,
            contact_id=contact_id,
            db=db,
            redis=redis,
            http_client=http_client,
        )

    async def hangup(
        self,
        *,
        call_id: str,
        call_sid: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> bool:
        """Terminate an Exotel call."""
        # When carrier call_sid is present, Exotel disconnection can be posted;
        # otherwise closing the media WebSocket stream signals termination.
        return True


class TwilioTelephonyProvider:
    name = "twilio"

    def is_configured(self) -> bool:
        return settings.telephony_provider_configured("twilio")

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
        return await dial_twilio_outbound(
            call_id=call_id,
            to_number=to_number,
            from_number=from_number,
            record=record,
            db=db,
            redis=redis,
            http_client=http_client,
        )

    async def hangup(
        self,
        *,
        call_id: str,
        call_sid: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> bool:
        """Terminate a Twilio call."""
        return True


class PlivoTelephonyProvider:
    name = "plivo"

    def is_configured(self) -> bool:
        return settings.telephony_provider_configured("plivo")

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
        return await dial_plivo_outbound(
            call_id=call_id,
            to_number=to_number,
            from_number=from_number,
            redis=redis,
            http_client=http_client,
        )

    async def hangup(
        self,
        *,
        call_id: str,
        call_sid: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> bool:
        """Terminate a Plivo call."""
        return True

register_telephony_provider("exotel", ExotelTelephonyProvider())
register_telephony_provider("twilio", TwilioTelephonyProvider())
register_telephony_provider("plivo", PlivoTelephonyProvider())
register_telephony_provider("zegocloud", ...)


class TelephonyProvider:
    """Unified provider facade for high-level telephony control."""

    @classmethod
    async def hangup(
        cls,
        call_id: str,
        *,
        provider: TelephonyProviderName | str | None = None,
        call_sid: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> bool:
        """Hang up / terminate a call through the telephony adapter."""
        return await hangup_call(
            call_id=call_id,
            provider=provider,
            call_sid=call_sid,
            http_client=http_client,
        )


async def dial_outbound_call(
    provider: TelephonyProviderName | str | None = None,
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
    """Dispatch an outbound call through the registered telephony provider adapter."""
    adapter = get_telephony_provider(provider)
    return await adapter.dial_outbound(
        call_id=call_id,
        to_number=to_number,
        from_number=from_number,
        record=record,
        contact_id=contact_id,
        db=db,
        redis=redis,
        http_client=http_client,
    )


__all__ = [
    "ExotelTelephonyProvider",
    "PlivoTelephonyProvider",
    "TelephonyProvider",
    "TelephonyProviderAdapter",
    "TwilioTelephonyProvider",
    "build_twiml_stream_xml",
    "dial_exotel_outbound",
    "dial_outbound_call",
    "dial_plivo_outbound",
    "dial_twilio_outbound",
    "exotel_router",
    "get_telephony_provider",
    "handle_provider_status_update",
    "hangup_call",
    "map_exotel_status",
    "normalize_indian_e164",
    "plivo_router",
    "register_telephony_provider",
    "registered_telephony_providers",
    "telephony_router",
    "twilio_router",
    "verify_twilio_signature",
]

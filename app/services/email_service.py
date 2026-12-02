"""
Transactional email via ZeptoMail (Zoho).

* ``POST {ZEPTOMAIL_API_BASE_URL}/email`` with inline HTML, or
  ``/email/template`` with ``template_key`` + ``merge_info`` when
  ``ZEPTOMAIL_OTP_TEMPLATE_KEY`` is set.
* Auth header: ``Authorization: Zoho-enczapikey <send mail token>``.
* Retries 429/5xx/network errors with backoff; 4xx are configuration errors
  and are raised immediately with ZeptoMail's error code.
* ``EMAIL_BACKEND=console`` logs messages instead (local development only;
  rejected in production by config validation).
"""

import asyncio
import html
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.config import Settings, settings

logger = logging.getLogger(__name__)


class EmailDeliveryError(Exception):
    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class EmailMessage:
    to_email: str
    subject: str
    html_body: str
    text_body: str
    to_name: str | None = None
    template_key: str | None = None
    merge_info: dict[str, Any] = field(default_factory=dict)
    client_reference: str | None = None


class EmailSender(Protocol):
    async def send(self, message: EmailMessage) -> str | None:
        """Send and return the provider request ID (if any)."""
        ...


class ConsoleEmailSender:
    """Development sender: writes the email (including any OTP) to the log."""

    async def send(self, message: EmailMessage) -> str | None:
        logger.warning(
            "[EMAIL_BACKEND=console] To: %s | Subject: %s\n%s",
            message.to_email,
            message.subject,
            message.text_body,
        )
        return None


class ZeptoMailSender:
    def __init__(self, cfg: Settings, client: httpx.AsyncClient) -> None:
        if cfg.ZEPTOMAIL_SEND_MAIL_TOKEN is None or cfg.ZEPTOMAIL_FROM_EMAIL is None:
            raise RuntimeError("ZeptoMail requires ZEPTOMAIL_SEND_MAIL_TOKEN and ZEPTOMAIL_FROM_EMAIL")
        self._cfg = cfg
        self._client = client
        self._token = cfg.ZEPTOMAIL_SEND_MAIL_TOKEN
        self._from = {"address": str(cfg.ZEPTOMAIL_FROM_EMAIL), "name": cfg.ZEPTOMAIL_FROM_NAME}

    def _payload(self, message: EmailMessage) -> tuple[str, dict[str, Any]]:
        recipient: dict[str, Any] = {"email_address": {"address": message.to_email}}
        if message.to_name:
            recipient["email_address"]["name"] = message.to_name
        payload: dict[str, Any] = {"from": self._from, "to": [recipient]}
        if self._cfg.ZEPTOMAIL_BOUNCE_ADDRESS:
            payload["bounce_address"] = str(self._cfg.ZEPTOMAIL_BOUNCE_ADDRESS)
        if message.client_reference:
            payload["client_reference"] = message.client_reference
        base = self._cfg.ZEPTOMAIL_API_BASE_URL
        if message.template_key:
            payload["template_key"] = message.template_key
            payload["merge_info"] = message.merge_info
            return f"{base}/email/template", payload
        payload.update(
            {
                "subject": message.subject,
                "htmlbody": message.html_body,
                "textbody": message.text_body,
                "track_clicks": False,
                "track_opens": False,
            }
        )
        return f"{base}/email", payload

    async def send(self, message: EmailMessage) -> str | None:
        url, payload = self._payload(message)
        raw_token = self._token.get_secret_value().strip()
        auth_header = raw_token if raw_token.startswith("Zoho-enczapikey ") else f"Zoho-enczapikey {raw_token}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": auth_header,
        }
        max_retries = self._cfg.ZEPTOMAIL_MAX_RETRIES
        for attempt in range(max_retries + 1):
            try:
                response = await self._client.post(url, json=payload, headers=headers)
            except httpx.TransportError as exc:
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * 2**attempt)
                    continue
                raise EmailDeliveryError(f"ZeptoMail unreachable: {exc}") from exc

            if response.status_code in (200, 201, 202):
                request_id = (response.json() or {}).get("request_id")
                logger.info("Email sent via ZeptoMail", extra={"zeptomail_request_id": request_id})
                return request_id
            if (response.status_code == 429 or response.status_code >= 500) and attempt < max_retries:
                await asyncio.sleep(0.5 * 2**attempt)
                continue
            code, detail = self._error_detail(response)
            raise EmailDeliveryError(
                f"ZeptoMail rejected the email (HTTP {response.status_code} {code}): {detail}",
                code=code,
                status_code=response.status_code,
            )
        raise EmailDeliveryError("ZeptoMail delivery failed after retries")

    @staticmethod
    def _error_detail(response: httpx.Response) -> tuple[str | None, str]:
        try:
            error = (response.json() or {}).get("error") or {}
            details = error.get("details") or []
            detail_text = "; ".join(str(item.get("message", "")) for item in details if isinstance(item, dict))
            return error.get("code"), detail_text or str(error.get("message") or response.text[:200])
        except ValueError:
            return None, response.text[:200]


def render_otp_email(*, code: str, ttl_minutes: int, purpose_label: str, recipient_name: str | None) -> EmailMessage:
    """Build the OTP email. Kept separate so the template can be changed without touching delivery."""
    app_name = html.escape(settings.APP_NAME)
    plain_greeting = f"Hi {recipient_name}," if recipient_name else "Hi,"
    greeting = html.escape(plain_greeting)
    subject = f"{code} is your {settings.APP_NAME} {purpose_label} code"
    text_body = (
        f"{plain_greeting}\n\n"
        f"Your {settings.APP_NAME} {purpose_label} code is: {code}\n"
        f"It expires in {ttl_minutes} minutes. Never share this code with anyone.\n\n"
        f"If you didn't request it, you can ignore this email."
    )
    html_body = f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#0F1116;font-family:Arial,Helvetica,sans-serif;">
  <table role="presentation" width="100%" style="max-width:480px;margin:0 auto;background:#171A21;border:1px solid #2A2F3B;border-radius:12px;">
    <tr><td style="padding:32px;color:#E8EAF0;">
      <div style="font-size:20px;font-weight:bold;color:#4FD8C0;margin-bottom:24px;">{app_name}</div>
      <p style="margin:0 0 16px;font-size:15px;">{greeting}</p>
      <p style="margin:0 0 16px;font-size:15px;">Your {html.escape(purpose_label)} code is:</p>
      <div style="font-size:34px;letter-spacing:8px;font-weight:bold;color:#E8EAF0;background:#1E2130;border-radius:8px;padding:16px;text-align:center;">{code}</div>
      <p style="margin:16px 0 0;font-size:13px;color:#9095A5;">It expires in {ttl_minutes} minutes. Never share this code with anyone.
      If you didn't request it, you can safely ignore this email.</p>
    </td></tr>
  </table>
</body></html>"""
    return EmailMessage(
        to_email="",
        to_name=recipient_name,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )


class EmailService:
    """Process-wide email facade; started/stopped by the FastAPI lifespan."""

    def __init__(self, cfg: Settings | None = None) -> None:
        self._cfg = cfg
        self._client: httpx.AsyncClient | None = None
        self._sender: EmailSender | None = None

    @property
    def cfg(self) -> Settings:
        if self._cfg is not None:
            return self._cfg
        from app.config import get_settings
        return get_settings()

    async def startup(self) -> None:
        if self._sender is not None:
            return
        current_cfg = self.cfg
        if current_cfg.EMAIL_BACKEND == "zeptomail":
            self._client = httpx.AsyncClient(timeout=current_cfg.ZEPTOMAIL_TIMEOUT_SECONDS)
            self._sender = ZeptoMailSender(current_cfg, self._client)
        else:
            self._sender = ConsoleEmailSender()
        logger.info("Email backend: %s", current_cfg.EMAIL_BACKEND)

    async def shutdown(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        self._client = None
        self._sender = None

    async def send(self, message: EmailMessage) -> str | None:
        if self._sender is None:
            await self.startup()
        assert self._sender is not None
        return await self._sender.send(message)

    async def send_otp(
        self, *, to_email: str, code: str, purpose_label: str, recipient_name: str | None = None
    ) -> str | None:
        current_cfg = self.cfg
        ttl_minutes = max(1, current_cfg.OTP_TTL_SECONDS // 60)
        rendered = render_otp_email(
            code=code, ttl_minutes=ttl_minutes, purpose_label=purpose_label, recipient_name=recipient_name
        )
        message = EmailMessage(
            to_email=to_email,
            to_name=recipient_name,
            subject=rendered.subject,
            html_body=rendered.html_body,
            text_body=rendered.text_body,
            template_key=current_cfg.ZEPTOMAIL_OTP_TEMPLATE_KEY,
            merge_info={
                "otp": code,
                "expiry_minutes": ttl_minutes,
                "purpose": purpose_label,
                "name": recipient_name or "",
                "app_name": current_cfg.APP_NAME,
            },
        )
        return await self.send(message)


email_service = EmailService()

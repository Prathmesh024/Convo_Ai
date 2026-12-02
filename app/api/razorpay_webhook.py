"""
Razorpay payment webhook handler (/webhooks/razorpay).

What this file does / Why it lives here:
Receives, verifies, and dispatches external payment lifecycle webhooks from Razorpay.
Verifies HMAC-SHA256 signatures on raw request bytes before parsing, routes minute pack
purchases to credit_paid_transaction, logs failures, and safely ignores non-minute-pack events.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select

from app.api.deps import DbSession, RedisClient
from app.core.exceptions import AppError
from app.models.enums import MinutePackTransactionStatus
from app.models.minute_pack_transaction import MinutePackTransaction
from app.services.billing_service import credit_paid_transaction, verify_webhook_signature

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Payment Webhooks"])


@router.post(
    "/webhooks/razorpay",
    status_code=status.HTTP_200_OK,
    summary="Razorpay Payment Webhook Callback",
)
@router.post(
    "/api/v1/billing/webhooks/razorpay",
    status_code=status.HTTP_200_OK,
    summary="Razorpay Payment Webhook Callback (v1 alias)",
)
async def razorpay_webhook(
    request: Request,
    db: DbSession,
    redis: RedisClient,
) -> dict[str, Any]:
    """
    Handle inbound Razorpay webhook events:
    1. Validates X-Razorpay-Signature HMAC-SHA256 signature on the RAW body BEFORE parsing.
    2. Event 'order.paid':
       - Discriminates by notes purpose == 'minute_pack'.
       - Selects transaction FOR UPDATE by provider_order_id.
       - Idempotency guard: If already PAID, returns 200 immediately.
       - Validates amount_paise and currency match DB record. If mismatch, logs failure and returns 200 without credit.
       - Executes atomic fulfillment via credit_paid_transaction().
    3. Event 'payment.failed':
       - Updates transaction to FAILED with error_description; never creates grants.
    4. Unrecognized orders or other purposes: Safely ignored with 200 OK.
    """
    # 1. Verify signature on RAW request body BEFORE parsing JSON
    raw_body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature")

    if not verify_webhook_signature(raw_body, signature):
        logger.warning("Rejected Razorpay webhook: invalid signature or missing secret")
        raise AppError("Invalid webhook signature", code="INVALID_SIGNATURE", status_code=400)

    # 2. Parse payload
    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        logger.warning("Malformed JSON in Razorpay webhook: %s", exc)
        raise AppError("Malformed JSON payload", code="INVALID_PAYLOAD", status_code=400)

    event = data.get("event")
    payload = data.get("payload", {})

    # We handle 'order.paid' as the official order completion event from Razorpay.
    # When an order is paid, Razorpay sends order.paid containing both order and payment entities.
    if event == "order.paid":
        order_entity = payload.get("order", {}).get("entity", {})
        payment_entity = payload.get("payment", {}).get("entity", {})

        order_id = order_entity.get("id") or payment_entity.get("order_id")
        payment_id = payment_entity.get("id")
        amount = order_entity.get("amount") if "amount" in order_entity else payment_entity.get("amount")
        currency = order_entity.get("currency") or payment_entity.get("currency")
        notes = order_entity.get("notes") or payment_entity.get("notes") or {}

        # Route by order notes purpose == 'minute_pack'
        purpose = notes.get("purpose")
        if purpose != "minute_pack":
            logger.info("Ignoring Razorpay webhook for non-minute-pack purpose: %s", purpose)
            return {"status": "ignored", "reason": "not_minute_pack"}

        if not order_id:
            logger.warning("order.paid webhook payload missing order_id")
            return {"status": "ignored", "reason": "missing_order_id"}

        # Select transaction FOR UPDATE in one database transaction
        stmt = (
            select(MinutePackTransaction)
            .where(MinutePackTransaction.provider_order_id == order_id)
            .with_for_update()
        )
        tx = (await db.execute(stmt)).scalar_one_or_none()

        if tx is None:
            logger.warning("order.paid webhook for unknown order_id: %s", order_id)
            return {"status": "ignored", "reason": "unknown_order_id"}

        # Idempotency: if already paid, return 200 immediately and do nothing
        if tx.status == MinutePackTransactionStatus.PAID:
            logger.info("MinutePackTransaction %s is already PAID; returning 200 idempotent", tx.id)
            return {"status": "ok", "message": "already_paid"}

        # Verify payload amount and currency match DB record
        if amount is not None and (int(amount) != tx.amount_paise or currency != tx.currency):
            logger.error(
                "Amount mismatch on order %s: webhook (%s %s) != tx (%s %s). Rejecting credit.",
                order_id,
                amount,
                currency,
                tx.amount_paise,
                tx.currency,
            )
            tx.failure_reason = f"Amount mismatch: webhook {amount} {currency} != expected {tx.amount_paise} {tx.currency}"
            await db.commit()
            return {"status": "rejected", "reason": "amount_mismatch"}

        # Execute credit logic
        await credit_paid_transaction(
            db=db,
            transaction=tx,
            payment_id=payment_id,
            raw_payload=data,
            redis=redis,
        )
        return {"status": "credited", "transaction_id": tx.id}

    elif event == "payment.failed":
        payment_entity = payload.get("payment", {}).get("entity", {})
        order_id = payment_entity.get("order_id")
        error_desc = payment_entity.get("error_description") or "Payment failed on Razorpay gateway"

        if order_id:
            stmt = (
                select(MinutePackTransaction)
                .where(MinutePackTransaction.provider_order_id == order_id)
                .with_for_update()
            )
            tx = (await db.execute(stmt)).scalar_one_or_none()
            if tx and tx.status != MinutePackTransactionStatus.PAID:
                tx.status = MinutePackTransactionStatus.FAILED
                tx.failure_reason = error_desc
                tx.raw_webhook_payload = data
                await db.commit()
                logger.info("Marked transaction %s as FAILED from payment.failed webhook", tx.id)

        return {"status": "failed_recorded"}

    # Unhandled event types safely ignored
    return {"status": "ignored", "event": event}

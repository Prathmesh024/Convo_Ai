"""Pydantic schemas for Plans, Subscriptions, Features, and Usage."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from app.models.enums import BillingCycle, PaymentGateway, SubscriptionStatus
from app.schemas.common import APIModel


class PlanResponse(APIModel):
    id: str
    name: str
    price_monthly: Decimal
    price_yearly: Decimal
    max_agents: int
    max_calls_per_month: int
    max_minutes_per_month: int
    max_contacts: int
    max_concurrent_calls: int
    max_call_duration_sec: int = 360
    features: dict[str, Any]
    is_active: bool


class SubscriptionFeatureResponse(APIModel):
    feature_key: str
    feature_name: str
    is_enabled: bool
    limit_value: int | None
    used_value: int


class SubscriptionResponse(APIModel):
    id: str
    organization_id: str
    plan_id: str
    plan_name: str
    status: SubscriptionStatus
    billing_cycle: BillingCycle
    current_period_start: datetime
    current_period_end: datetime
    payment_gateway: PaymentGateway | None = None
    features: list[SubscriptionFeatureResponse] = []


class UsageRecordResponse(APIModel):
    period_month: str
    total_calls: int
    total_minutes: float
    groq_llm_tokens: int
    groq_stt_seconds: float
    groq_tts_chars: int
    groq_cost_usd: Decimal


class UpgradeOrderRequest(APIModel):
    plan_id: str
    billing_cycle: BillingCycle = BillingCycle.MONTHLY


class UpgradeVerifyRequest(APIModel):
    plan_id: str
    billing_cycle: BillingCycle = BillingCycle.MONTHLY
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class UpgradeRequest(APIModel):
    plan_id: str
    billing_cycle: BillingCycle = BillingCycle.MONTHLY
    razorpay_order_id: str | None = None
    razorpay_payment_id: str | None = None
    razorpay_signature: str | None = None


class UpgradeOrderResponse(APIModel):
    order_id: str
    amount: int
    currency: str = "INR"
    key_id: str
    plan_id: str
    plan_name: str
    billing_cycle: BillingCycle


class BillingUsageResponse(APIModel):
    plan_minutes_total: float
    plan_minutes_used: float
    addon_minutes_remaining: float
    total_remaining: float
    percent_used: float
    next_addon_expiry: datetime | None
    cycle_start: datetime
    cycle_end: datetime | None
    active_calls_reserved_seconds: int



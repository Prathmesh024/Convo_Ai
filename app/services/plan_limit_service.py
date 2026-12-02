"""
Plan limit enforcement service.

Validates per-org resource limits defined in the ``plans`` table before
any create/start operation.  Every limit of ``-1`` means "unlimited".

Full trial + subscription flow (as per dev guide & manager's requirements):
  1.  New user signs up → TRIAL subscription created (14-day period, Starter plan limits).
  2.  During trial:
        • Resource limits (max_agents, max_contacts, etc.) are ENFORCED.
        • When a limit is hit → 402 with upgrade message.
  3.  Trial expires (current_period_end < now) → all write operations BLOCKED (403).
  4.  User upgrades → status = ACTIVE, full plan limits apply.
  5.  Payment fails → PAST_DUE → warning header added, writes still allowed (grace period).
  6.  Subscription CANCELLED → all writes BLOCKED (403).
  7.  Org SUSPENDED (by admin) → blocked at auth layer (deps.py), never reaches here.

Checks implemented:
  • check_subscription_status()  — blocks CANCELLED & expired TRIAL; warns PAST_DUE
  • check_feature()              — blocks disabled subscription_features (e.g. api_access=false)
  • check_agents()               — enforces plans.max_agents
  • check_contacts()             — enforces plans.max_contacts
  • check_monthly_calls()        — enforces plans.max_calls_per_month
  • check_concurrent_calls()     — Redis atomic counter per Section 6 of dev guide
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.exceptions import PermissionDeniedError, AppError

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

_UNLIMITED = -1


class TrialExpiredError(PermissionDeniedError):
    """Raised when the org's free trial period has ended."""

    def __init__(self) -> None:
        super().__init__(
            "Your free trial has expired. Please upgrade to a paid plan to continue using Vocai.",
            code="TRIAL_EXPIRED",
        )


class FeatureNotEnabledError(PermissionDeniedError):
    """Raised when the org's plan does not include a required feature."""

    def __init__(self, feature_name: str) -> None:
        super().__init__(
            f"'{feature_name}' is not available on your current plan. Please upgrade to access this feature.",
            code="FEATURE_NOT_ENABLED",
        )


class PlanLimitError(AppError):
    """Raised when an org exceeds a plan limit.  HTTP 402 Payment Required."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=402, code="PLAN_LIMIT_EXCEEDED")


class SubscriptionRequiredError(PermissionDeniedError):
    """Raised when org subscription is CANCELLED and write is attempted."""

    def __init__(self, message: str = "Your subscription has been cancelled. Please renew to continue.") -> None:
        super().__init__(message, code="SUBSCRIPTION_CANCELLED")


async def _load_subscription_with_plan(org_id: str, db: AsyncSession):
    """Load the org's subscription + plan in one joined query.

    Returns the ``Subscription`` ORM object (with ``.plan`` eager-loaded),
    or ``None`` if not found (graceful dev fallback — never happens in prod).
    """
    from app.models.subscription import Subscription

    result = await db.execute(
        select(Subscription)
        .options(joinedload(Subscription.plan))
        .where(Subscription.organization_id == org_id)
    )
    return result.scalar_one_or_none()


class PlanLimitService:
    """Checks plan limits, trial status, and feature entitlements before mutating resources."""

    def __init__(self, db: AsyncSession, redis: Redis) -> None:
        self._db = db
        self._redis = redis

    # ── Subscription + Trial guard ─────────────────────────────────────────

    async def check_subscription_status(self, org_id: str) -> str | None:
        """
        Full subscription status check for every write operation:

        - CANCELLED                → raises SubscriptionRequiredError (403)
        - TRIAL + period expired   → raises TrialExpiredError (403)
        - PAST_DUE                 → returns warning string (caller adds as response header)
        - TRIAL (still active)     → returns None (allowed, limits still enforced below)
        - ACTIVE                   → returns None (fully allowed)
        """
        from app.models.enums import SubscriptionStatus
        from app.core.time import utcnow

        subscription = await _load_subscription_with_plan(org_id, self._db)
        if subscription is None:
            logger.warning("org %s has no subscription row — skipping status check", org_id)
            return None

        # CANCELLED: fully blocked
        if subscription.status == SubscriptionStatus.CANCELLED:
            raise SubscriptionRequiredError()

        # TRIAL: check if the trial period has expired
        if subscription.status == SubscriptionStatus.TRIAL:
            if utcnow() > subscription.current_period_end:
                raise TrialExpiredError()
            # Still inside trial window — allowed but limits still enforced
            return None

        # PAST_DUE: allow writes but warn the user
        if subscription.status == SubscriptionStatus.PAST_DUE:
            return (
                "Your subscription payment is past due. "
                "Please update your billing information to avoid service interruption."
            )

        # ACTIVE: no issues
        return None

    # ── Feature entitlement guard ──────────────────────────────────────────

    async def check_feature(self, org_id: str, feature_key: str, feature_display_name: str) -> None:
        """
        Checks that a specific feature (e.g. 'api_access', 'webhooks', 'custom_voices')
        is enabled for the org's subscription.

        Trial plan (Starter) disables: api_access=false, custom_voices=false
        Growth/Business plans enable all features.

        Raises ``FeatureNotEnabledError`` (403) if disabled.
        """
        from app.models.subscription import Subscription
        from app.models.subscription_feature import SubscriptionFeature

        # Load subscription_id for this org
        sub_result = await self._db.execute(
            select(Subscription.id).where(Subscription.organization_id == org_id)
        )
        subscription_id = sub_result.scalar_one_or_none()
        if subscription_id is None:
            return  # No subscription row → skip (dev/seeding scenario)

        feat_result = await self._db.execute(
            select(SubscriptionFeature).where(
                SubscriptionFeature.subscription_id == subscription_id,
                SubscriptionFeature.feature_key == feature_key,
            )
        )
        feature = feat_result.scalar_one_or_none()

        if feature is None:
            # Feature not listed in subscription_features → not part of this plan → blocked
            raise FeatureNotEnabledError(feature_display_name)

        if not feature.is_enabled:
            raise FeatureNotEnabledError(feature_display_name)

    async def check_knowledge_bases(self, org_id: str) -> None:
        """
        Raises ``PlanLimitError`` if the org has reached its ``knowledge_bases`` quota
        (checked via ``subscription_features`` or ``plan.features['knowledge_bases']``).
        """
        from app.models.knowledge_base import KnowledgeBase
        from app.models.subscription_feature import SubscriptionFeature

        subscription = await _load_subscription_with_plan(org_id, self._db)
        if subscription is None:
            return

        # 1. Check subscription_features row if present
        feat_result = await self._db.execute(
            select(SubscriptionFeature).where(
                SubscriptionFeature.subscription_id == subscription.id,
                SubscriptionFeature.feature_key == "knowledge_bases",
            )
        )
        feat = feat_result.scalar_one_or_none()
        if feat is not None:
            if not feat.is_enabled:
                raise FeatureNotEnabledError("Knowledge Bases")
            max_kbs = feat.limit_value
        else:
            raw_limit = (subscription.plan.features or {}).get("knowledge_bases") if subscription.plan else None
            max_kbs = int(raw_limit) if isinstance(raw_limit, int) else None

        if max_kbs is None or max_kbs == _UNLIMITED:
            return

        current_count = (
            await self._db.execute(
                select(func.count(KnowledgeBase.id)).where(KnowledgeBase.organization_id == org_id)
            )
        ).scalar_one()

        if current_count >= max_kbs:
            raise PlanLimitError(
                f"Your plan allows a maximum of {max_kbs} Knowledge Base(s). "
                f"You currently have {current_count}. "
                "Please upgrade your plan or delete an existing Knowledge Base."
            )

    # ── Agent limit ────────────────────────────────────────────────────────

    async def check_agents(self, org_id: str) -> None:
        """
        Raises ``PlanLimitError`` if the org already has at or above its
        ``plan.max_agents`` active (non-deleted) agents.
        """
        from app.models.agent import Agent

        subscription = await _load_subscription_with_plan(org_id, self._db)
        if subscription is None or subscription.plan is None:
            return
        plan = subscription.plan

        if plan.max_agents == _UNLIMITED:
            return  # no cap

        # Count non-soft-deleted agents
        result = await self._db.execute(
            select(func.count(Agent.id)).where(
                Agent.organization_id == org_id,
                Agent.deleted_at.is_(None),
            )
        )
        current_count: int = result.scalar_one()

        if current_count >= plan.max_agents:
            raise PlanLimitError(
                f"Your plan allows a maximum of {plan.max_agents} agent(s). "
                f"You currently have {current_count}. "
                "Please upgrade your plan or delete an existing agent."
            )

    # ── Contact limit ──────────────────────────────────────────────────────

    async def check_contacts(self, org_id: str, incoming_count: int = 1) -> None:
        """
        Raises ``PlanLimitError`` if importing/creating ``incoming_count`` new
        contacts would exceed ``plan.max_contacts``.
        """
        from app.models.contact import Contact

        subscription = await _load_subscription_with_plan(org_id, self._db)
        if subscription is None or subscription.plan is None:
            return
        plan = subscription.plan

        if plan.max_contacts == _UNLIMITED:
            return  # no cap

        result = await self._db.execute(
            select(func.count(Contact.id)).where(
                Contact.organization_id == org_id,
                Contact.deleted_at.is_(None),
            )
        )
        current_count: int = result.scalar_one()

        if current_count + incoming_count > plan.max_contacts:
            remaining = max(0, plan.max_contacts - current_count)
            raise PlanLimitError(
                f"Your plan allows a maximum of {plan.max_contacts} contact(s). "
                f"You have {current_count} and are trying to add {incoming_count}. "
                f"Only {remaining} slot(s) remaining. "
                "Please upgrade your plan."
            )

    # ── Concurrent call limit (Redis atomic counter — Section 6) ──────────

    async def check_concurrent_calls(self, org_id: str) -> None:
        """
        Atomically increments the concurrent-calls Redis counter and raises
        ``PlanLimitError`` if the org would exceed ``plan.max_concurrent_calls``.

        **Important**: call ``release_call_slot(org_id)`` when the call ends
        (done inside the telephony handler or post-call Celery task).
        """
        subscription = await _load_subscription_with_plan(org_id, self._db)
        max_concurrent = subscription.plan.max_concurrent_calls if (subscription and subscription.plan) else 5

        key = f"concurrent_calls:{org_id}"
        current = await self._redis.incr(key)
        await self._redis.expire(key, 7200)  # 2-hour safety TTL

        if current > max_concurrent:
            # Undo the increment — we're not starting the call
            await self._redis.decr(key)
            raise PlanLimitError(
                f"Your plan allows a maximum of {max_concurrent} concurrent call(s). "
                "Please wait for an active call to finish before starting a new one."
            )

    @staticmethod
    async def release_call_slot(redis: Redis, org_id: str) -> None:
        """Decrement the concurrent-calls counter when a call ends."""
        key = f"concurrent_calls:{org_id}"
        current = await redis.get(key)
        if current is not None and int(current) > 0:
            await redis.decr(key)

    # ── Monthly calls limit ────────────────────────────────────────────────

    async def check_monthly_calls(self, org_id: str) -> None:
        """
        Raises ``PlanLimitError`` if the org has already reached
        ``plan.max_calls_per_month`` calls this calendar month.
        """
        from app.models.call import Call
        from app.models.enums import CallStatus
        from app.core.time import utcnow
        from datetime import datetime

        subscription = await _load_subscription_with_plan(org_id, self._db)
        if subscription is None or subscription.plan is None:
            return
        plan = subscription.plan

        if plan.max_calls_per_month == _UNLIMITED:
            return

        now = utcnow()
        period_start = datetime(now.year, now.month, 1)

        result = await self._db.execute(
            select(func.count(Call.id)).where(
                Call.organization_id == org_id,
                Call.created_at >= period_start,
                Call.status.not_in([CallStatus.QUEUED]),  # only real attempts
            )
        )
        current_count: int = result.scalar_one()

        if current_count >= plan.max_calls_per_month:
            raise PlanLimitError(
                f"Your plan allows {plan.max_calls_per_month} call(s) per month. "
                f"You have already made {current_count} calls this month. "
                "Please upgrade your plan or wait until next month."
            )

    # ── Monthly calling minutes limit ──────────────────────────────────────

    async def check_monthly_minutes(self, org_id: str) -> int:
        """
        Check available monthly calling seconds for the organization.

        Thin delegation to QuotaMeterService.available().
        Raises PlanLimitError if quota is exhausted.
        """
        from app.services.quota_meter_service import QuotaMeterService

        quota_service = QuotaMeterService(self._redis)
        available_s = await quota_service.available(org_id, db=self._db)
        if available_s <= 0:
            raise PlanLimitError(
                "Your monthly calling minutes quota has been exhausted. "
                "Please upgrade your plan or purchase an add-on minute pack to continue making calls."
            )
        return available_s


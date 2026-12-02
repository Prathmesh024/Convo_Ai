"""
Enumerations for every fixed-value column.

Stored as ``VARCHAR`` + ``CHECK`` constraint (not native PostgreSQL ENUMs):
the DB still rejects invalid values, but adding a value is a simple
constraint swap in a migration rather than an ``ALTER TYPE``.
"""

from enum import StrEnum


class OrganizationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    TRIAL = "TRIAL"
    CANCELLED = "CANCELLED"


class UserStatus(StrEnum):
    ACTIVE = "ACTIVE"
    INVITED = "INVITED"
    DISABLED = "DISABLED"


class SystemRole(StrEnum):
    """Names of the built-in roles seeded with ``organization_id = NULL``."""

    ADMIN = "ADMIN"
    MANAGER = "MANAGER"
    VIEWER = "VIEWER"


class PlatformRole(StrEnum):
    SUPER_ADMIN = "SUPER_ADMIN"
    PLATFORM_MANAGER = "PLATFORM_MANAGER"


class AgentStatus(StrEnum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    ARCHIVED = "ARCHIVED"


class VoiceProvider(StrEnum):
    GROQ = "groq"
    ELEVENLABS = "elevenlabs"
    CARTESIA = "cartesia"


class HttpMethod(StrEnum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"


class TelephonyProviderName(StrEnum):
    TWILIO = "twilio"
    PLIVO = "plivo"
    EXOTEL = "exotel"
    ZEGOCLOUD = "zegocloud"


class PhoneNumberDirection(StrEnum):
    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"
    BOTH = "BOTH"


class CallDirection(StrEnum):
    INBOUND = "INBOUND"
    OUTBOUND = "OUTBOUND"


class CallStatus(StrEnum):
    QUEUED = "QUEUED"
    DIALING = "DIALING"
    RINGING = "RINGING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    NO_ANSWER = "NO_ANSWER"
    BUSY = "BUSY"
    TRANSFERRED = "TRANSFERRED"


class Sentiment(StrEnum):
    POSITIVE = "POSITIVE"
    NEUTRAL = "NEUTRAL"
    NEGATIVE = "NEGATIVE"


class ContactStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DO_NOT_CALL = "DO_NOT_CALL"
    ARCHIVED = "ARCHIVED"


class CarrierStatus(StrEnum):
    ACTIVE = "ACTIVE"
    PORTED = "PORTED"
    INVALID = "INVALID"
    DND = "DND"


class CampaignStatus(StrEnum):
    DRAFT = "DRAFT"
    SCHEDULED = "SCHEDULED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    PAUSED_QUOTA = "PAUSED_QUOTA"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class CampaignContactStatus(StrEnum):
    QUEUED = "QUEUED"
    DIALING = "DIALING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    NO_ANSWER = "NO_ANSWER"
    BUSY = "BUSY"
    FAILED = "FAILED"
    DNC_SKIPPED = "DNC_SKIPPED"


class SubscriptionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    PAST_DUE = "PAST_DUE"
    CANCELLED = "CANCELLED"
    TRIAL = "TRIAL"


class BillingCycle(StrEnum):
    MONTHLY = "MONTHLY"
    YEARLY = "YEARLY"


class PaymentGateway(StrEnum):
    RAZORPAY = "razorpay"
    STRIPE = "stripe"


class WebhookDeliveryStatus(StrEnum):
    PENDING = "PENDING"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    RETRYING = "RETRYING"


class KnowledgeDocumentType(StrEnum):
    TEXT = "TEXT"
    FAQ = "FAQ"
    FILE = "FILE"
    URL = "URL"


class KnowledgeDocumentStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    READY = "READY"
    FAILED = "FAILED"


class MinuteGrantSource(StrEnum):
    ADDON_PURCHASE = "ADDON_PURCHASE"
    ADMIN_GRANT = "ADMIN_GRANT"
    PROMO = "PROMO"


class MinuteGrantStatus(StrEnum):
    ACTIVE = "ACTIVE"
    EXHAUSTED = "EXHAUSTED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class MinutePackTransactionStatus(StrEnum):
    CREATED = "CREATED"
    PAID = "PAID"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"


class MinuteLedgerEntryType(StrEnum):
    PLAN_USAGE = "PLAN_USAGE"
    ADDON_USAGE = "ADDON_USAGE"
    GRANT = "GRANT"
    EXPIRY = "EXPIRY"
    ADJUSTMENT = "ADJUSTMENT"


class CallEndReason(StrEnum):
    COMPLETED = "completed"
    CALLER_HUNG_UP = "caller_hung_up"
    AGENT_HUNG_UP = "agent_hung_up"
    TIMEOUT = "timeout"
    ERROR = "error"
    QUOTA_EXHAUSTED = "quota_exhausted"
    MAX_DURATION = "max_duration"


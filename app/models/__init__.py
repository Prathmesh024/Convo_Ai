"""
SQLAlchemy ORM models — 28 tables in one PostgreSQL 15 + pgvector database.

Importing this package registers every table on ``Base.metadata`` (required by
Alembic autogenerate and by relationship resolution).

Structured (relational) layer
    Auth & tenancy : Organization, User, Role, PlatformUser
    Agent config   : Agent, AgentTool, PhoneNumber
    Calling        : Call, CallTranscript, CallAnalysis
    Campaigns      : Contact, ExotelContact, SuppressionEntry, Campaign, CampaignContact
    Billing        : Plan, Subscription, SubscriptionFeature, UsageRecord, ApiKey,
                     MinutePack, MinutePackTransaction, MinuteGrant, MinuteLedger
    Webhooks       : WebhookEndpoint, WebhookDelivery
    Audit          : OrgAuditLog, PlatformAuditLog
Vector (RAG) layer
    KnowledgeBase, KnowledgeDocument, KnowledgeChunk, agent_knowledge_bases
"""

from app.models.agent import Agent
from app.models.agent_knowledge_base import agent_knowledge_bases
from app.models.agent_tool import AgentTool
from app.models.api_key import ApiKey
from app.models.base import Base
from app.models.call import Call
from app.models.call_analysis import CallAnalysis
from app.models.call_transcript import CallTranscript
from app.models.campaign import Campaign
from app.models.campaign_contact import CampaignContact
from app.models.contact import Contact
from app.models.exotel_contact import ExotelContact
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_document import KnowledgeDocument
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.minute_pack import MinutePack
from app.models.minute_pack_transaction import MinutePackTransaction
from app.models.org_audit_log import OrgAuditLog
from app.models.organization import Organization
from app.models.phone_number import PhoneNumber
from app.models.plan import Plan
from app.models.platform_audit_log import PlatformAuditLog
from app.models.platform_user import PlatformUser
from app.models.quota_warning_notification import QuotaWarningNotification
from app.models.role import Role
from app.models.subscription import Subscription
from app.models.subscription_feature import SubscriptionFeature
from app.models.suppression_entry import SuppressionEntry
from app.models.usage_record import UsageRecord
from app.models.user import User
from app.models.webhook_delivery import WebhookDelivery
from app.models.webhook_endpoint import WebhookEndpoint

__all__ = [
    "Agent",
    "AgentTool",
    "ApiKey",
    "Base",
    "Call",
    "CallAnalysis",
    "CallTranscript",
    "Campaign",
    "CampaignContact",
    "Contact",
    "ExotelContact",
    "KnowledgeBase",
    "KnowledgeChunk",
    "KnowledgeDocument",
    "MinuteGrant",
    "MinuteLedger",
    "MinutePack",
    "MinutePackTransaction",
    "OrgAuditLog",
    "Organization",
    "PhoneNumber",
    "Plan",
    "PlatformAuditLog",
    "PlatformUser",
    "QuotaWarningNotification",
    "Role",
    "Subscription",
    "SubscriptionFeature",
    "SuppressionEntry",
    "UsageRecord",
    "User",
    "WebhookDelivery",
    "WebhookEndpoint",
    "agent_knowledge_bases",
]


"""Initial schema: 28 tables (24 relational + 4 vector/RAG) on PostgreSQL 15 + pgvector.

Revision ID: 0001
Revises:
Create Date: 2026-09-23

Section 5 / Rule 4: the first statement enables the pgvector extension.
Generated with `alembic revision --autogenerate` from app/models and verified
with `alembic check` (models and migration are identical).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
import pgvector.sqlalchemy

revision: str = '0001'
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table('organizations',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('slug', sa.String(length=100), nullable=False),
    sa.Column('logo_url', sa.Text(), nullable=True),
    sa.Column('timezone', sa.String(length=50), server_default='Asia/Kolkata', nullable=False),
    sa.Column('status', sa.Enum('ACTIVE', 'SUSPENDED', 'TRIAL', 'CANCELLED', name='status', native_enum=False, create_constraint=True, length=20), server_default='ACTIVE', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_organizations')),
    sa.UniqueConstraint('slug', name=op.f('uq_organizations_slug'))
    )
    op.create_index('idx_organizations_status', 'organizations', ['status'], unique=False)
    op.create_table('plans',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('price_monthly', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('price_yearly', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('max_agents', sa.Integer(), nullable=False),
    sa.Column('max_calls_per_month', sa.Integer(), nullable=False),
    sa.Column('max_minutes_per_month', sa.Integer(), nullable=False),
    sa.Column('max_contacts', sa.Integer(), nullable=False),
    sa.Column('max_concurrent_calls', sa.Integer(), nullable=False),
    sa.Column('features', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('max_agents >= -1 AND max_calls_per_month >= -1 AND max_minutes_per_month >= -1 AND max_contacts >= -1 AND max_concurrent_calls >= 1', name=op.f('ck_plans_limits_valid')),
    sa.CheckConstraint('price_monthly >= 0 AND price_yearly >= 0', name=op.f('ck_plans_prices_non_negative')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_plans')),
    sa.UniqueConstraint('name', name=op.f('uq_plans_name'))
    )
    op.create_table('platform_users',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('email', sa.String(length=320), nullable=False),
    sa.Column('password_hash', sa.Text(), nullable=False),
    sa.Column('full_name', sa.String(length=255), nullable=False),
    sa.Column('platform_role', sa.Enum('SUPER_ADMIN', 'PLATFORM_MANAGER', name='platform_role', native_enum=False, create_constraint=True, length=50), server_default='SUPER_ADMIN', nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('last_login_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('email = lower(email)', name=op.f('ck_platform_users_email_lowercase')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_platform_users')),
    sa.UniqueConstraint('email', name=op.f('uq_platform_users_email'))
    )
    op.create_table('agents',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('purpose', sa.String(length=500), nullable=True),
    sa.Column('status', sa.Enum('DRAFT', 'ACTIVE', 'PAUSED', 'ARCHIVED', name='status', native_enum=False, create_constraint=True, length=20), server_default='DRAFT', nullable=False),
    sa.Column('system_prompt', sa.Text(), server_default='', nullable=False),
    sa.Column('greeting', sa.Text(), nullable=True),
    sa.Column('personality', sa.String(length=100), nullable=True),
    sa.Column('tone', sa.String(length=100), nullable=True),
    sa.Column('objectives', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('escalation_rules', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('voice_provider', sa.Enum('groq', 'elevenlabs', 'cartesia', name='voice_provider', native_enum=False, create_constraint=True, length=50), server_default='groq', nullable=False),
    sa.Column('voice_id', sa.String(length=100), server_default='tara', nullable=False),
    sa.Column('language', sa.String(length=20), server_default='en-IN', nullable=False),
    sa.Column('speaking_speed', sa.Float(), server_default=sa.text('1.0'), nullable=False),
    sa.Column('max_call_duration_sec', sa.Integer(), server_default=sa.text('600'), nullable=False),
    sa.Column('silence_timeout_sec', sa.Integer(), server_default=sa.text('8'), nullable=False),
    sa.Column('human_handoff_enabled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('handoff_number', sa.String(length=20), nullable=True),
    sa.Column('business_hours', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('model_config', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text('\'{"temperature": 0.7, "max_tokens": 150, "model": "openai/gpt-oss-120b"}\'::jsonb'), nullable=False),
    sa.Column('call_recording_enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("handoff_number ~ '^\\+[1-9][0-9]{7,14}$'", name=op.f('ck_agents_handoff_number_e164')),
    sa.CheckConstraint('NOT human_handoff_enabled OR handoff_number IS NOT NULL', name=op.f('ck_agents_handoff_number_required')),
    sa.CheckConstraint('max_call_duration_sec > 0', name=op.f('ck_agents_max_call_duration_positive')),
    sa.CheckConstraint('silence_timeout_sec > 0', name=op.f('ck_agents_silence_timeout_positive')),
    sa.CheckConstraint('speaking_speed > 0 AND speaking_speed <= 4', name=op.f('ck_agents_speaking_speed_range')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_agents_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_agents'))
    )
    op.create_index('idx_agents_org', 'agents', ['organization_id'], unique=False)
    op.create_index('idx_agents_org_status', 'agents', ['organization_id', 'status'], unique=False, postgresql_where=sa.text('deleted_at IS NULL'))
    op.create_table('api_keys',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('key_prefix', sa.String(length=8), nullable=False),
    sa.Column('key_hash', sa.Text(), nullable=False),
    sa.Column('scopes', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('last_used_at', sa.DateTime(), nullable=True),
    sa.Column('expires_at', sa.DateTime(), nullable=True),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_api_keys_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_api_keys'))
    )
    op.create_index('idx_api_keys_org', 'api_keys', ['organization_id'], unique=False)
    op.create_index('idx_api_keys_prefix', 'api_keys', ['key_prefix'], unique=False, postgresql_where=sa.text('is_active'))
    op.create_table('contacts',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=True),
    sa.Column('phone_number', sa.String(length=20), nullable=False),
    sa.Column('email', sa.String(length=320), nullable=True),
    sa.Column('company', sa.String(length=255), nullable=True),
    sa.Column('tags', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('custom_fields', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('source', sa.String(length=100), nullable=True),
    sa.Column('status', sa.Enum('ACTIVE', 'DO_NOT_CALL', 'ARCHIVED', name='status', native_enum=False, create_constraint=True, length=20), server_default='ACTIVE', nullable=False),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("phone_number ~ '^\\+[1-9][0-9]{7,14}$'", name=op.f('ck_contacts_phone_number_e164')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_contacts_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_contacts'))
    )
    op.create_index('idx_contacts_org', 'contacts', ['organization_id'], unique=False)
    op.create_index('idx_contacts_org_phone', 'contacts', ['organization_id', 'phone_number'], unique=True, postgresql_where=sa.text('deleted_at IS NULL'))
    op.create_index('idx_contacts_tags', 'contacts', ['tags'], unique=False, postgresql_using='gin', postgresql_ops={'tags': 'jsonb_path_ops'})
    op.create_table('knowledge_bases',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_knowledge_bases_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_bases'))
    )
    op.create_index('idx_kb_org', 'knowledge_bases', ['organization_id'], unique=False)
    op.create_table('platform_audit_logs',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('platform_user_id', sa.String(length=26), nullable=False),
    sa.Column('action', sa.String(length=200), nullable=False),
    sa.Column('target_org_id', sa.String(length=26), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('ip_address', sa.String(length=45), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['platform_user_id'], ['platform_users.id'], name=op.f('fk_platform_audit_logs_platform_user_id_platform_users'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_platform_audit_logs'))
    )
    op.create_index('idx_platform_audit_logs_created', 'platform_audit_logs', [sa.text('created_at DESC')], unique=False)
    op.create_index('idx_platform_audit_logs_target_org', 'platform_audit_logs', ['target_org_id'], unique=False)
    op.create_index('idx_platform_audit_logs_user', 'platform_audit_logs', ['platform_user_id'], unique=False)
    op.create_table('roles',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=True),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('permissions', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('is_system', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_roles_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_roles'))
    )
    op.create_index('idx_roles_org', 'roles', ['organization_id'], unique=False)
    op.create_index('uq_roles_org_name', 'roles', ['organization_id', 'name'], unique=True, postgresql_where=sa.text('organization_id IS NOT NULL'))
    op.create_index('uq_roles_system_name', 'roles', ['name'], unique=True, postgresql_where=sa.text('organization_id IS NULL'))
    op.create_table('subscriptions',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('plan_id', sa.String(length=26), nullable=False),
    sa.Column('status', sa.Enum('ACTIVE', 'PAST_DUE', 'CANCELLED', 'TRIAL', name='status', native_enum=False, create_constraint=True, length=20), server_default='TRIAL', nullable=False),
    sa.Column('billing_cycle', sa.Enum('MONTHLY', 'YEARLY', name='billing_cycle', native_enum=False, create_constraint=True, length=20), server_default='MONTHLY', nullable=False),
    sa.Column('current_period_start', sa.DateTime(), nullable=False),
    sa.Column('current_period_end', sa.DateTime(), nullable=False),
    sa.Column('payment_gateway', sa.Enum('razorpay', 'stripe', name='payment_gateway', native_enum=False, create_constraint=True, length=50), nullable=True),
    sa.Column('gateway_subscription_id', sa.Text(), nullable=True),
    sa.Column('admin_notes', sa.Text(), nullable=True),
    sa.Column('managed_by_admin_id', sa.String(length=26), nullable=True),
    sa.Column('metadata_', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('current_period_end > current_period_start', name=op.f('ck_subscriptions_period_valid')),
    sa.ForeignKeyConstraint(['managed_by_admin_id'], ['platform_users.id'], name=op.f('fk_subscriptions_managed_by_admin_id_platform_users'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_subscriptions_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['plan_id'], ['plans.id'], name=op.f('fk_subscriptions_plan_id_plans'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_subscriptions')),
    sa.UniqueConstraint('organization_id', name=op.f('uq_subscriptions_organization_id'))
    )
    op.create_index('idx_subscriptions_gateway_sub', 'subscriptions', ['gateway_subscription_id'], unique=True, postgresql_where=sa.text('gateway_subscription_id IS NOT NULL'))
    op.create_index('idx_subscriptions_plan', 'subscriptions', ['plan_id'], unique=False)
    op.create_index('idx_subscriptions_status_period_end', 'subscriptions', ['status', 'current_period_end'], unique=False)
    op.create_table('suppression_entries',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('phone_number', sa.String(length=20), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("phone_number ~ '^\\+[1-9][0-9]{7,14}$'", name=op.f('ck_suppression_entries_phone_number_e164')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_suppression_entries_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_suppression_entries'))
    )
    op.create_index('idx_suppression_org_phone', 'suppression_entries', ['organization_id', 'phone_number'], unique=True)
    op.create_table('usage_records',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('period_month', sa.String(length=7), nullable=False),
    sa.Column('total_calls', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('total_minutes', sa.Float(), server_default=sa.text('0'), nullable=False),
    sa.Column('groq_llm_tokens', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('groq_stt_seconds', sa.Float(), server_default=sa.text('0'), nullable=False),
    sa.Column('groq_tts_chars', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('groq_cost_usd', sa.Numeric(precision=10, scale=4), server_default=sa.text('0'), nullable=False),
    sa.Column('tts_fallback_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("period_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name=op.f('ck_usage_records_period_month_format')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_usage_records_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_usage_records'))
    )
    op.create_index('idx_usage_org_month', 'usage_records', ['organization_id', 'period_month'], unique=True)
    op.create_table('webhook_endpoints',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('url', sa.Text(), nullable=False),
    sa.Column('events', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('secret_encrypted', sa.Text(), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("url LIKE 'https://%'", name=op.f('ck_webhook_endpoints_url_https_only')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_webhook_endpoints_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_webhook_endpoints'))
    )
    op.create_index('idx_webhook_endpoints_org', 'webhook_endpoints', ['organization_id'], unique=False)
    op.create_table('agent_knowledge_bases',
    sa.Column('agent_id', sa.String(length=26), nullable=False),
    sa.Column('knowledge_base_id', sa.String(length=26), nullable=False),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], name=op.f('fk_agent_knowledge_bases_agent_id_agents'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['knowledge_base_id'], ['knowledge_bases.id'], name=op.f('fk_agent_knowledge_bases_knowledge_base_id_knowledge_bases'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('agent_id', 'knowledge_base_id', name=op.f('pk_agent_knowledge_bases'))
    )
    op.create_index('idx_akb_knowledge_base', 'agent_knowledge_bases', ['knowledge_base_id'], unique=False)
    op.create_table('agent_tools',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('agent_id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('method', sa.Enum('GET', 'POST', 'PUT', 'PATCH', 'DELETE', name='method', native_enum=False, create_constraint=True, length=10), nullable=False),
    sa.Column('endpoint_url', sa.Text(), nullable=False),
    sa.Column('headers', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('auth_value_encrypted', sa.Text(), nullable=True),
    sa.Column('params_schema', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("name ~ '^[a-zA-Z0-9_-]{1,64}$'", name=op.f('ck_agent_tools_function_name_format')),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], name=op.f('fk_agent_tools_agent_id_agents'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_agent_tools')),
    sa.UniqueConstraint('agent_id', 'name', name=op.f('uq_agent_tools_agent_id_name'))
    )
    op.create_index('idx_agent_tools_agent', 'agent_tools', ['agent_id'], unique=False)
    op.create_table('exotel_contacts',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('contact_id', sa.String(length=26), nullable=False),
    sa.Column('exotel_contact_sid', sa.String(length=100), nullable=True),
    sa.Column('virtual_number', sa.String(length=20), nullable=False),
    sa.Column('caller_id', sa.String(length=20), nullable=True),
    sa.Column('call_flow_id', sa.String(length=100), nullable=True),
    sa.Column('circle', sa.String(length=50), nullable=True),
    sa.Column('carrier_status', sa.Enum('ACTIVE', 'PORTED', 'INVALID', 'DND', name='carrier_status', native_enum=False, create_constraint=True, length=20), server_default='ACTIVE', nullable=False),
    sa.Column('metadata_', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['contact_id'], ['contacts.id'], name=op.f('fk_exotel_contacts_contact_id_contacts'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_exotel_contacts'))
    )
    op.create_index('idx_exotel_contacts_contact', 'exotel_contacts', ['contact_id'], unique=False)
    op.create_index('idx_exotel_contacts_virtual_number', 'exotel_contacts', ['virtual_number'], unique=False)
    op.create_table('knowledge_documents',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('knowledge_base_id', sa.String(length=26), nullable=False),
    sa.Column('type', sa.Enum('TEXT', 'FAQ', 'FILE', 'URL', name='type', native_enum=False, create_constraint=True, length=20), nullable=False),
    sa.Column('title', sa.String(length=500), nullable=False),
    sa.Column('source_url', sa.Text(), nullable=True),
    sa.Column('file_url', sa.Text(), nullable=True),
    sa.Column('file_s3_key', sa.Text(), nullable=True),
    sa.Column('raw_content', sa.Text(), nullable=True),
    sa.Column('status', sa.Enum('PENDING', 'PROCESSING', 'READY', 'FAILED', name='status', native_enum=False, create_constraint=True, length=20), server_default='PENDING', nullable=False),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('chunk_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("type <> 'URL' OR source_url IS NOT NULL", name=op.f('ck_knowledge_documents_url_requires_source')),
    sa.CheckConstraint('chunk_count >= 0', name=op.f('ck_knowledge_documents_chunk_count_non_negative')),
    sa.ForeignKeyConstraint(['knowledge_base_id'], ['knowledge_bases.id'], name=op.f('fk_knowledge_documents_knowledge_base_id_knowledge_bases'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_documents'))
    )
    op.create_index('idx_kd_kb', 'knowledge_documents', ['knowledge_base_id', 'status'], unique=False)
    op.create_table('phone_numbers',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('provider', sa.Enum('twilio', 'plivo', 'exotel', name='provider', native_enum=False, create_constraint=True, length=50), nullable=False),
    sa.Column('provider_sid', sa.String(length=100), nullable=True),
    sa.Column('agent_id', sa.String(length=26), nullable=True),
    sa.Column('direction', sa.Enum('INBOUND', 'OUTBOUND', 'BOTH', name='direction', native_enum=False, create_constraint=True, length=20), server_default='BOTH', nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint("number ~ '^\\+[1-9][0-9]{7,14}$'", name=op.f('ck_phone_numbers_number_e164')),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], name=op.f('fk_phone_numbers_agent_id_agents'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_phone_numbers_organization_id_organizations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_phone_numbers')),
    sa.UniqueConstraint('number', name=op.f('uq_phone_numbers_number'))
    )
    op.create_index('idx_phone_numbers_agent', 'phone_numbers', ['agent_id'], unique=False)
    op.create_index('idx_phone_numbers_org', 'phone_numbers', ['organization_id'], unique=False)
    op.create_table('subscription_features',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('subscription_id', sa.String(length=26), nullable=False),
    sa.Column('feature_key', sa.String(length=100), nullable=False),
    sa.Column('feature_name', sa.String(length=255), nullable=False),
    sa.Column('is_enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('limit_value', sa.Integer(), nullable=True),
    sa.Column('used_value', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('metadata_', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('limit_value IS NULL OR limit_value >= -1', name=op.f('ck_subscription_features_limit_value_valid')),
    sa.CheckConstraint('used_value >= 0', name=op.f('ck_subscription_features_used_value_non_negative')),
    sa.ForeignKeyConstraint(['subscription_id'], ['subscriptions.id'], name=op.f('fk_subscription_features_subscription_id_subscriptions'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_subscription_features')),
    sa.UniqueConstraint('subscription_id', 'feature_key', name=op.f('uq_subscription_features_subscription_id_feature_key'))
    )
    op.create_table('users',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('email', sa.String(length=320), nullable=False),
    sa.Column('password_hash', sa.Text(), nullable=True),
    sa.Column('full_name', sa.String(length=255), nullable=False),
    sa.Column('role_id', sa.String(length=26), nullable=True),
    sa.Column('status', sa.Enum('ACTIVE', 'INVITED', 'DISABLED', name='status', native_enum=False, create_constraint=True, length=20), server_default='ACTIVE', nullable=False),
    sa.Column('last_login_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('email = lower(email)', name=op.f('ck_users_email_lowercase')),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_users_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['role_id'], ['roles.id'], name=op.f('fk_users_role_id_roles'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_users')),
    sa.UniqueConstraint('email', name=op.f('uq_users_email'))
    )
    op.create_index('idx_users_org', 'users', ['organization_id'], unique=False)
    op.create_index('idx_users_role', 'users', ['role_id'], unique=False)
    op.create_table('webhook_deliveries',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('webhook_endpoint_id', sa.String(length=26), nullable=False),
    sa.Column('event_type', sa.String(length=100), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'DELIVERED', 'FAILED', 'RETRYING', name='status', native_enum=False, create_constraint=True, length=20), server_default='PENDING', nullable=False),
    sa.Column('attempt_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('last_response_code', sa.Integer(), nullable=True),
    sa.Column('next_retry_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('attempt_count >= 0', name=op.f('ck_webhook_deliveries_attempt_count_non_negative')),
    sa.ForeignKeyConstraint(['webhook_endpoint_id'], ['webhook_endpoints.id'], name=op.f('fk_webhook_deliveries_webhook_endpoint_id_webhook_endpoints'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_webhook_deliveries'))
    )
    op.create_index('idx_webhook_deliveries_due', 'webhook_deliveries', ['next_retry_at'], unique=False, postgresql_where=sa.text("status IN ('PENDING', 'RETRYING')"))
    op.create_index('idx_webhook_deliveries_endpoint', 'webhook_deliveries', ['webhook_endpoint_id'], unique=False)
    op.create_table('campaigns',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('agent_id', sa.String(length=26), nullable=False),
    sa.Column('phone_number_id', sa.String(length=26), nullable=False),
    sa.Column('status', sa.Enum('DRAFT', 'SCHEDULED', 'RUNNING', 'PAUSED', 'COMPLETED', 'CANCELLED', 'FAILED', name='status', native_enum=False, create_constraint=True, length=20), server_default='DRAFT', nullable=False),
    sa.Column('start_date', sa.Date(), nullable=True),
    sa.Column('start_time', sa.Time(), nullable=True),
    sa.Column('timezone', sa.String(length=50), server_default='Asia/Kolkata', nullable=False),
    sa.Column('calling_days', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text('\'["mon", "tue", "wed", "thu", "fri"]\'::jsonb'), nullable=False),
    sa.Column('calling_window_start', sa.Time(), nullable=True),
    sa.Column('calling_window_end', sa.Time(), nullable=True),
    sa.Column('max_concurrency', sa.Integer(), server_default=sa.text('5'), nullable=False),
    sa.Column('retry_config', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text('\'{"max_retries": 2, "interval_min": 30}\'::jsonb'), nullable=False),
    sa.Column('total_contacts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('completed_contacts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('(calling_window_start IS NULL) = (calling_window_end IS NULL)', name=op.f('ck_campaigns_calling_window_complete')),
    sa.CheckConstraint('max_concurrency > 0', name=op.f('ck_campaigns_max_concurrency_positive')),
    sa.CheckConstraint('total_contacts >= 0 AND completed_contacts >= 0', name=op.f('ck_campaigns_counters_non_negative')),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], name=op.f('fk_campaigns_agent_id_agents'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_campaigns_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['phone_number_id'], ['phone_numbers.id'], name=op.f('fk_campaigns_phone_number_id_phone_numbers'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_campaigns'))
    )
    op.create_index('idx_campaigns_agent', 'campaigns', ['agent_id'], unique=False)
    op.create_index('idx_campaigns_dispatchable', 'campaigns', ['status'], unique=False, postgresql_where=sa.text("status IN ('SCHEDULED', 'RUNNING')"))
    op.create_index('idx_campaigns_org', 'campaigns', ['organization_id'], unique=False)
    op.create_index('idx_campaigns_org_status', 'campaigns', ['organization_id', 'status'], unique=False)
    op.create_index('idx_campaigns_phone_number', 'campaigns', ['phone_number_id'], unique=False)
    op.create_table('knowledge_chunks',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('knowledge_document_id', sa.String(length=26), nullable=False),
    sa.Column('content', sa.Text(), nullable=False),
    sa.Column('embedding', pgvector.sqlalchemy.Vector(dim=384), nullable=False),
    sa.Column('chunk_index', sa.Integer(), nullable=False),
    sa.Column('metadata_', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('chunk_index >= 0', name=op.f('ck_knowledge_chunks_chunk_index_non_negative')),
    sa.ForeignKeyConstraint(['knowledge_document_id'], ['knowledge_documents.id'], name=op.f('fk_knowledge_chunks_knowledge_document_id_knowledge_documents'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_chunks'))
    )
    op.create_index('idx_kc_doc', 'knowledge_chunks', ['knowledge_document_id', 'chunk_index'], unique=True)
    op.create_index('idx_kc_embedding_hnsw', 'knowledge_chunks', ['embedding'], unique=False, postgresql_using='hnsw', postgresql_with={'m': 16, 'ef_construction': 64}, postgresql_ops={'embedding': 'vector_cosine_ops'})
    op.create_table('org_audit_logs',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('user_id', sa.String(length=26), nullable=True),
    sa.Column('action', sa.String(length=200), nullable=False),
    sa.Column('resource_type', sa.String(length=100), nullable=False),
    sa.Column('resource_id', sa.String(length=26), nullable=True),
    sa.Column('changes', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('ip_address', sa.String(length=45), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_org_audit_logs_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_org_audit_logs_user_id_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_org_audit_logs'))
    )
    op.create_index('idx_org_audit_logs_org', 'org_audit_logs', ['organization_id', sa.text('created_at DESC')], unique=False)
    op.create_index('idx_org_audit_logs_resource', 'org_audit_logs', ['organization_id', 'resource_type', 'resource_id'], unique=False)
    op.create_index('idx_org_audit_logs_user', 'org_audit_logs', ['user_id'], unique=False)
    op.create_table('calls',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('organization_id', sa.String(length=26), nullable=False),
    sa.Column('agent_id', sa.String(length=26), nullable=False),
    sa.Column('contact_id', sa.String(length=26), nullable=True),
    sa.Column('campaign_id', sa.String(length=26), nullable=True),
    sa.Column('phone_number_id', sa.String(length=26), nullable=False),
    sa.Column('direction', sa.Enum('INBOUND', 'OUTBOUND', name='direction', native_enum=False, create_constraint=True, length=20), nullable=False),
    sa.Column('status', sa.Enum('QUEUED', 'DIALING', 'RINGING', 'IN_PROGRESS', 'COMPLETED', 'FAILED', 'NO_ANSWER', 'BUSY', 'TRANSFERRED', name='status', native_enum=False, create_constraint=True, length=30), server_default='QUEUED', nullable=False),
    sa.Column('from_number', sa.String(length=20), nullable=False),
    sa.Column('to_number', sa.String(length=20), nullable=False),
    sa.Column('telephony_call_sid', sa.String(length=100), nullable=True),
    sa.Column('started_at', sa.DateTime(), nullable=True),
    sa.Column('ended_at', sa.DateTime(), nullable=True),
    sa.Column('duration_sec', sa.Integer(), nullable=True),
    sa.Column('recording_url', sa.Text(), nullable=True),
    sa.Column('groq_llm_tokens', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('groq_stt_seconds', sa.Float(), server_default=sa.text('0'), nullable=False),
    sa.Column('groq_tts_chars', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('tts_fallback_provider', sa.String(length=50), nullable=True),
    sa.Column('end_reason', sa.String(length=100), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('duration_sec IS NULL OR duration_sec >= 0', name=op.f('ck_calls_duration_non_negative')),
    sa.CheckConstraint('ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at', name=op.f('ck_calls_ended_after_started')),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], name=op.f('fk_calls_agent_id_agents'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], name=op.f('fk_calls_campaign_id_campaigns'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['contact_id'], ['contacts.id'], name=op.f('fk_calls_contact_id_contacts'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_calls_organization_id_organizations'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['phone_number_id'], ['phone_numbers.id'], name=op.f('fk_calls_phone_number_id_phone_numbers'), ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_calls'))
    )
    op.create_index('idx_calls_agent', 'calls', ['agent_id'], unique=False)
    op.create_index('idx_calls_campaign', 'calls', ['campaign_id'], unique=False)
    op.create_index('idx_calls_contact', 'calls', ['contact_id'], unique=False)
    op.create_index('idx_calls_org_created', 'calls', ['organization_id', sa.text('created_at DESC')], unique=False)
    op.create_index('idx_calls_org_status', 'calls', ['organization_id', 'status'], unique=False)
    op.create_index('idx_calls_phone_number', 'calls', ['phone_number_id'], unique=False)
    op.create_index('idx_calls_telephony_sid', 'calls', ['telephony_call_sid'], unique=False, postgresql_where=sa.text('telephony_call_sid IS NOT NULL'))
    op.create_table('call_analyses',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('call_id', sa.String(length=26), nullable=False),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('sentiment', sa.Enum('POSITIVE', 'NEUTRAL', 'NEGATIVE', name='sentiment', native_enum=False, create_constraint=True, length=20), nullable=True),
    sa.Column('disposition', sa.String(length=255), nullable=True),
    sa.Column('extracted_data', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('next_action', sa.Text(), nullable=True),
    sa.Column('groq_model_used', sa.String(length=100), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['call_id'], ['calls.id'], name=op.f('fk_call_analyses_call_id_calls'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_call_analyses')),
    sa.UniqueConstraint('call_id', name=op.f('uq_call_analyses_call_id'))
    )
    op.create_table('call_transcripts',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('call_id', sa.String(length=26), nullable=False),
    sa.Column('raw_transcript', sa.Text(), nullable=True),
    sa.Column('turns', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.ForeignKeyConstraint(['call_id'], ['calls.id'], name=op.f('fk_call_transcripts_call_id_calls'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_call_transcripts')),
    sa.UniqueConstraint('call_id', name=op.f('uq_call_transcripts_call_id'))
    )
    op.create_table('campaign_contacts',
    sa.Column('id', sa.String(length=26), nullable=False),
    sa.Column('campaign_id', sa.String(length=26), nullable=False),
    sa.Column('contact_id', sa.String(length=26), nullable=False),
    sa.Column('status', sa.Enum('QUEUED', 'DIALING', 'IN_PROGRESS', 'COMPLETED', 'NO_ANSWER', 'BUSY', 'FAILED', 'DNC_SKIPPED', name='status', native_enum=False, create_constraint=True, length=30), server_default='QUEUED', nullable=False),
    sa.Column('attempt_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
    sa.Column('call_id', sa.String(length=26), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
    sa.CheckConstraint('attempt_count >= 0', name=op.f('ck_campaign_contacts_attempt_count_non_negative')),
    sa.ForeignKeyConstraint(['call_id'], ['calls.id'], name=op.f('fk_campaign_contacts_call_id_calls'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], name=op.f('fk_campaign_contacts_campaign_id_campaigns'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['contact_id'], ['contacts.id'], name=op.f('fk_campaign_contacts_contact_id_contacts'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_campaign_contacts')),
    sa.UniqueConstraint('campaign_id', 'contact_id', name=op.f('uq_campaign_contacts_campaign_id_contact_id'))
    )
    op.create_index('idx_campaign_contacts_call', 'campaign_contacts', ['call_id'], unique=False, postgresql_where=sa.text('call_id IS NOT NULL'))
    op.create_index('idx_campaign_contacts_contact', 'campaign_contacts', ['contact_id'], unique=False)
    op.create_index('idx_campaign_contacts_status', 'campaign_contacts', ['campaign_id', 'status', 'next_attempt_at'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_campaign_contacts_status', table_name='campaign_contacts')
    op.drop_index('idx_campaign_contacts_contact', table_name='campaign_contacts')
    op.drop_index('idx_campaign_contacts_call', table_name='campaign_contacts', postgresql_where=sa.text('call_id IS NOT NULL'))
    op.drop_table('campaign_contacts')
    op.drop_table('call_transcripts')
    op.drop_table('call_analyses')
    op.drop_index('idx_calls_telephony_sid', table_name='calls', postgresql_where=sa.text('telephony_call_sid IS NOT NULL'))
    op.drop_index('idx_calls_phone_number', table_name='calls')
    op.drop_index('idx_calls_org_status', table_name='calls')
    op.drop_index('idx_calls_org_created', table_name='calls')
    op.drop_index('idx_calls_contact', table_name='calls')
    op.drop_index('idx_calls_campaign', table_name='calls')
    op.drop_index('idx_calls_agent', table_name='calls')
    op.drop_table('calls')
    op.drop_index('idx_org_audit_logs_user', table_name='org_audit_logs')
    op.drop_index('idx_org_audit_logs_resource', table_name='org_audit_logs')
    op.drop_index('idx_org_audit_logs_org', table_name='org_audit_logs')
    op.drop_table('org_audit_logs')
    op.drop_index('idx_kc_embedding_hnsw', table_name='knowledge_chunks', postgresql_using='hnsw', postgresql_with={'m': 16, 'ef_construction': 64}, postgresql_ops={'embedding': 'vector_cosine_ops'})
    op.drop_index('idx_kc_doc', table_name='knowledge_chunks')
    op.drop_table('knowledge_chunks')
    op.drop_index('idx_campaigns_phone_number', table_name='campaigns')
    op.drop_index('idx_campaigns_org_status', table_name='campaigns')
    op.drop_index('idx_campaigns_org', table_name='campaigns')
    op.drop_index('idx_campaigns_dispatchable', table_name='campaigns', postgresql_where=sa.text("status IN ('SCHEDULED', 'RUNNING')"))
    op.drop_index('idx_campaigns_agent', table_name='campaigns')
    op.drop_table('campaigns')
    op.drop_index('idx_webhook_deliveries_endpoint', table_name='webhook_deliveries')
    op.drop_index('idx_webhook_deliveries_due', table_name='webhook_deliveries', postgresql_where=sa.text("status IN ('PENDING', 'RETRYING')"))
    op.drop_table('webhook_deliveries')
    op.drop_index('idx_users_role', table_name='users')
    op.drop_index('idx_users_org', table_name='users')
    op.drop_table('users')
    op.drop_table('subscription_features')
    op.drop_index('idx_phone_numbers_org', table_name='phone_numbers')
    op.drop_index('idx_phone_numbers_agent', table_name='phone_numbers')
    op.drop_table('phone_numbers')
    op.drop_index('idx_kd_kb', table_name='knowledge_documents')
    op.drop_table('knowledge_documents')
    op.drop_index('idx_exotel_contacts_virtual_number', table_name='exotel_contacts')
    op.drop_index('idx_exotel_contacts_contact', table_name='exotel_contacts')
    op.drop_table('exotel_contacts')
    op.drop_index('idx_agent_tools_agent', table_name='agent_tools')
    op.drop_table('agent_tools')
    op.drop_index('idx_akb_knowledge_base', table_name='agent_knowledge_bases')
    op.drop_table('agent_knowledge_bases')
    op.drop_index('idx_webhook_endpoints_org', table_name='webhook_endpoints')
    op.drop_table('webhook_endpoints')
    op.drop_index('idx_usage_org_month', table_name='usage_records')
    op.drop_table('usage_records')
    op.drop_index('idx_suppression_org_phone', table_name='suppression_entries')
    op.drop_table('suppression_entries')
    op.drop_index('idx_subscriptions_status_period_end', table_name='subscriptions')
    op.drop_index('idx_subscriptions_plan', table_name='subscriptions')
    op.drop_index('idx_subscriptions_gateway_sub', table_name='subscriptions', postgresql_where=sa.text('gateway_subscription_id IS NOT NULL'))
    op.drop_table('subscriptions')
    op.drop_index('uq_roles_system_name', table_name='roles', postgresql_where=sa.text('organization_id IS NULL'))
    op.drop_index('uq_roles_org_name', table_name='roles', postgresql_where=sa.text('organization_id IS NOT NULL'))
    op.drop_index('idx_roles_org', table_name='roles')
    op.drop_table('roles')
    op.drop_index('idx_platform_audit_logs_user', table_name='platform_audit_logs')
    op.drop_index('idx_platform_audit_logs_target_org', table_name='platform_audit_logs')
    op.drop_index('idx_platform_audit_logs_created', table_name='platform_audit_logs')
    op.drop_table('platform_audit_logs')
    op.drop_index('idx_kb_org', table_name='knowledge_bases')
    op.drop_table('knowledge_bases')
    op.drop_index('idx_contacts_tags', table_name='contacts', postgresql_using='gin', postgresql_ops={'tags': 'jsonb_path_ops'})
    op.drop_index('idx_contacts_org_phone', table_name='contacts', postgresql_where=sa.text('deleted_at IS NULL'))
    op.drop_index('idx_contacts_org', table_name='contacts')
    op.drop_table('contacts')
    op.drop_index('idx_api_keys_prefix', table_name='api_keys', postgresql_where=sa.text('is_active'))
    op.drop_index('idx_api_keys_org', table_name='api_keys')
    op.drop_table('api_keys')
    op.drop_index('idx_agents_org_status', table_name='agents', postgresql_where=sa.text('deleted_at IS NULL'))
    op.drop_index('idx_agents_org', table_name='agents')
    op.drop_table('agents')
    op.drop_table('platform_users')
    op.drop_table('plans')
    op.drop_index('idx_organizations_status', table_name='organizations')
    op.drop_table('organizations')
    op.execute("DROP EXTENSION IF EXISTS vector")

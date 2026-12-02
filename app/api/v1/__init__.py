"""Org panel API (/api/v1) router registry."""

from fastapi import APIRouter, Depends

from app.api.deps import org_rate_limit
from app.api.v1 import (
    agents,
    analytics,
    api_keys,
    auth,
    billing,
    calls,
    campaigns,
    contacts,
    knowledge,
    phone_numbers,
    users,
    webhooks,
)

api_router = APIRouter()

# Public/Tenant Auth (uses auth_rate_limit inside)
api_router.include_router(auth.router)

# Authenticated Org Services (enforce per-org 1000 req/min sliding rate limit)
api_router.include_router(agents.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(knowledge.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(contacts.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(campaigns.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(calls.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(analytics.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(billing.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(api_keys.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(webhooks.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(users.router, dependencies=[Depends(org_rate_limit)])
api_router.include_router(phone_numbers.router, dependencies=[Depends(org_rate_limit)])



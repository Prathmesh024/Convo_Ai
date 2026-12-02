"""Super Admin panel API (/api/platform). Every route here uses the platform JWT."""

from fastapi import APIRouter

from app.api.platform import audit, auth, minute_pack_transactions, minute_packs, org_quota, organizations, plans, subscriptions, system

platform_router = APIRouter()
platform_router.include_router(auth.router)
platform_router.include_router(system.router)
platform_router.include_router(organizations.router)
platform_router.include_router(plans.router)
platform_router.include_router(subscriptions.router)
platform_router.include_router(audit.router)
platform_router.include_router(minute_packs.router)
platform_router.include_router(minute_pack_transactions.router)
platform_router.include_router(org_quota.router)




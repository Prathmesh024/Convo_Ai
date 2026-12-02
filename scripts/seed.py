"""
Seed reference data. Idempotent — safe to run repeatedly.

    python -m scripts.seed                                   # roles + plans
    python -m scripts.seed --admin-email admin@vocai.in --admin-name "Platform Admin"
                                                             # + Super Admin (password prompted)

Creates:
* System roles ADMIN / MANAGER / VIEWER (organization_id = NULL).
* Plans Starter / Growth / Business (sample INR pricing — edit PLANS below or
  manage them later from the Super Admin panel).
* Optionally a Super Admin platform user.
"""

import argparse
import asyncio
import getpass
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

# Ensure project root is on sys.path even when executed as `python scripts/seed.py`
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select

from app.core.ids import new_id
from app.core.security import hash_password
from app.database import task_session
from app.models import Plan, PlatformUser, Role
from app.models.enums import PlatformRole, SystemRole

ALL = ["read", "write", "delete"]
RESOURCES = [
    "agents",
    "calls",
    "campaigns",
    "contacts",
    "knowledge",
    "analytics",
    "webhooks",
    "api_keys",
    "billing",
    "users",
]

SYSTEM_ROLES: dict[str, dict[str, list[str]]] = {
    SystemRole.ADMIN.value: {"*": ["*"]},
    SystemRole.MANAGER.value: {
        **{resource: ALL for resource in ["agents", "calls", "campaigns", "contacts", "knowledge", "webhooks"]},
        "analytics": ["read"],
        "billing": ["read"],
        "api_keys": ["read"],
        "users": ["read"],
    },
    SystemRole.VIEWER.value: {resource: ["read"] for resource in RESOURCES if resource != "api_keys"},
}

PLANS: list[dict[str, Any]] = [
    {
        "name": "Starter",
        "price_monthly": Decimal("4999.00"),
        "price_yearly": Decimal("49990.00"),
        "max_agents": 2,
        "max_calls_per_month": 2000,
        "max_minutes_per_month": 5000,
        "max_contacts": 5000,
        "max_concurrent_calls": 2,
        "features": {"webhooks": True, "api_access": False, "custom_voices": False, "knowledge_bases": 2},
    },
    {
        "name": "Growth",
        "price_monthly": Decimal("14999.00"),
        "price_yearly": Decimal("149990.00"),
        "max_agents": 10,
        "max_calls_per_month": 10000,
        "max_minutes_per_month": 25000,
        "max_contacts": 50000,
        "max_concurrent_calls": 10,
        "features": {"webhooks": True, "api_access": True, "custom_voices": True, "knowledge_bases": 10},
    },
    {
        "name": "Business",
        "price_monthly": Decimal("39999.00"),
        "price_yearly": Decimal("399990.00"),
        "max_agents": -1,
        "max_calls_per_month": 50000,
        "max_minutes_per_month": 100000,
        "max_contacts": -1,
        "max_concurrent_calls": 25,
        "features": {
            "webhooks": True,
            "api_access": True,
            "custom_voices": True,
            "knowledge_bases": -1,
            "priority_support": True,
        },
    },
]


async def seed(admin_email: str | None, admin_name: str | None, admin_password: str | None) -> None:
    async with task_session() as db:
        for name, permissions in SYSTEM_ROLES.items():
            role = (
                await db.execute(select(Role).where(Role.organization_id.is_(None), Role.name == name))
            ).scalar_one_or_none()
            if role is None:
                db.add(Role(id=new_id(), organization_id=None, name=name, permissions=permissions, is_system=True))
                print(f"  + role {name}")
            else:
                role.permissions = permissions
                print(f"  = role {name} (permissions refreshed)")

        for spec in PLANS:
            plan = (await db.execute(select(Plan).where(Plan.name == spec["name"]))).scalar_one_or_none()
            if plan is None:
                db.add(Plan(id=new_id(), is_active=True, **spec))
                print(f"  + plan {spec['name']}")
            else:
                print(f"  = plan {spec['name']} (exists, left unchanged)")

        if admin_email:
            email = admin_email.strip().lower()
            try:
                # Same validator the login API uses, so the account can actually sign in.
                TypeAdapter(EmailStr).validate_python(email)
            except ValidationError:
                sys.exit(f"Invalid email {email!r} (reserved domains like .local/.test are rejected at login).")
            existing = (await db.execute(select(PlatformUser).where(PlatformUser.email == email))).scalar_one_or_none()
            if existing is not None:
                print(f"  = super admin {email} (exists)")
            else:
                password = (
                    admin_password or os.environ.get("SEED_ADMIN_PASSWORD") or getpass.getpass("Super Admin password: ")
                )
                if len(password) < 12:
                    sys.exit("Password must be at least 12 characters.")
                db.add(
                    PlatformUser(
                        id=new_id(),
                        email=email,
                        full_name=admin_name or "Platform Admin",
                        password_hash=await hash_password(password),
                        platform_role=PlatformRole.SUPER_ADMIN,
                        is_active=True,
                    )
                )
                print(f"  + super admin {email}")
        await db.commit()
    print("Seed complete.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Vocai reference data")
    parser.add_argument("--admin-email", help="Create a Super Admin with this email")
    parser.add_argument("--admin-name", default="Platform Admin")
    parser.add_argument("--admin-password", help="Avoid on shared machines; prompted if omitted")
    args = parser.parse_args()
    asyncio.run(seed(args.admin_email, args.admin_name, args.admin_password))


if __name__ == "__main__":
    main()

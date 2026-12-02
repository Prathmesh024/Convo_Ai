"""Service layer for Contacts, Exotel line mappings, CSV import, and DNC suppression."""

import csv
import io
import re
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import CampaignContact, Contact, ExotelContact, SuppressionEntry
from app.models.enums import ContactStatus
from app.schemas.contact import (
    BulkContactItem,
    BulkImportRequest,
    BulkImportResponse,
    ContactCreateRequest,
    ContactUpdateRequest,
    E164_PATTERN,
)

_E164_RE = re.compile(E164_PATTERN)


def normalize_phone_e164(raw: str) -> str | None:
    """Clean and normalize a phone string to E.164 (defaults 10-digit Indian numbers to +91)."""
    cleaned = re.sub(r"[\s\-\(\)\.]+", "", (raw or "").strip())
    if not cleaned:
        return None
    if not cleaned.startswith("+"):
        if len(cleaned) == 10 and cleaned.isdigit() and cleaned[0] in "6789":
            cleaned = f"+91{cleaned}"
        elif len(cleaned) == 12 and cleaned.startswith("91") and cleaned.isdigit():
            cleaned = f"+{cleaned}"
        else:
            cleaned = f"+{cleaned}"
    if _E164_RE.match(cleaned):
        return cleaned
    return None


class ContactService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_contacts(
        self,
        organization_id: str,
        *,
        tag: str | None = None,
        campaign_id: str | None = None,
        search: str | None = None,
        status: ContactStatus | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Contact], int]:
        filters = [Contact.organization_id == organization_id, Contact.deleted_at.is_(None)]
        if status:
            filters.append(Contact.status == status)
        if search:
            filters.append(
                (Contact.name.ilike(f"%{search}%")) | (Contact.phone_number.ilike(f"%{search}%"))
            )
        if tag:
            filters.append(Contact.tags.contains([tag]))
        if campaign_id:
            enrolled_subq = select(CampaignContact.contact_id).where(
                CampaignContact.campaign_id == campaign_id
            )
            filters.append(Contact.id.in_(enrolled_subq))

        count_stmt = select(func.count(Contact.id)).where(*filters)
        total = (await self.db.execute(count_stmt)).scalar_one()

        stmt = (
            select(Contact)
            .options(selectinload(Contact.exotel_lines))
            .where(*filters)
            .order_by(Contact.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all()), total

    async def get_contact(self, organization_id: str, contact_id: str) -> Contact:
        stmt = (
            select(Contact)
            .options(selectinload(Contact.exotel_lines))
            .where(
                Contact.id == contact_id,
                Contact.organization_id == organization_id,
                Contact.deleted_at.is_(None),
            )
        )
        contact = (await self.db.execute(stmt)).scalar_one_or_none()
        if not contact:
            raise NotFoundError("Contact not found")
        return contact

    async def create_contact(self, organization_id: str, data: ContactCreateRequest) -> Contact:
        existing = await self.db.execute(
            select(Contact.id).where(
                Contact.organization_id == organization_id,
                Contact.phone_number == data.phone_number,
                Contact.deleted_at.is_(None),
            )
        )
        if existing.scalar_one_or_none():
            raise ConflictError("A contact with this phone number already exists")

        contact = Contact(
            id=new_id(),
            organization_id=organization_id,
            name=data.name,
            phone_number=data.phone_number,
            email=data.email,
            company=data.company,
            tags=data.tags,
            custom_fields=data.custom_fields,
            source=data.source,
            status=data.status,
        )
        self.db.add(contact)

        if data.exotel_line:
            exotel = ExotelContact(
                id=new_id(),
                contact_id=contact.id,
                virtual_number=data.exotel_line.virtual_number,
                caller_id=data.exotel_line.caller_id,
                call_flow_id=data.exotel_line.call_flow_id,
                circle=data.exotel_line.circle,
                carrier_status=data.exotel_line.carrier_status,
                metadata_=data.exotel_line.metadata_,
            )
            self.db.add(exotel)

        await self.db.commit()
        return await self.get_contact(organization_id, contact.id)

    async def update_contact(self, organization_id: str, contact_id: str, data: ContactUpdateRequest) -> Contact:
        contact = await self.get_contact(organization_id, contact_id)
        update_dict = data.model_dump(exclude_unset=True)
        for key, value in update_dict.items():
            setattr(contact, key, value)
        contact.updated_at = utcnow()
        await self.db.commit()
        return await self.get_contact(organization_id, contact.id)

    async def delete_contact(self, organization_id: str, contact_id: str) -> None:
        contact = await self.get_contact(organization_id, contact_id)
        contact.deleted_at = utcnow()
        contact.status = ContactStatus.ARCHIVED
        await self.db.commit()

    @staticmethod
    def parse_csv_contacts(
        raw_bytes: bytes, default_tags: list[str] | None = None
    ) -> tuple[list[BulkContactItem], list[str]]:
        try:
            text_content = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text_content = raw_bytes.decode("latin-1", errors="ignore")

        reader = csv.DictReader(io.StringIO(text_content))
        if not reader.fieldnames:
            raise AppError("CSV file is empty or missing header row", code="INVALID_CSV")

        items: list[BulkContactItem] = []
        errors: list[str] = []
        known_cols = {"phone_number", "phone", "mobile", "name", "full_name", "email", "company", "tags"}

        for idx, row in enumerate(reader, start=2):
            if len(items) >= 5000:
                errors.append("Row limit of 5000 contacts reached; remaining rows truncated")
                break
            norm_row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k}
            raw_phone = (
                norm_row.get("phone_number")
                or norm_row.get("phone")
                or norm_row.get("mobile")
                or ""
            )
            phone = normalize_phone_e164(raw_phone)
            if not phone:
                errors.append(f"Row {idx}: Invalid phone number '{raw_phone}'")
                continue

            name = norm_row.get("name") or norm_row.get("full_name") or None
            email = norm_row.get("email") or None
            company = norm_row.get("company") or None
            raw_tags = norm_row.get("tags") or ""
            row_tags = [t.strip() for t in re.split(r"[,;|]", raw_tags) if t.strip()]
            if default_tags:
                row_tags = list(set(row_tags + default_tags))

            custom: dict[str, Any] = {
                k: v for k, v in norm_row.items() if k not in known_cols and v != ""
            }

            try:
                items.append(
                    BulkContactItem(
                        phone_number=phone,
                        name=name,
                        email=email,
                        company=company,
                        tags=row_tags,
                        custom_fields=custom or None,
                    )
                )
            except Exception as exc:
                errors.append(f"Row {idx}: {exc}")

        return items, errors

    async def bulk_import(
        self,
        organization_id: str,
        data: BulkImportRequest,
        *,
        initial_errors: list[str] | None = None,
        total_received_override: int | None = None,
    ) -> BulkImportResponse:
        # 1. Fetch DNC list to prevent importing suppressed numbers
        suppressed_stmt = select(SuppressionEntry.phone_number).where(
            SuppressionEntry.organization_id == organization_id
        )
        suppressed_numbers = set((await self.db.execute(suppressed_stmt)).scalars().all())

        imported_count = 0
        updated_count = 0
        skipped_dnc = 0
        errors: list[str] = list(initial_errors or [])

        # 2. Process items
        for item in data.contacts:
            if item.phone_number in suppressed_numbers:
                skipped_dnc += 1
                continue

            existing_stmt = select(Contact).where(
                Contact.organization_id == organization_id,
                Contact.phone_number == item.phone_number,
                Contact.deleted_at.is_(None),
            )
            existing = (await self.db.execute(existing_stmt)).scalar_one_or_none()

            merged_tags = list(set(item.tags + data.default_tags))
            if existing:
                if item.name:
                    existing.name = item.name
                if item.email:
                    existing.email = item.email
                if item.company:
                    existing.company = item.company
                if merged_tags:
                    existing.tags = list(set(existing.tags + merged_tags))
                if item.custom_fields:
                    existing.custom_fields = {**(existing.custom_fields or {}), **item.custom_fields}
                existing.updated_at = utcnow()
                updated_count += 1
            else:
                new_contact = Contact(
                    id=new_id(),
                    organization_id=organization_id,
                    name=item.name,
                    phone_number=item.phone_number,
                    email=item.email,
                    company=item.company,
                    tags=merged_tags,
                    custom_fields=item.custom_fields,
                    source="csv_import",
                    status=ContactStatus.ACTIVE,
                )
                self.db.add(new_contact)
                imported_count += 1

        await self.db.commit()
        return BulkImportResponse(
            total_received=total_received_override if total_received_override is not None else len(data.contacts),
            imported_count=imported_count,
            updated_count=updated_count,
            skipped_dnc_count=skipped_dnc,
            errors=errors,
        )

    # ── Suppression (DNC) ──────────────────────────────────────────────────

    async def list_suppression(
        self, organization_id: str, page: int = 1, page_size: int = 50
    ) -> tuple[list[SuppressionEntry], int]:
        count_stmt = select(func.count(SuppressionEntry.id)).where(
            SuppressionEntry.organization_id == organization_id
        )
        total = (await self.db.execute(count_stmt)).scalar_one()

        stmt = (
            select(SuppressionEntry)
            .where(SuppressionEntry.organization_id == organization_id)
            .order_by(SuppressionEntry.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all()), total

    async def add_suppression(self, organization_id: str, phone_number: str, reason: str | None) -> SuppressionEntry:
        existing = await self.db.execute(
            select(SuppressionEntry).where(
                SuppressionEntry.organization_id == organization_id,
                SuppressionEntry.phone_number == phone_number,
            )
        )
        entry = existing.scalar_one_or_none()
        if entry:
            entry.reason = reason
            await self.db.commit()
            return entry

        entry = SuppressionEntry(
            id=new_id(),
            organization_id=organization_id,
            phone_number=phone_number,
            reason=reason,
        )
        self.db.add(entry)

        # Mark any active contact as DO_NOT_CALL
        contact_stmt = select(Contact).where(
            Contact.organization_id == organization_id,
            Contact.phone_number == phone_number,
            Contact.deleted_at.is_(None),
        )
        contact = (await self.db.execute(contact_stmt)).scalar_one_or_none()
        if contact:
            contact.status = ContactStatus.DO_NOT_CALL

        await self.db.commit()
        return entry

    async def remove_suppression(self, organization_id: str, phone_number: str) -> None:
        await self.db.execute(
            delete(SuppressionEntry).where(
                SuppressionEntry.organization_id == organization_id,
                SuppressionEntry.phone_number == phone_number,
            )
        )
        await self.db.commit()

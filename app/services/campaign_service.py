"""Service layer for Campaigns and outbound dialing orchestration."""

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import Agent, Call, CallAnalysis, Campaign, CampaignContact, Contact, PhoneNumber
from app.models.enums import CampaignContactStatus, CampaignStatus
from app.schemas.campaign import (
    CampaignContactResponse,
    CampaignCreateRequest,
    CampaignFunnel,
    CampaignProgressResponse,
    CampaignUpdateRequest,
    EnrollContactsRequest,
    EnrollContactsResponse,
)


class CampaignService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_campaigns(
        self,
        organization_id: str,
        *,
        status: CampaignStatus | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Campaign], int]:
        filters = [Campaign.organization_id == organization_id]
        if status:
            filters.append(Campaign.status == status)

        count_stmt = select(func.count(Campaign.id)).where(*filters)
        total = (await self.db.execute(count_stmt)).scalar_one()

        stmt = (
            select(Campaign)
            .where(*filters)
            .order_by(Campaign.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all()), total

    async def get_campaign(self, organization_id: str, campaign_id: str) -> Campaign:
        stmt = select(Campaign).where(
            Campaign.id == campaign_id, Campaign.organization_id == organization_id
        )
        campaign = (await self.db.execute(stmt)).scalar_one_or_none()
        if not campaign:
            raise NotFoundError("Campaign not found")
        return campaign

    async def create_campaign(self, organization_id: str, data: CampaignCreateRequest) -> Campaign:
        # Validate agent belongs to org
        agent_stmt = select(Agent.id).where(
            Agent.id == data.agent_id,
            Agent.organization_id == organization_id,
            Agent.deleted_at.is_(None),
        )
        if not (await self.db.execute(agent_stmt)).scalar_one_or_none():
            raise NotFoundError("Agent not found for this organization")

        # Validate phone number belongs to org
        phone_stmt = select(PhoneNumber.id).where(
            PhoneNumber.id == data.phone_number_id,
            PhoneNumber.organization_id == organization_id,
            PhoneNumber.is_active.is_(True),
        )
        if not (await self.db.execute(phone_stmt)).scalar_one_or_none():
            raise NotFoundError("Active phone number not found for this organization")

        campaign = Campaign(
            id=new_id(),
            organization_id=organization_id,
            name=data.name,
            description=data.description,
            agent_id=data.agent_id,
            phone_number_id=data.phone_number_id,
            status=CampaignStatus.DRAFT,
            start_date=data.start_date,
            start_time=data.start_time,
            timezone=data.timezone,
            calling_days=data.calling_days,
            calling_window_start=data.calling_window_start,
            calling_window_end=data.calling_window_end,
            max_concurrency=data.max_concurrency,
            retry_config=data.retry_config,
            total_contacts=0,
            completed_contacts=0,
        )
        self.db.add(campaign)
        await self.db.commit()
        return campaign

    async def update_campaign(
        self, organization_id: str, campaign_id: str, data: CampaignUpdateRequest
    ) -> Campaign:
        campaign = await self.get_campaign(organization_id, campaign_id)
        if campaign.status in (CampaignStatus.COMPLETED, CampaignStatus.CANCELLED):
            raise AppError("Cannot modify a completed or cancelled campaign")

        update_dict = data.model_dump(exclude_unset=True)
        for key, value in update_dict.items():
            setattr(campaign, key, value)
        campaign.updated_at = utcnow()
        await self.db.commit()
        return campaign

    async def delete_campaign(self, organization_id: str, campaign_id: str) -> None:
        campaign = await self.get_campaign(organization_id, campaign_id)
        await self.db.delete(campaign)
        await self.db.commit()

    # ── Enrollment ─────────────────────────────────────────────────────────

    async def enroll_contacts(
        self, organization_id: str, campaign_id: str, data: EnrollContactsRequest
    ) -> EnrollContactsResponse:
        campaign = await self.get_campaign(organization_id, campaign_id)

        target_contact_ids: set[str] = set(data.contact_ids or [])

        # If tags specified, find matching active contacts
        if data.tags:
            for tag in data.tags:
                tag_stmt = select(Contact.id).where(
                    Contact.organization_id == organization_id,
                    Contact.tags.contains([tag]),
                    Contact.deleted_at.is_(None),
                )
                matching = (await self.db.execute(tag_stmt)).scalars().all()
                target_contact_ids.update(matching)

        if not target_contact_ids:
            return EnrollContactsResponse(enrolled_count=0, skipped_count=0, total_contacts=campaign.total_contacts)

        # Check existing enrollments
        existing_stmt = select(CampaignContact.contact_id).where(
            CampaignContact.campaign_id == campaign.id,
            CampaignContact.contact_id.in_(target_contact_ids),
        )
        already_enrolled = set((await self.db.execute(existing_stmt)).scalars().all())

        new_ids = target_contact_ids - already_enrolled
        enrolled_count = 0

        now = utcnow()
        for c_id in new_ids:
            cc = CampaignContact(
                id=new_id(),
                campaign_id=campaign.id,
                contact_id=c_id,
                status=CampaignContactStatus.QUEUED,
                attempt_count=0,
                next_attempt_at=now,
            )
            self.db.add(cc)
            enrolled_count += 1

        campaign.total_contacts += enrolled_count
        campaign.updated_at = now
        await self.db.commit()

        return EnrollContactsResponse(
            enrolled_count=enrolled_count,
            skipped_count=len(already_enrolled),
            total_contacts=campaign.total_contacts,
        )

    # ── Control Actions ────────────────────────────────────────────────────

    async def start_campaign(self, organization_id: str, campaign_id: str) -> Campaign:
        campaign = await self.get_campaign(organization_id, campaign_id)
        if campaign.total_contacts == 0:
            raise AppError("Cannot start a campaign with 0 enrolled contacts")
        if campaign.status in (CampaignStatus.COMPLETED, CampaignStatus.CANCELLED):
            raise AppError("Cannot restart a finalized campaign")

        campaign.status = CampaignStatus.RUNNING
        campaign.updated_at = utcnow()
        await self.db.commit()

        try:
            from app.tasks.campaign_tasks import tick_active_campaigns

            tick_active_campaigns.delay()
        except Exception:
            pass

        return campaign

    async def pause_campaign(self, organization_id: str, campaign_id: str) -> Campaign:
        campaign = await self.get_campaign(organization_id, campaign_id)
        if campaign.status != CampaignStatus.RUNNING:
            raise AppError("Only RUNNING campaigns can be paused")

        campaign.status = CampaignStatus.PAUSED
        campaign.updated_at = utcnow()
        await self.db.commit()
        return campaign

    async def stop_campaign(self, organization_id: str, campaign_id: str) -> Campaign:
        campaign = await self.get_campaign(organization_id, campaign_id)
        campaign.status = CampaignStatus.CANCELLED
        campaign.updated_at = utcnow()
        await self.db.commit()
        return campaign

    # ── Progress & Details ─────────────────────────────────────────────────

    async def list_campaign_contacts(
        self,
        organization_id: str,
        campaign_id: str,
        *,
        status: CampaignContactStatus | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[CampaignContactResponse], int]:
        await self.get_campaign(organization_id, campaign_id)

        filters = [CampaignContact.campaign_id == campaign_id]
        if status:
            filters.append(CampaignContact.status == status)

        count_stmt = select(func.count(CampaignContact.id)).where(*filters)
        total = (await self.db.execute(count_stmt)).scalar_one()

        stmt = (
            select(CampaignContact, Contact.name, Contact.phone_number)
            .join(Contact, Contact.id == CampaignContact.contact_id)
            .where(*filters)
            .order_by(CampaignContact.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await self.db.execute(stmt)).all()

        responses = [
            CampaignContactResponse(
                id=cc.id,
                campaign_id=cc.campaign_id,
                contact_id=cc.contact_id,
                status=cc.status,
                attempt_count=cc.attempt_count,
                next_attempt_at=cc.next_attempt_at,
                call_id=cc.call_id,
                contact_name=c_name,
                contact_phone=c_phone,
                created_at=cc.created_at,
            )
            for cc, c_name, c_phone in rows
        ]
        return responses, total

    async def get_progress(self, organization_id: str, campaign_id: str) -> CampaignProgressResponse:
        campaign = await self.get_campaign(organization_id, campaign_id)

        stmt = (
            select(CampaignContact.status, func.count(CampaignContact.id))
            .where(CampaignContact.campaign_id == campaign_id)
            .group_by(CampaignContact.status)
        )
        counts = dict((await self.db.execute(stmt)).all())

        queued = counts.get(CampaignContactStatus.QUEUED, 0)
        dialing = counts.get(CampaignContactStatus.DIALING, 0) + counts.get(CampaignContactStatus.IN_PROGRESS, 0)
        completed = counts.get(CampaignContactStatus.COMPLETED, 0)
        failed = (
            counts.get(CampaignContactStatus.FAILED, 0)
            + counts.get(CampaignContactStatus.NO_ANSWER, 0)
            + counts.get(CampaignContactStatus.BUSY, 0)
            + counts.get(CampaignContactStatus.DNC_SKIPPED, 0)
        )
        total = campaign.total_contacts
        percentage = round((completed / total) * 100, 1) if total > 0 else 0.0

        # Compute outcome funnel (dialed -> connected -> completed -> payment_agreed -> disputed)
        dialed = max(0, total - queued - counts.get(CampaignContactStatus.DNC_SKIPPED, 0))
        connected = completed + counts.get(CampaignContactStatus.IN_PROGRESS, 0)
        connect_rate = round((connected / dialed) * 100, 1) if dialed > 0 else 0.0

        disp_stmt = (
            select(CallAnalysis.disposition, func.count(CallAnalysis.id))
            .join(Call, Call.id == CallAnalysis.call_id)
            .where(
                Call.campaign_id == campaign_id,
                Call.organization_id == organization_id,
                CallAnalysis.disposition.is_not(None),
            )
            .group_by(CallAnalysis.disposition)
        )
        disp_rows = (await self.db.execute(disp_stmt)).all()
        payment_agreed = 0
        disputed = 0
        for disp_val, cnt in disp_rows:
            d_lower = str(disp_val).lower()
            if any(k in d_lower for k in ("agree", "paid", "payment", "qualified", "interested")):
                payment_agreed += int(cnt)
            elif any(k in d_lower for k in ("disput", "escalat", "angry", "complain")):
                disputed += int(cnt)

        return CampaignProgressResponse(
            campaign_id=campaign.id,
            status=campaign.status,
            total_contacts=total,
            completed_contacts=completed,
            queued_contacts=queued,
            dialing_contacts=dialing,
            failed_contacts=failed,
            progress_percentage=percentage,
            connect_rate=connect_rate,
            funnel=CampaignFunnel(
                dialed=dialed,
                connected=connected,
                completed=completed,
                payment_agreed=payment_agreed,
                disputed=disputed,
            ),
        )


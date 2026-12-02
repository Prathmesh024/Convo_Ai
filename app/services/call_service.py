"""Service layer for Calls, Transcripts, Analysis, and Analytics reporting."""

import csv
import io
import json
from datetime import datetime, timedelta
from urllib.parse import urlparse

from redis.asyncio import Redis
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.config import settings
from app.core.exceptions import AppError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import (
    Agent,
    Call,
    CallAnalysis,
    CallTranscript,
    Campaign,
    Contact,
    PhoneNumber,
    Subscription,
    SuppressionEntry,
)
from app.models.enums import AgentStatus, CallDirection, CallStatus, CampaignStatus, Sentiment
from app.schemas.analytics import (
    AgentAnalyticsResponse,
    AgentPerformanceItem,
    CallVolumePoint,
    CallVolumeResponse,
    DashboardOverviewResponse,
    DispositionCount,
    SentimentAndDispositionResponse,
)
from app.schemas.call import (
    CallAnalysisResponse,
    CallDetailResponse,
    CallResponse,
    CallTranscriptResponse,
    LiveCallItem,
    LiveCallsResponse,
    OutboundCallRequest,
)


class CallService:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _build_call_filters(
        self,
        organization_id: str,
        *,
        agent_id: str | None = None,
        campaign_id: str | None = None,
        status: CallStatus | None = None,
        direction: CallDirection | None = None,
        sentiment: Sentiment | None = None,
        disposition: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> list:
        filters = [Call.organization_id == organization_id]
        if agent_id:
            filters.append(Call.agent_id == agent_id)
        if campaign_id:
            filters.append(Call.campaign_id == campaign_id)
        if status:
            filters.append(Call.status == status)
        if direction:
            filters.append(Call.direction == direction)
        if sentiment:
            filters.append(CallAnalysis.sentiment == sentiment)
        if disposition:
            filters.append(CallAnalysis.disposition.ilike(f"%{disposition}%"))
        if date_from:
            filters.append(Call.created_at >= date_from)
        if date_to:
            filters.append(Call.created_at <= date_to)
        return filters

    async def list_calls(
        self,
        organization_id: str,
        *,
        agent_id: str | None = None,
        campaign_id: str | None = None,
        status: CallStatus | None = None,
        direction: CallDirection | None = None,
        sentiment: Sentiment | None = None,
        disposition: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[CallDetailResponse], int]:
        filters = self._build_call_filters(
            organization_id,
            agent_id=agent_id,
            campaign_id=campaign_id,
            status=status,
            direction=direction,
            sentiment=sentiment,
            disposition=disposition,
            date_from=date_from,
            date_to=date_to,
        )

        count_stmt = (
            select(func.count(Call.id))
            .outerjoin(CallAnalysis, CallAnalysis.call_id == Call.id)
            .where(*filters)
        )
        total = (await self.db.execute(count_stmt)).scalar_one()

        stmt = (
            select(Call)
            .options(
                selectinload(Call.agent),
                selectinload(Call.contact),
                selectinload(Call.transcript),
                selectinload(Call.analysis),
            )
            .outerjoin(CallAnalysis, CallAnalysis.call_id == Call.id)
            .where(*filters)
            .order_by(Call.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        calls = (await self.db.execute(stmt)).scalars().all()

        results = []
        for c in calls:
            tr = (
                CallTranscriptResponse(raw_transcript=c.transcript.raw_transcript, turns=c.transcript.turns)
                if c.transcript
                else None
            )
            an = (
                CallAnalysisResponse(
                    summary=c.analysis.summary,
                    sentiment=c.analysis.sentiment,
                    disposition=c.analysis.disposition,
                    extracted_data=c.analysis.extracted_data,
                    next_action=c.analysis.next_action,
                    created_at=c.analysis.created_at,
                )
                if c.analysis
                else None
            )
            results.append(
                CallDetailResponse(
                    id=c.id,
                    organization_id=c.organization_id,
                    agent_id=c.agent_id,
                    contact_id=c.contact_id,
                    campaign_id=c.campaign_id,
                    phone_number_id=c.phone_number_id,
                    direction=c.direction,
                    status=c.status,
                    from_number=c.from_number,
                    to_number=c.to_number,
                    telephony_call_sid=c.telephony_call_sid,
                    started_at=c.started_at,
                    ended_at=c.ended_at,
                    duration_sec=c.duration_sec,
                    recording_url=c.recording_url,
                    end_reason=c.end_reason,
                    created_at=c.created_at,
                    agent_name=c.agent.name if c.agent else None,
                    contact_name=c.contact.name if c.contact else None,
                    transcript=tr,
                    analysis=an,
                )
            )
        return results, total

    async def export_calls_csv(
        self,
        organization_id: str,
        *,
        agent_id: str | None = None,
        campaign_id: str | None = None,
        status: CallStatus | None = None,
        direction: CallDirection | None = None,
        sentiment: Sentiment | None = None,
        disposition: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        max_rows: int = 5000,
    ) -> str:
        filters = self._build_call_filters(
            organization_id,
            agent_id=agent_id,
            campaign_id=campaign_id,
            status=status,
            direction=direction,
            sentiment=sentiment,
            disposition=disposition,
            date_from=date_from,
            date_to=date_to,
        )
        stmt = (
            select(Call)
            .options(
                selectinload(Call.agent),
                selectinload(Call.contact),
                selectinload(Call.analysis),
            )
            .outerjoin(CallAnalysis, CallAnalysis.call_id == Call.id)
            .where(*filters)
            .order_by(Call.created_at.desc())
            .limit(max_rows)
        )
        calls = (await self.db.execute(stmt)).scalars().all()

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "call_id",
            "created_at",
            "direction",
            "from_number",
            "to_number",
            "contact_name",
            "agent_name",
            "status",
            "duration_sec",
            "sentiment",
            "disposition",
            "summary",
        ])
        for c in calls:
            writer.writerow([
                c.id,
                c.created_at.isoformat() if c.created_at else "",
                c.direction.value if hasattr(c.direction, "value") else str(c.direction),
                c.from_number,
                c.to_number,
                c.contact.name if c.contact and c.contact.name else "",
                c.agent.name if c.agent else "",
                c.status.value if hasattr(c.status, "value") else str(c.status),
                c.duration_sec if c.duration_sec is not None else "",
                c.analysis.sentiment.value if c.analysis and c.analysis.sentiment else "",
                c.analysis.disposition if c.analysis and c.analysis.disposition else "",
                c.analysis.summary if c.analysis and c.analysis.summary else "",
            ])
        return buf.getvalue()

    async def get_live_calls(self, organization_id: str, redis: Redis) -> LiveCallsResponse:
        now = utcnow()
        live_items_by_id: dict[str, LiveCallItem] = {}

        # 1. Read real-time active call state from Redis hash org:{org_id}:live_calls
        redis_hash_key = f"org:{organization_id}:live_calls"
        try:
            raw_entries = await redis.hgetall(redis_hash_key)
        except Exception:
            raw_entries = {}

        for call_id_raw, payload_raw in (raw_entries or {}).items():
            try:
                key_str = call_id_raw.decode() if isinstance(call_id_raw, bytes) else str(call_id_raw)
                val_str = payload_raw.decode() if isinstance(payload_raw, bytes) else str(payload_raw)
                data = json.loads(val_str)
                started_at = (
                    datetime.fromisoformat(data["started_at"])
                    if data.get("started_at")
                    else None
                )
                dur = int(data.get("duration_sec") or 0)
                if started_at and dur == 0:
                    dur = max(0, int((now - started_at).total_seconds()))
                live_items_by_id[key_str] = LiveCallItem(
                    id=key_str,
                    agent_id=data.get("agent_id", ""),
                    agent_name=data.get("agent_name"),
                    campaign_id=data.get("campaign_id"),
                    campaign_name=data.get("campaign_name"),
                    contact_id=data.get("contact_id"),
                    contact_name=data.get("contact_name"),
                    direction=CallDirection(data.get("direction", CallDirection.OUTBOUND.value)),
                    status=CallStatus(data.get("status", CallStatus.IN_PROGRESS.value)),
                    from_number=data.get("from_number", ""),
                    to_number=data.get("to_number", ""),
                    started_at=started_at,
                    duration_sec=dur,
                )
            except Exception:
                continue

        # 2. Also query active calls in PostgreSQL (DIALING, RINGING, IN_PROGRESS)
        active_statuses = [CallStatus.DIALING, CallStatus.RINGING, CallStatus.IN_PROGRESS]
        stmt = (
            select(Call)
            .options(
                selectinload(Call.agent),
                selectinload(Call.contact),
                selectinload(Call.campaign),
            )
            .where(
                Call.organization_id == organization_id,
                Call.status.in_(active_statuses),
            )
            .order_by(Call.created_at.desc())
            .limit(100)
        )
        db_calls = (await self.db.execute(stmt)).scalars().all()
        for c in db_calls:
            if c.id not in live_items_by_id:
                dur = c.duration_sec or 0
                if c.started_at and dur == 0:
                    dur = max(0, int((now - c.started_at).total_seconds()))
                live_items_by_id[c.id] = LiveCallItem(
                    id=c.id,
                    agent_id=c.agent_id,
                    agent_name=c.agent.name if c.agent else None,
                    campaign_id=c.campaign_id,
                    campaign_name=c.campaign.name if c.campaign else None,
                    contact_id=c.contact_id,
                    contact_name=c.contact.name if c.contact else None,
                    direction=c.direction,
                    status=c.status,
                    from_number=c.from_number,
                    to_number=c.to_number,
                    started_at=c.started_at,
                    duration_sec=dur,
                )

        # 3. Read concurrency counter & plan max_concurrent_calls
        try:
            raw_concurrent = await redis.get(f"concurrent_calls:{organization_id}")
            redis_concurrent = max(0, int(raw_concurrent)) if raw_concurrent is not None else 0
        except Exception:
            redis_concurrent = 0

        sub_stmt = (
            select(Subscription)
            .options(joinedload(Subscription.plan))
            .where(Subscription.organization_id == organization_id)
        )
        sub = (await self.db.execute(sub_stmt)).scalar_one_or_none()
        max_concurrent = sub.plan.max_concurrent_calls if (sub and sub.plan) else 5

        items = list(live_items_by_id.values())
        active_count = max(len(items), redis_concurrent)
        return LiveCallsResponse(
            items=items,
            active_count=active_count,
            max_concurrent_calls=max_concurrent,
        )

    async def get_recording_signed_url(self, organization_id: str, call_id: str) -> str:
        stmt = select(Call).where(Call.id == call_id, Call.organization_id == organization_id)
        call = (await self.db.execute(stmt)).scalar_one_or_none()
        if not call:
            raise NotFoundError("Call record not found")
        if not call.recording_url:
            raise NotFoundError("No recording available for this call", code="RECORDING_NOT_FOUND")

        raw_url = call.recording_url.strip()

        # Parse s3://bucket/key or extract S3 key if hosted on our configured S3 bucket
        bucket: str | None = None
        s3_key: str | None = None
        if raw_url.startswith("s3://"):
            parsed = urlparse(raw_url)
            bucket = parsed.netloc or settings.AWS_S3_BUCKET
            s3_key = parsed.path.lstrip("/")
        elif f"{settings.AWS_S3_BUCKET}.s3" in raw_url:
            parsed = urlparse(raw_url)
            bucket = settings.AWS_S3_BUCKET
            s3_key = parsed.path.lstrip("/")

        if bucket and s3_key:
            try:
                import boto3  # type: ignore[import-not-found]

                client_kwargs: dict = {"region_name": settings.AWS_REGION}
                if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
                    client_kwargs["aws_access_key_id"] = settings.AWS_ACCESS_KEY_ID
                    client_kwargs["aws_secret_access_key"] = settings.AWS_SECRET_ACCESS_KEY.get_secret_value()
                s3_client = boto3.client("s3", **client_kwargs)
                return s3_client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": bucket, "Key": s3_key},
                    ExpiresIn=settings.S3_PRESIGNED_URL_EXPIRE_SECONDS,
                )
            except Exception:
                # Fallback to direct URL if local dev has no AWS credentials or boto3
                if raw_url.startswith("http"):
                    return raw_url
                return f"https://{bucket}.s3.{settings.AWS_REGION}.amazonaws.com/{s3_key}"

        return raw_url

    async def get_call(self, organization_id: str, call_id: str) -> CallDetailResponse:
        stmt = (
            select(Call)
            .options(
                selectinload(Call.agent),
                selectinload(Call.contact),
                selectinload(Call.transcript),
                selectinload(Call.analysis),
            )
            .where(Call.id == call_id, Call.organization_id == organization_id)
        )
        c = (await self.db.execute(stmt)).scalar_one_or_none()
        if not c:
            raise NotFoundError("Call record not found")

        tr = (
            CallTranscriptResponse(raw_transcript=c.transcript.raw_transcript, turns=c.transcript.turns)
            if c.transcript
            else None
        )
        an = (
            CallAnalysisResponse(
                summary=c.analysis.summary,
                sentiment=c.analysis.sentiment,
                disposition=c.analysis.disposition,
                extracted_data=c.analysis.extracted_data,
                next_action=c.analysis.next_action,
                created_at=c.analysis.created_at,
            )
            if c.analysis
            else None
        )
        return CallDetailResponse(
            id=c.id,
            organization_id=c.organization_id,
            agent_id=c.agent_id,
            contact_id=c.contact_id,
            campaign_id=c.campaign_id,
            phone_number_id=c.phone_number_id,
            direction=c.direction,
            status=c.status,
            from_number=c.from_number,
            to_number=c.to_number,
            telephony_call_sid=c.telephony_call_sid,
            started_at=c.started_at,
            ended_at=c.ended_at,
            duration_sec=c.duration_sec,
            recording_url=c.recording_url,
            end_reason=c.end_reason,
            created_at=c.created_at,
            agent_name=c.agent.name if c.agent else None,
            contact_name=c.contact.name if c.contact else None,
            transcript=tr,
            analysis=an,
        )

    async def initiate_outbound_call(
        self, organization_id: str, data: OutboundCallRequest
    ) -> CallDetailResponse:
        # 1. Validate agent
        agent_stmt = select(Agent).where(
            Agent.id == data.agent_id,
            Agent.organization_id == organization_id,
            Agent.deleted_at.is_(None),
        )
        agent = (await self.db.execute(agent_stmt)).scalar_one_or_none()
        if not agent:
            raise NotFoundError("Agent not found")

        # 2. Check DNC suppression list
        dnc_stmt = select(SuppressionEntry.id).where(
            SuppressionEntry.organization_id == organization_id,
            SuppressionEntry.phone_number == data.to_number,
        )
        if (await self.db.execute(dnc_stmt)).scalar_one_or_none():
            raise AppError(f"Phone number {data.to_number} is on the Do-Not-Call (DNC) list", code="PHONE_SUPPRESSED")

        # 3. Resolve caller ID phone number
        if data.phone_number_id:
            phone_stmt = select(PhoneNumber).where(
                PhoneNumber.id == data.phone_number_id,
                PhoneNumber.organization_id == organization_id,
                PhoneNumber.is_active.is_(True),
            )
        else:
            phone_stmt = (
                select(PhoneNumber)
                .where(PhoneNumber.organization_id == organization_id, PhoneNumber.is_active.is_(True))
                .limit(1)
            )
        phone = (await self.db.execute(phone_stmt)).scalar_one_or_none()
        if not phone:
            raise NotFoundError("No active caller ID phone number available for this organization")

        # 4. Create Call record in QUEUED state
        call = Call(
            id=new_id(),
            organization_id=organization_id,
            agent_id=agent.id,
            contact_id=data.contact_id,
            phone_number_id=phone.id,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.QUEUED,
            from_number=phone.number,
            to_number=data.to_number,
        )
        self.db.add(call)
        await self.db.commit()

        # 5. Dispatch outbound call through the phone number's telephony adapter if configured
        try:
            from app.telephony import dial_outbound_call, get_telephony_provider

            adapter = get_telephony_provider(phone.provider)
            if adapter.is_configured():
                sid = await dial_outbound_call(
                    phone.provider,
                    call_id=call.id,
                    to_number=data.to_number,
                    from_number=phone.number,
                    record=bool(agent.call_recording_enabled),
                    contact_id=data.contact_id,
                    db=self.db,
                )
                call.status = CallStatus.DIALING
                call.telephony_call_sid = sid
                call.started_at = utcnow()
                await self.db.commit()
        except Exception as exc:
            call.status = CallStatus.FAILED
            call.ended_at = utcnow()
            call.end_reason = str(exc)[:100]
            await self.db.commit()
            raise

        return await self.get_call(organization_id, call.id)

    # ── Analytics ──────────────────────────────────────────────────────────

    async def get_dashboard_overview(self, organization_id: str) -> DashboardOverviewResponse:
        now = utcnow()
        start_of_today = datetime(now.year, now.month, now.day)

        # 1. Total calls & duration today
        today_calls_stmt = select(
            func.count(Call.id),
            func.coalesce(func.sum(Call.duration_sec), 0),
        ).where(Call.organization_id == organization_id, Call.created_at >= start_of_today)
        total_calls_today, total_sec_today = (await self.db.execute(today_calls_stmt)).first()

        # 2. Active agents count
        active_agents_stmt = select(func.count(Agent.id)).where(
            Agent.organization_id == organization_id,
            Agent.status == AgentStatus.ACTIVE,
            Agent.deleted_at.is_(None),
        )
        active_agents = (await self.db.execute(active_agents_stmt)).scalar_one()

        # 3. Running campaigns count
        running_camp_stmt = select(func.count(Campaign.id)).where(
            Campaign.organization_id == organization_id,
            Campaign.status == CampaignStatus.RUNNING,
        )
        running_campaigns = (await self.db.execute(running_camp_stmt)).scalar_one()

        # 4. Success rate (COMPLETED vs FAILED/NO_ANSWER/BUSY)
        completed_stmt = select(func.count(Call.id)).where(
            Call.organization_id == organization_id, Call.status == CallStatus.COMPLETED
        )
        completed_count = (await self.db.execute(completed_stmt)).scalar_one()
        all_calls_stmt = select(func.count(Call.id)).where(Call.organization_id == organization_id)
        all_calls_count = (await self.db.execute(all_calls_stmt)).scalar_one()

        success_rate = round((completed_count / all_calls_count) * 100, 1) if all_calls_count > 0 else 0.0

        # 5. Sentiment breakdown
        sentiment_stmt = (
            select(CallAnalysis.sentiment, func.count(CallAnalysis.id))
            .join(Call, Call.id == CallAnalysis.call_id)
            .where(Call.organization_id == organization_id)
            .group_by(CallAnalysis.sentiment)
        )
        sentiments = dict((await self.db.execute(sentiment_stmt)).all())
        sentiment_breakdown = {
            "POSITIVE": sentiments.get(Sentiment.POSITIVE, 0),
            "NEUTRAL": sentiments.get(Sentiment.NEUTRAL, 0),
            "NEGATIVE": sentiments.get(Sentiment.NEGATIVE, 0),
        }

        # 6. Recent 10 calls
        recent_stmt = (
            select(Call)
            .where(Call.organization_id == organization_id)
            .order_by(Call.created_at.desc())
            .limit(10)
        )
        recent_calls = (await self.db.execute(recent_stmt)).scalars().all()

        return DashboardOverviewResponse(
            total_calls_today=total_calls_today,
            total_minutes_today=round(total_sec_today / 60, 1),
            active_agents=active_agents,
            running_campaigns=running_campaigns,
            call_success_rate=success_rate,
            sentiment_breakdown=sentiment_breakdown,
            recent_calls=[CallResponse.model_validate(c) for c in recent_calls],
        )

    async def get_call_volume_chart(self, organization_id: str, days: int = 7) -> CallVolumeResponse:
        now = utcnow()
        start_date = now - timedelta(days=days)

        stmt = (
            select(
                func.date(Call.created_at).label("call_date"),
                Call.direction,
                func.count(Call.id).label("call_count"),
                func.coalesce(func.sum(Call.duration_sec), 0).label("total_sec"),
            )
            .where(Call.organization_id == organization_id, Call.created_at >= start_date)
            .group_by(func.date(Call.created_at), Call.direction)
            .order_by(func.date(Call.created_at).asc())
        )
        rows = (await self.db.execute(stmt)).all()

        data_by_date: dict[str, dict[str, float]] = {}
        for r in rows:
            d_str = str(r.call_date)
            if d_str not in data_by_date:
                data_by_date[d_str] = {"inbound": 0, "outbound": 0, "sec": 0.0}
            if r.direction == CallDirection.INBOUND:
                data_by_date[d_str]["inbound"] += r.call_count
            else:
                data_by_date[d_str]["outbound"] += r.call_count
            data_by_date[d_str]["sec"] += float(r.total_sec)

        points = [
            CallVolumePoint(
                date=k,
                inbound_calls=int(v["inbound"]),
                outbound_calls=int(v["outbound"]),
                total_duration_minutes=round(v["sec"] / 60, 1),
            )
            for k, v in sorted(data_by_date.items())
        ]
        return CallVolumeResponse(points=points)

    async def get_sentiment_and_disposition(
        self, organization_id: str, days: int = 30
    ) -> SentimentAndDispositionResponse:
        now = utcnow()
        start_date = now - timedelta(days=days)

        # 1. Sentiment counts
        sentiment_stmt = (
            select(CallAnalysis.sentiment, func.count(CallAnalysis.id))
            .join(Call, Call.id == CallAnalysis.call_id)
            .where(
                Call.organization_id == organization_id,
                Call.created_at >= start_date,
            )
            .group_by(CallAnalysis.sentiment)
        )
        sentiments = dict((await self.db.execute(sentiment_stmt)).all())
        sentiment_breakdown = {
            "POSITIVE": int(sentiments.get(Sentiment.POSITIVE, 0)),
            "NEUTRAL": int(sentiments.get(Sentiment.NEUTRAL, 0)),
            "NEGATIVE": int(sentiments.get(Sentiment.NEGATIVE, 0)),
        }
        total_analyzed = sum(sentiment_breakdown.values())

        # 2. Disposition breakdown
        disp_stmt = (
            select(CallAnalysis.disposition, func.count(CallAnalysis.id).label("cnt"))
            .join(Call, Call.id == CallAnalysis.call_id)
            .where(
                Call.organization_id == organization_id,
                Call.created_at >= start_date,
                CallAnalysis.disposition.is_not(None),
            )
            .group_by(CallAnalysis.disposition)
            .order_by(func.count(CallAnalysis.id).desc())
        )
        disp_rows = (await self.db.execute(disp_stmt)).all()
        total_disp = sum(int(r.cnt) for r in disp_rows)

        dispositions = [
            DispositionCount(
                disposition=str(r.disposition),
                count=int(r.cnt),
                percentage=round((int(r.cnt) / total_disp) * 100, 1) if total_disp > 0 else 0.0,
            )
            for r in disp_rows
        ]

        return SentimentAndDispositionResponse(
            total_analyzed=max(total_analyzed, total_disp),
            sentiment_breakdown=sentiment_breakdown,
            disposition_breakdown=dispositions,
        )

    async def get_agent_analytics(self, organization_id: str, days: int = 30) -> AgentAnalyticsResponse:
        now = utcnow()
        start_date = now - timedelta(days=days)

        # Fetch all non-deleted agents for the org
        agents_stmt = (
            select(Agent)
            .where(Agent.organization_id == organization_id, Agent.deleted_at.is_(None))
            .order_by(Agent.created_at.desc())
        )
        agents = (await self.db.execute(agents_stmt)).scalars().all()
        if not agents:
            return AgentAnalyticsResponse(items=[])

        connected_statuses = [CallStatus.IN_PROGRESS, CallStatus.COMPLETED, CallStatus.TRANSFERRED]

        stats_stmt = (
            select(
                Call.agent_id,
                func.count(Call.id).label("total_calls"),
                func.coalesce(
                    func.sum(case((Call.status.in_(connected_statuses), 1), else_=0)), 0
                ).label("connected_calls"),
                func.coalesce(
                    func.sum(case((Call.status == CallStatus.COMPLETED, 1), else_=0)), 0
                ).label("completed_calls"),
                func.coalesce(func.avg(Call.duration_sec), 0.0).label("avg_duration"),
                func.coalesce(
                    func.sum(case((CallAnalysis.sentiment == Sentiment.POSITIVE, 1), else_=0)), 0
                ).label("positive_calls"),
                func.count(CallAnalysis.id).label("analyzed_calls"),
            )
            .outerjoin(CallAnalysis, CallAnalysis.call_id == Call.id)
            .where(
                Call.organization_id == organization_id,
                Call.created_at >= start_date,
            )
            .group_by(Call.agent_id)
        )
        rows = (await self.db.execute(stats_stmt)).all()
        stats_by_agent = {r.agent_id: r for r in rows}

        items: list[AgentPerformanceItem] = []
        for ag in agents:
            st = stats_by_agent.get(ag.id)
            total = int(st.total_calls) if st else 0
            connected = int(st.connected_calls) if st else 0
            completed = int(st.completed_calls) if st else 0
            avg_dur = round(float(st.avg_duration or 0.0), 1) if st else 0.0
            pos_calls = int(st.positive_calls) if st else 0
            analyzed = int(st.analyzed_calls) if st else 0

            connect_rate = round((connected / total) * 100, 1) if total > 0 else 0.0
            success_rate = round((completed / total) * 100, 1) if total > 0 else 0.0
            pos_rate = round((pos_calls / analyzed) * 100, 1) if analyzed > 0 else 0.0

            items.append(
                AgentPerformanceItem(
                    agent_id=ag.id,
                    agent_name=ag.name,
                    purpose=ag.purpose,
                    status=ag.status.value if hasattr(ag.status, "value") else str(ag.status),
                    total_calls=total,
                    connected_calls=connected,
                    completed_calls=completed,
                    connect_rate=connect_rate,
                    success_rate=success_rate,
                    avg_duration_sec=avg_dur,
                    positive_sentiment_rate=pos_rate,
                )
            )

        items.sort(key=lambda x: x.total_calls, reverse=True)
        return AgentAnalyticsResponse(items=items)

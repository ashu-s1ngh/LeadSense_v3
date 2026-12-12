from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Actor, require_write_access
from app.db.models import Lead, OutreachLog, ScanRun, TeamMember
from app.db.session import get_db
from app.schemas.lead import (
    OutreachCreate,
    OutreachResponse,
    OutreachUpdate,
    ScanRunResponse,
    TeamMemberCreate,
    TeamMemberResponse,
)

router = APIRouter(tags=["Agency"])

DAILY_SEND_CAP = 25
SENT_STATUSES = ("sent", "replied", "positive_reply")


@router.get("/runs/recent", response_model=list[ScanRunResponse])
async def get_recent_runs(
    limit: int = Query(10, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(ScanRun).order_by(ScanRun.started_at.desc(), ScanRun.id.desc()).limit(limit)
    result = await db.execute(stmt)
    return result.scalars().all()


@router.get("/team", response_model=list[TeamMemberResponse])
async def list_team_members(db: AsyncSession = Depends(get_db)):
    members = (await db.execute(select(TeamMember).order_by(TeamMember.id.asc()))).scalars().all()
    leads = (await db.execute(select(Lead).where(Lead.assigned_to_id.is_not(None)))).scalars().all()

    by_member: dict[int, list[Lead]] = {}
    for lead in leads:
        if lead.assigned_to_id is not None:
            by_member.setdefault(lead.assigned_to_id, []).append(lead)

    response: list[TeamMemberResponse] = []
    for member in members:
        assigned = by_member.get(member.id, [])
        response.append(
            TeamMemberResponse(
                id=member.id,
                name=member.name,
                role=member.role,
                specialty=member.specialty,
                initials=member.initials,
                avatar_color=member.avatar_color,
                is_active=member.is_active,
                assigned_count=len(assigned),
                contacted_count=sum(1 for l in assigned if l.status in {"contacted", "replied", "booked", "proposal", "won"}),
                proposal_count=sum(1 for l in assigned if l.status == "proposal"),
                won_count=sum(1 for l in assigned if l.status == "won"),
                pipeline_value=sum(l.estimated_value or 0 for l in assigned if l.status not in {"lost", "archived"}),
            )
        )
    return response


@router.post("/team", response_model=TeamMemberResponse)
async def create_team_member(
    payload: TeamMemberCreate,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    member = TeamMember(**payload.model_dump())
    db.add(member)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A team member with this name already exists.") from None
    await db.refresh(member)
    return TeamMemberResponse(
        id=member.id,
        name=member.name,
        role=member.role,
        specialty=member.specialty,
        initials=member.initials,
        avatar_color=member.avatar_color,
        is_active=member.is_active,
    )


@router.get("/outreach/due", response_model=list[OutreachResponse])
async def get_due_outreach(
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(OutreachLog)
        .where(OutreachLog.status == "draft")
        .order_by(OutreachLog.step_number.asc(), OutreachLog.created_at.asc(), OutreachLog.id.asc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    return result.scalars().all()


@router.post("/leads/{lead_id}/outreach", response_model=OutreachResponse)
async def create_lead_outreach(
    lead_id: int,
    payload: OutreachCreate,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")

    member_id = payload.member_id if payload.member_id is not None else lead.assigned_to_id
    if member_id is not None:
        member = (await db.execute(select(TeamMember).where(TeamMember.id == member_id))).scalar_one_or_none()
        if member is None:
            raise HTTPException(status_code=404, detail="Team member not found")

    target_name = lead.author or lead.title[:40]
    subject = payload.subject or f"quick note on {target_name}"[:255]
    body = payload.body or f"hey {target_name}, saw \"{lead.title}\" and wanted to reach out."

    log = OutreachLog(
        lead_id=lead.id,
        member_id=member_id,
        step_number=payload.step_number,
        channel=payload.channel,
        subject=subject,
        body=body,
        status="draft",
    )
    db.add(log)
    await db.commit()
    await db.refresh(log)
    return log


@router.patch("/outreach/{outreach_id}", response_model=OutreachResponse)
async def update_outreach(
    outreach_id: int,
    payload: OutreachUpdate,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    log = (await db.execute(select(OutreachLog).where(OutreachLog.id == outreach_id))).scalar_one_or_none()
    if log is None:
        raise HTTPException(status_code=404, detail="Outreach entry not found")

    lead = (await db.execute(select(Lead).where(Lead.id == log.lead_id))).scalar_one_or_none()
    now = datetime.now(timezone.utc)

    if payload.status == "sent" and log.status != "sent":
        member_id = log.member_id or (lead.assigned_to_id if lead else None)
        if member_id is not None:
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            sent_today = (
                await db.execute(
                    select(func.count(OutreachLog.id)).where(
                        OutreachLog.member_id == member_id,
                        OutreachLog.status.in_(SENT_STATUSES),
                        OutreachLog.sent_at >= day_start,
                    )
                )
            ).scalar_one()
            if sent_today >= DAILY_SEND_CAP:
                raise HTTPException(status_code=429, detail=f"Daily send cap ({DAILY_SEND_CAP}/day) reached for this team member.")
        log.sent_at = now
        if lead is not None and lead.status in {"new", "qualified"}:
            lead.status = "contacted"

    elif payload.status in {"replied", "positive_reply"}:
        log.replied_at = now
        if log.sent_at is None:
            log.sent_at = now
        if lead is not None and lead.status not in {"booked", "proposal", "won"}:
            lead.status = "replied"

    updates = payload.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(log, field, value)

    await db.commit()
    await db.refresh(log)
    return log
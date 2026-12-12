from datetime import datetime, timezone
import logging
import math

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import Actor, require_write_access
from app.core.config import settings
from app.db.models import Lead, RadarConfig, ScanRun
from app.db.session import get_db
from app.schemas.lead import (
    LeadResponse,
    LeadUpdate,
    ManualLeadCreate,
    RadarConfigResponse,
    RadarConfigUpdate,
)
from app.services.export import leads_to_csv
from app.services.github import KEYWORD_PATTERN, GitHubProvider, RateLimitError, TokenRefusedError
from app.services.leads import build_lead, save_new_leads
from app.services.limits import Cooldown, RateLimiter
from app.services.providers import (
    ProviderError as SourceProviderError,
    RateLimitError as SourceRateLimitError,
    TokenRefusedError as SourceTokenRefusedError,
    get_provider,
    list_sources,
)
from app.services.radar import apply_radar_scoring, build_radar_search_keyword, build_radar_search_keywords
from app.services.scorer import ProgressionEngine
from app.services.enrichment import research_lead_website

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/leads", tags=["Leads"])

sync_cooldown = Cooldown(settings.SYNC_COOLDOWN_SECONDS)
source_cooldowns = {src: Cooldown(settings.SYNC_COOLDOWN_SECONDS) for src in ("show_hn", "product_hunt", "vc_funding", "reddit", "youtube", "rss", "greenhouse")}
SYNC_TOO_SOON = "Sync was started a moment ago. Try again shortly."
SYNC_RATE_LIMITED = "GitHub rate limit reached. Try again later."
SOURCE_PATTERN = r"^[a-z_]{2,20}$"

MANUAL_LEAD_RATE_WINDOW_SECONDS = 60
manual_lead_rate_limiter = RateLimiter(settings.MANUAL_LEADS_PER_MINUTE, MANUAL_LEAD_RATE_WINDOW_SECONDS)
MANUAL_LEAD_RATE_LIMITED = "Manual lead creation limit reached. Try again later."

DEFAULT_LIMIT = 100
MIN_LIMIT = 1
MAX_LIMIT = 500
MIN_OFFSET = 0
MAX_OFFSET = 1_000_000


async def _get_or_create_radar(db: AsyncSession) -> RadarConfig:
    config = (await db.execute(select(RadarConfig).order_by(RadarConfig.id.asc()).limit(1))).scalar_one_or_none()
    if config is None:
        config = RadarConfig()
        db.add(config)
        await db.commit()
        await db.refresh(config)
    return config

async def _record_scan_run(
    db: AsyncSession,
    *,
    source: str,
    keyword: str,
    status: str,
    started_at: datetime,
    fetched_count: int = 0,
    saved_count: int = 0,
    error_type: str | None = None,
) -> None:
    try:
        db.add(
            ScanRun(
                source=source[:64],
                keyword=keyword[:80],
                status=status,
                fetched_count=fetched_count,
                saved_count=saved_count,
                skipped_count=max(0, fetched_count - saved_count),
                error_type=error_type[:80] if error_type else None,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()
    except Exception:
        await db.rollback()


@router.post("/", response_model=LeadResponse)
async def create_lead(
    lead_in: ManualLeadCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    client_key = request.client.host if request.client else "unknown"
    retry_after = manual_lead_rate_limiter.claim(client_key)
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail=MANUAL_LEAD_RATE_LIMITED,
            headers={"Retry-After": str(retry_after)},
        )

    db_lead = build_lead(lead_in, ProgressionEngine())

    db.add(db_lead)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A lead with this URL already exists.") from None
    await db.refresh(db_lead)

    return db_lead


@router.get("/", response_model=list[LeadResponse])
async def get_leads(
    limit: int = Query(DEFAULT_LIMIT, ge=MIN_LIMIT, le=MAX_LIMIT),
    offset: int = Query(MIN_OFFSET, ge=MIN_OFFSET, le=MAX_OFFSET),
    db: AsyncSession = Depends(get_db),
):
    newest_first = select(Lead).order_by(Lead.created_at.desc(), Lead.id.desc())
    result = await db.execute(newest_first.limit(limit).offset(offset))
    return result.scalars().all()


@router.get("/radar", response_model=RadarConfigResponse)
async def get_radar_config(db: AsyncSession = Depends(get_db)):
    return await _get_or_create_radar(db)


@router.put("/radar", response_model=RadarConfigResponse)
async def update_radar_config(
    payload: RadarConfigUpdate,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    config = await _get_or_create_radar(db)
    for field, value in payload.model_dump().items():
        setattr(config, field, value)
    await db.commit()
    await db.refresh(config)
    return config


@router.get("/sources", response_model=list[str])
async def get_lead_sources():
    return list_sources()


@router.get("/export")
async def export_leads_csv(
    limit: int = Query(500, ge=MIN_LIMIT, le=1000),
    db: AsyncSession = Depends(get_db),
):
    newest_first = select(Lead).order_by(Lead.created_at.desc(), Lead.id.desc())
    result = await db.execute(newest_first.limit(limit))
    csv_body = leads_to_csv(result.scalars().all(), max_rows=limit)
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="signal-leads.csv"'},
    )


@router.get("/{lead_id}/similar", response_model=list[LeadResponse])
async def get_similar_leads(lead_id: int, db: AsyncSession = Depends(get_db)):
    target = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="Lead not found")

    candidates = (
        await db.execute(
            select(Lead)
            .where(Lead.id != lead_id, Lead.status != "archived")
            .order_by(Lead.comfort_score.desc(), Lead.id.desc())
            .limit(100)
        )
    ).scalars().all()

    target_stack = set(target.tech_stack or [])

    def similarity_key(candidate: Lead) -> tuple[int, int, int]:
        overlap = len(target_stack & set(candidate.tech_stack or []))
        same_category = 1 if candidate.category == target.category else 0
        return (overlap, same_category, candidate.comfort_score)

    ranked = sorted(candidates, key=similarity_key, reverse=True)
    return ranked[:3]


@router.post("/{lead_id}/research")
async def research_lead(
    lead_id: int,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")

    try:
        result = await research_lead_website(lead.url)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None

    if result["contact_email"]:
        lead.contact_email = result["contact_email"][:255]
        lead.email_source = result["email_source"]
    lead.mx_verified = bool(result["mx_verified"])
    lead.mx_checked_at = datetime.now(timezone.utc)

    existing_rationale = list(lead.score_rationale or [])
    for gap in result["detected_gaps"]:
        if gap not in existing_rationale:
            existing_rationale.append(gap[:120])
    lead.score_rationale = existing_rationale[:8]

    radar_cfg = (await db.execute(select(RadarConfig).order_by(RadarConfig.id.asc()).limit(1))).scalar_one_or_none()
    if radar_cfg is not None:
        apply_radar_scoring([lead], radar_cfg, ProgressionEngine())

    await db.commit()
    await db.refresh(lead)
    return {
        "lead": LeadResponse.model_validate(lead),
        "company_summary": result["company_summary"],
        "detected_gaps": result["detected_gaps"],
        "mx_label": result["mx_label"],
        "pages_checked": result["pages_checked"],
    }


@router.patch("/{lead_id}", response_model=LeadResponse)
async def update_lead(
    lead_id: int,
    lead_in: LeadUpdate,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    db_lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if db_lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")

    updates = lead_in.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(db_lead, field, value)

    await db.commit()
    await db.refresh(db_lead)
    return db_lead


@router.delete("/{lead_id}", status_code=204)
async def delete_lead(
    lead_id: int,
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    db_lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if db_lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")

    await db.delete(db_lead)
    await db.commit()
    return Response(status_code=204)


@router.post("/sync", response_model=list[LeadResponse])
async def sync_github_leads(
    keyword: str = Query("fastapi", pattern=KEYWORD_PATTERN),
    source: str = Query("github", pattern=SOURCE_PATTERN),
    db: AsyncSession = Depends(get_db),
    actor: Actor = Depends(require_write_access),
):
    radar_cfg = None
    search_keywords = [keyword]
    if keyword == "radar":
        radar_cfg = (await db.execute(select(RadarConfig).order_by(RadarConfig.id.asc()).limit(1))).scalar_one_or_none()
        search_keywords = build_radar_search_keywords(radar_cfg)

    cooldown = sync_cooldown if source == "github" else source_cooldowns.get(source)
    if cooldown is not None:
        left = cooldown.claim()
        if left > 0:
            raise HTTPException(status_code=429, detail=SYNC_TOO_SOON, headers={"Retry-After": str(math.ceil(left))})

    started_at = datetime.now(timezone.utc)
    fetched_leads = []
    if source == "github":
        github_provider = GitHubProvider()
        try:
            for kw in search_keywords:
                fetched_leads.extend(await github_provider.fetch_leads(kw))
        except RateLimitError as error:
            logger.warning("GitHub sync refused: rate limit reached")
            await _record_scan_run(db, source=source, keyword=",".join(search_keywords), status="failed", started_at=started_at, error_type=type(error).__name__)
            raise HTTPException(status_code=429, detail=SYNC_RATE_LIMITED)
        except TokenRefusedError as error:
            logger.error("GitHub sync failed: %s", error)
            await _record_scan_run(db, source=source, keyword=",".join(search_keywords), status="failed", started_at=started_at, error_type=type(error).__name__)
            raise HTTPException(status_code=502, detail="Could not fetch leads from GitHub.")
        except Exception as error:
            logger.exception("GitHub sync failed")
            await _record_scan_run(db, source=source, keyword=",".join(search_keywords), status="failed", started_at=started_at, error_type=type(error).__name__)
            raise HTTPException(status_code=502, detail="Could not fetch leads from GitHub.")
        used_keywords = ",".join(search_keywords)
    else:
        try:
            provider = get_provider(source)
        except ValueError:
            raise HTTPException(status_code=400, detail="Unknown lead source.") from None

        if source in {"show_hn", "reddit"}:
            active_keywords = search_keywords
        elif source in {"product_hunt", "vc_funding", "rss"} and keyword == "radar":
            active_keywords = [",".join(search_keywords)]
        else:
            active_keywords = [search_keywords[0]]
        used_keywords = ",".join(active_keywords)
        try:
            for kw in active_keywords:
                fetched_leads.extend(await provider.fetch_leads(kw))
        except SourceRateLimitError as error:
            logger.warning("Source %s sync refused: rate limit reached", source)
            await _record_scan_run(db, source=source, keyword=used_keywords, status="failed", started_at=started_at, error_type=type(error).__name__)
            raise HTTPException(status_code=429, detail=f"{source} rate limit reached. Try again later.")
        except (SourceTokenRefusedError, SourceProviderError) as error:
            logger.error("Source %s sync failed: %s", source, error)
            await _record_scan_run(db, source=source, keyword=used_keywords, status="failed", started_at=started_at, error_type=type(error).__name__)
            raise HTTPException(status_code=502, detail=f"Could not fetch leads from {source}.")
        except Exception as error:
            logger.exception("Source %s sync failed", source)
            await _record_scan_run(db, source=source, keyword=used_keywords, status="failed", started_at=started_at, error_type=type(error).__name__)
            raise HTTPException(status_code=502, detail=f"Could not fetch leads from {source}.")

    saved = await save_new_leads(db, fetched_leads)
    if saved:
        if radar_cfg is None:
            radar_cfg = (await db.execute(select(RadarConfig).order_by(RadarConfig.id.asc()).limit(1))).scalar_one_or_none()
        if radar_cfg is not None:
            apply_radar_scoring(saved, radar_cfg, ProgressionEngine())
            await db.commit()
            for item in saved:
                await db.refresh(item)
    await _record_scan_run(
        db,
        source=source,
        keyword=used_keywords,
        status="success",
        started_at=started_at,
        fetched_count=len(fetched_leads),
        saved_count=len(saved),
    )
    return saved
from datetime import datetime, timedelta, timezone
import json
import logging
import re

import aiohttp
from pydantic import ValidationError

from app.core.config import settings
from app.schemas.lead import LeadCreate
from app.services.providers.base import (
    ProviderError,
    RateLimitError,
    TIMEOUT_SECONDS,
    clip_text,
    is_public_https_url,
    read_limited_body,
    fetch_with_safe_redirects,
)

logger = logging.getLogger(__name__)
ROLE_PATTERNS = re.compile(
    r"\b(video\s*editor|video\s*producer|content\s*(?:creator|editor|producer)|motion\s*designer|"
    r"social\s*media\s*manager|ai\s*engineer|llm|machine\s*learning|creative\s*director)\b",
    re.IGNORECASE,
)
MAX_JOB_AGE_DAYS = 90
PER_BOARD = 10


class JobBoardProvider:
    source_name = "greenhouse"

    async def fetch_leads(self, keyword: str = "video") -> list[LeadCreate]:
        boards = [board.strip() for board in settings.GREENHOUSE_BOARDS if board.strip()]
        if not boards:
            return []

        leads: list[LeadCreate] = []
        cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_JOB_AGE_DAYS)
        headers = {"Accept": "application/json", "User-Agent": "LeadSense"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS), headers=headers) as session:
            for board in boards[:10]:
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", board):
                    continue
                url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
                try:
                    raw = await fetch_with_safe_redirects(
                        session,
                        url,
                        rate_limit_message="Greenhouse rate limit reached",
                    )
                    if raw is None:
                        continue
                except (aiohttp.ClientError, TimeoutError):
                    continue

                try:
                    data = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                jobs = data.get("jobs") if isinstance(data, dict) else None
                if not isinstance(jobs, list):
                    continue

                matched = 0
                for job in jobs:
                    if matched >= PER_BOARD or not isinstance(job, dict):
                        break
                    job_title = str(job.get("title") or "").strip()
                    job_url = str(job.get("absolute_url") or "").strip()
                    if not job_title or not job_url or not is_public_https_url(job_url):
                        continue
                    if not (ROLE_PATTERNS.search(job_title) or keyword.lower() in job_title.lower()):
                        continue
                    updated_raw = job.get("updated_at")
                    if isinstance(updated_raw, str):
                        try:
                            updated_dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                            if updated_dt.tzinfo is None:
                                updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                            if updated_dt < cutoff:
                                continue
                        except ValueError:
                            pass
                    try:
                        leads.append(
                            LeadCreate(
                                title=clip_text(f"{board}: {job_title}"),
                                url=job_url,
                                source="Greenhouse",
                                author=clip_text(board),
                                tech_stack=["hiring", "job_posting", keyword],
                            )
                        )
                        matched += 1
                    except ValidationError:
                        continue
        return leads

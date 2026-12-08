from datetime import datetime, timezone
import logging

import aiohttp
from pydantic import ValidationError

from app.core.config import settings
from app.schemas.lead import LeadCreate
from app.services.providers.base import (
    ProviderError,
    RateLimitError,
    TIMEOUT_SECONDS,
    clip_text,
    parse_safe_xml,
    read_limited_body,
    fetch_with_safe_redirects,
)

logger = logging.getLogger(__name__)
ATOM_NS = "{http://www.w3.org/2005/Atom}"
YT_FEED_URL = "https://www.youtube.com/feeds/videos.xml"
GAP_DAYS_THRESHOLD = 14


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def analyze_upload_gap(published_dates: list[datetime], now: datetime | None = None) -> tuple[bool, int, float]:
    """Return (is_gap_signal, days_since_last, cadence_drop_ratio)."""
    if not published_dates:
        return False, 0, 0.0
    ordered = sorted(published_dates, reverse=True)
    ref = now or datetime.now(timezone.utc)
    days_since_last = max(0, (ref - ordered[0]).days)
    cadence_drop = 0.0
    if len(ordered) >= 4:
        recent_span = max(1, (ordered[0] - ordered[1]).days)
        older_gaps = [max(1, (ordered[i] - ordered[i + 1]).days) for i in range(1, min(len(ordered) - 1, 5))]
        baseline = sum(older_gaps) / len(older_gaps)
        if baseline > 0 and recent_span > baseline:
            cadence_drop = min(1.0, (recent_span - baseline) / recent_span)
    is_signal = days_since_last >= GAP_DAYS_THRESHOLD or cadence_drop >= 0.4
    return is_signal, days_since_last, round(cadence_drop, 2)


class YouTubeProvider:
    source_name = "youtube"

    async def fetch_leads(self, keyword: str = "video") -> list[LeadCreate]:
        channel_ids = [cid.strip() for cid in settings.YOUTUBE_CHANNEL_IDS if cid.strip()]
        if not channel_ids:
            return []

        leads: list[LeadCreate] = []
        headers = {"Accept": "application/atom+xml, application/xml, text/xml", "User-Agent": "LeadSense"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS), headers=headers) as session:
            for channel_id in channel_ids[:10]:
                try:
                    raw = await fetch_with_safe_redirects(
                        session,
                        YT_FEED_URL,
                        params={"channel_id": channel_id},
                        rate_limit_message="YouTube rate limit reached",
                    )
                    if raw is None:
                        continue
                except (aiohttp.ClientError, TimeoutError):
                    continue

                try:
                    root = parse_safe_xml(raw)
                except ProviderError:
                    continue

                channel_title = (root.findtext(f"{ATOM_NS}title") or channel_id).strip()
                dates: list[datetime] = []
                for entry in root.findall(f"{ATOM_NS}entry"):
                    dt = _parse_iso_datetime(entry.findtext(f"{ATOM_NS}published"))
                    if dt is not None:
                        dates.append(dt)

                is_signal, days_gap, drop_ratio = analyze_upload_gap(dates)
                if not is_signal:
                    continue

                title = f"{channel_title}: {days_gap}d upload gap (video editing signal)"
                if drop_ratio >= 0.4:
                    title = f"{channel_title}: {int(drop_ratio * 100)}% cadence drop / {days_gap}d gap"
                channel_url = f"https://www.youtube.com/channel/{channel_id}"
                try:
                    leads.append(
                        LeadCreate(
                            title=clip_text(title),
                            url=channel_url,
                            source="YouTube",
                            author=clip_text(channel_title),
                            tech_stack=["video_editing", "youtube", "creative", keyword],
                        )
                    )
                except ValidationError:
                    continue
        return leads

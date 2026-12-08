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
    is_public_https_url,
    parse_safe_xml,
    read_limited_body,
    strip_html,
    fetch_with_safe_redirects,
)

logger = logging.getLogger(__name__)
ATOM_NS = "{http://www.w3.org/2005/Atom}"
PER_FEED = 10


class RSSProvider:
    source_name = "rss"

    async def fetch_leads(self, keyword: str = "ai") -> list[LeadCreate]:
        feeds = [feed.strip() for feed in settings.RSS_FEED_URLS if feed.strip()]
        if not feeds:
            return []

        leads: list[LeadCreate] = []
        headers = {"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml", "User-Agent": "LeadSense"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS), headers=headers) as session:
            for feed_url in feeds[:10]:
                if not is_public_https_url(feed_url):
                    continue
                try:
                    raw = await fetch_with_safe_redirects(
                        session,
                        feed_url,
                        rate_limit_message="RSS feed rate limit reached",
                    )
                    if raw is None:
                        continue
                except (aiohttp.ClientError, TimeoutError):
                    continue

                try:
                    root = parse_safe_xml(raw)
                except ProviderError:
                    continue

                items = root.findall(".//item") or root.findall(f".//{ATOM_NS}entry")
                for item in items[:PER_FEED]:
                    title = strip_html(item.findtext("title") or item.findtext(f"{ATOM_NS}title") or "")
                    link = (item.findtext("link") or "").strip()
                    if not link:
                        link_el = item.find(f"{ATOM_NS}link")
                        if link_el is not None:
                            link = str(link_el.attrib.get("href") or "").strip()
                    if not title or not link or not is_public_https_url(link):
                        continue
                    if keyword and keyword.lower() not in title.lower():
                        # Keep feed items matching the keyword, or all if keyword is generic "all"
                        if keyword.lower() != "all":
                            continue
                    author = strip_html(
                        item.findtext("author") or item.findtext(f"{ATOM_NS}author/{ATOM_NS}name") or ""
                    ) or "Unknown"
                    try:
                        leads.append(
                            LeadCreate(
                                title=clip_text(title),
                                url=link,
                                source="RSS",
                                author=clip_text(author),
                                tech_stack=[keyword, "rss"],
                            )
                        )
                    except ValidationError:
                        continue
        return leads

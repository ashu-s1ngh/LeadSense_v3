import logging

import aiohttp
from pydantic import ValidationError

from app.core.config import settings
from app.schemas.lead import TAG_MAX_LENGTH, LeadCreate
from app.services.providers.base import (
    ProviderError,
    TIMEOUT_SECONDS,
    clip_text,
    fetch_with_safe_redirects,
    is_public_https_url,
    parse_safe_xml,
    strip_html,
)

logger = logging.getLogger(__name__)
ATOM_NS = "{http://www.w3.org/2005/Atom}"
PER_FEED = 10


def _parse_keywords(keyword: str) -> list[str]:
    return [part.strip().lower() for part in (keyword or "").split(",") if part.strip()]


class RSSProvider:
    source_name = "rss"

    async def fetch_leads(self, keyword: str = "ai") -> list[LeadCreate]:
        feeds = [feed.strip() for feed in settings.RSS_FEED_URLS if feed.strip()]
        if not feeds:
            return []

        terms = _parse_keywords(keyword)
        keep_all = not terms or any(term in ("all", "radar") for term in terms)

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
                    summary = strip_html(
                        item.findtext("description")
                        or item.findtext(f"{ATOM_NS}summary")
                        or item.findtext(f"{ATOM_NS}content")
                        or ""
                    )
                    link = (item.findtext("link") or "").strip()
                    if not link:
                        link_el = item.find(f"{ATOM_NS}link")
                        if link_el is not None:
                            link = str(link_el.attrib.get("href") or "").strip()
                    if not title or not link or not is_public_https_url(link):
                        continue

                    searchable = f"{title} {summary}".lower()
                    matched_terms = [term for term in terms if term in searchable]
                    if not keep_all and not matched_terms:
                        continue

                    author = strip_html(
                        item.findtext("author") or item.findtext(f"{ATOM_NS}author/{ATOM_NS}name") or ""
                    ) or "Unknown"
                    tags = [clip_text(t, TAG_MAX_LENGTH) for t in matched_terms[:3]] if matched_terms else []
                    tags.append("rss")
                    try:
                        leads.append(
                            LeadCreate(
                                title=clip_text(title),
                                url=link,
                                source="RSS",
                                author=clip_text(author),
                                tech_stack=tags,
                            )
                        )
                    except ValidationError:
                        continue
        return leads
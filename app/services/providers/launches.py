import logging

import aiohttp
from pydantic import ValidationError

from app.core.url_security import is_public_https_url
from app.schemas.lead import LeadCreate
from app.services.providers.base import (
    ProviderError,
    RateLimitError,
    TIMEOUT_SECONDS,
    clip_text,
    parse_safe_xml,
    read_limited_body,
    strip_html,
)

logger = logging.getLogger(__name__)
ATOM_NS = "{http://www.w3.org/2005/Atom}"
PER_FEED = 15

PRODUCT_HUNT_FEED = "https://www.producthunt.com/feed"
VC_FUNDING_FEEDS = (
    "https://techcrunch.com/category/venture/feed/",
    "https://www.ycombinator.com/blog/rss/",
)


async def _fetch_rss_items(
    feeds: tuple[str, ...],
    source_label: str,
    tags: list[str],
    keyword: str,
) -> list[LeadCreate]:
    leads: list[LeadCreate] = []
    headers = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
        "User-Agent": "LeadSense/1.0",
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS), headers=headers) as session:
        for feed_url in feeds:
            if not is_public_https_url(feed_url):
                continue
            try:
                async with session.get(feed_url, allow_redirects=False) as response:
                    if response.status == 429:
                        raise RateLimitError(f"{source_label} rate limit reached")
                    if response.status != 200:
                        continue
                    raw = await read_limited_body(response)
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
                if keyword and keyword.lower() not in ("all", "fastapi") and keyword.lower() not in title.lower():
                    continue
                author = strip_html(
                    item.findtext("author") or item.findtext(f"{ATOM_NS}author/{ATOM_NS}name") or ""
                ) or source_label
                try:
                    leads.append(
                        LeadCreate(
                            title=clip_text(title),
                            url=link,
                            source=source_label,
                            author=clip_text(author),
                            tech_stack=list(tags),
                        )
                    )
                except ValidationError:
                    continue
    return leads


class ProductHuntProvider:
    source_name = "product_hunt"

    async def fetch_leads(self, keyword: str = "all") -> list[LeadCreate]:
        return await _fetch_rss_items(
            (PRODUCT_HUNT_FEED,),
            "Product Hunt",
            ["product_hunt", "launch", "saas"],
            keyword,
        )


class VCFundingProvider:
    source_name = "vc_funding"

    async def fetch_leads(self, keyword: str = "all") -> list[LeadCreate]:
        return await _fetch_rss_items(
            VC_FUNDING_FEEDS,
            "VC Funding",
            ["vc_funding", "funded", "retainer_fit"],
            keyword,
        )
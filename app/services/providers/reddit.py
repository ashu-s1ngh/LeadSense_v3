import json
import logging
import re

import aiohttp
from pydantic import ValidationError

from app.schemas.lead import LeadCreate
from app.services.providers.base import (
    ProviderError,
    RateLimitError,
    TIMEOUT_SECONDS,
    clip_text,
    read_limited_body,
)

logger = logging.getLogger(__name__)
SUBREDDITS = ("SaaS", "startups", "Entrepreneur")
PER_SUB = 10
KEYWORD_RE = re.compile(r"^[A-Za-z0-9.][A-Za-z0-9 +.#_-]{0,49}$")


class RedditProvider:
    source_name = "reddit"

    async def fetch_leads(self, keyword: str = "ai") -> list[LeadCreate]:
        if not KEYWORD_RE.fullmatch(keyword):
            raise ValueError("Invalid search keyword")

        leads: list[LeadCreate] = []
        headers = {"Accept": "application/json", "User-Agent": "LeadSense/1.0"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS), headers=headers) as session:
            for sub in SUBREDDITS:
                url = f"https://www.reddit.com/r/{sub}/search.json"
                params = {"q": keyword, "restrict_sr": "on", "sort": "new", "limit": PER_SUB}
                try:
                    async with session.get(url, params=params, allow_redirects=False) as response:
                        if response.status == 429:
                            raise RateLimitError("Reddit rate limit reached")
                        if response.status != 200:
                            continue
                        raw = await read_limited_body(response)
                except (aiohttp.ClientError, TimeoutError) as error:
                    raise ProviderError("Reddit request failed") from error

                try:
                    payload = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                children = payload.get("data", {}).get("children") if isinstance(payload, dict) else None
                if not isinstance(children, list):
                    continue

                for child in children[:PER_SUB]:
                    post = child.get("data") if isinstance(child, dict) else None
                    if not isinstance(post, dict):
                        continue
                    title = str(post.get("title") or "").strip()
                    permalink = str(post.get("permalink") or "").strip()
                    if not title or not permalink.startswith("/r/"):
                        continue
                    author = str(post.get("author") or "").strip() or "Unknown"
                    post_url = f"https://www.reddit.com{permalink}"
                    try:
                        leads.append(
                            LeadCreate(
                                title=clip_text(title),
                                url=post_url,
                                source="Reddit",
                                author=clip_text(author),
                                tech_stack=[keyword, "reddit", "b2b", "saas"],
                            )
                        )
                    except ValidationError:
                        continue
        return leads

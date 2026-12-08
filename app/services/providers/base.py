import re
from typing import Protocol
import xml.etree.ElementTree as ET

import aiohttp

from app.core.url_security import is_public_https_url
from app.schemas.lead import TEXT_MAX_LENGTH, LeadCreate

from urllib.parse import urljoin

TIMEOUT_SECONDS = 10
MAX_ANSWER_BYTES = 1_000_000
READ_BYTES = 65_536
TOO_LARGE = "Provider answer is too large"
HTML_TAG_RE = re.compile(r"<[^>]+>")
XML_FORBIDDEN_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class ProviderError(Exception):
    """The lead source could not be read."""


class RateLimitError(ProviderError):
    """The lead source asked us to slow down."""


class TokenRefusedError(ProviderError):
    """The lead source did not take the token it was sent."""


class LeadProvider(Protocol):
    source_name: str

    async def fetch_leads(self, keyword: str) -> list[LeadCreate]:
        ...


def clip_text(value: object, limit: int = TEXT_MAX_LENGTH) -> object:
    return value[:limit] if isinstance(value, str) else value


def strip_html(value: str) -> str:
    cleaned = HTML_TAG_RE.sub(" ", value)
    return " ".join(cleaned.split())


async def read_limited_body(response: aiohttp.ClientResponse, max_bytes: int = MAX_ANSWER_BYTES) -> bytes:
    limit = str(max_bytes)
    declared = response.headers.get("Content-Length", "").lstrip("0")
    if declared.isascii() and declared.isdigit() and (len(declared), declared) > (len(limit), limit):
        raise ProviderError(TOO_LARGE)
    pieces, room = [], max_bytes + 1
    while room and (piece := await response.content.read(min(room, READ_BYTES))):
        pieces.append(piece)
        room -= len(piece)
    if not room:
        raise ProviderError(TOO_LARGE)
    return b"".join(pieces)


def parse_safe_xml(body: bytes) -> ET.Element:
    """Parse RSS/Atom XML while rejecting DOCTYPE/ENTITY declarations (XXE / entity expansion)."""
    if XML_FORBIDDEN_RE.search(body[:8192]):
        raise ProviderError("XML feed contains forbidden DTD or entity declarations")
    try:
        return ET.fromstring(body)
    except ET.ParseError as error:
        raise ProviderError("XML feed is malformed") from error


REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 3


async def fetch_with_safe_redirects(
    session: aiohttp.ClientSession,
    url: str,
    *,
    params: dict[str, object] | None = None,
    rate_limit_message: str = "Source rate limit reached",
    max_redirects: int = MAX_REDIRECTS,
) -> bytes | None:
    """GET a public HTTPS URL while following up to `max_redirects` safe public HTTPS redirects."""
    current_url = url
    current_params = params
    for _ in range(max_redirects + 1):
        if not is_public_https_url(current_url):
            return None
        async with session.get(current_url, params=current_params, allow_redirects=False) as response:
            if response.status == 429:
                raise RateLimitError(rate_limit_message)
            if response.status in REDIRECT_STATUSES:
                location = response.headers.get("Location", "").strip()
                if not location:
                    return None
                next_url = urljoin(current_url, location)
                if not is_public_https_url(next_url):
                    return None
                current_url = next_url
                current_params = None
                continue
            if response.status != 200:
                return None
            return await read_limited_body(response)
    return None


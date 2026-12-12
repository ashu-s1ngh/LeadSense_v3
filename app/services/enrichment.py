import json
import re
from urllib.parse import urljoin, urlsplit

import aiohttp

from app.core.url_security import is_public_https_url
from app.services.providers.base import TIMEOUT_SECONDS, fetch_with_safe_redirects, strip_html

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
MAILTO_RE = re.compile(r'href=["\']mailto:([^"\'?#]+)', re.IGNORECASE)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
VIDEO_RE = re.compile(r"<video\b|youtube\.com/embed|youtu\.be/|vimeo\.com/|loom\.com/|wistia\.", re.IGNORECASE)

IGNORED_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "sentry.io", "wixpress.com", "schema.org"})
IGNORED_EMAIL_PREFIXES = ("noreply@", "no-reply@", "donotreply@", "support@wix", "privacy@")
ASSET_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
PREFERRED_PREFIXES = ("founder", "hello", "hi", "contact", "team", "sales", "growth", "ceo")


def _pick_best_email(candidates: list[str], site_host: str) -> str | None:
    cleaned: list[str] = []
    for raw in candidates:
        email = raw.strip().lower()
        if not email or "@" not in email:
            continue
        if any(email.endswith(ext) for ext in ASSET_EXTENSIONS):
            continue
        if any(email.startswith(prefix) for prefix in IGNORED_EMAIL_PREFIXES):
            continue
        domain = email.split("@", 1)[1]
        if domain in IGNORED_EMAIL_DOMAINS:
            continue
        if email not in cleaned:
            cleaned.append(email)

    if not cleaned:
        return None

    def rank(addr: str) -> tuple[int, int]:
        local, dom = addr.split("@", 1)
        same_domain = 1 if (site_host and (dom == site_host or site_host.endswith(f".{dom}"))) else 0
        good_prefix = 1 if any(local.startswith(p) for p in PREFERRED_PREFIXES) else 0
        return (same_domain, good_prefix)

    return max(cleaned, key=rank)


async def check_domain_mx(session: aiohttp.ClientSession, domain: str) -> bool:
    """Check whether `domain` has MX records via public HTTPS DNS-over-HTTPS."""
    clean_domain = (domain or "").strip().lower()
    if not clean_domain or "." not in clean_domain:
        return False
    url = f"https://dns.google/resolve?name={clean_domain}&type=MX"
    try:
        raw = await fetch_with_safe_redirects(session, url, rate_limit_message="DNS lookup rate limited")
        if not raw:
            return False
        data = json.loads(raw.decode("utf-8", errors="ignore"))
        answers = data.get("Answer") or []
        return data.get("Status") == 0 and any(ans.get("type") == 15 for ans in answers)
    except Exception:
        return False


async def research_lead_website(lead_url: str) -> dict:
    """Inspect a lead's public HTTPS pages on-demand for contact email, MX status, and gaps."""
    if not is_public_https_url(lead_url):
        raise ValueError("Lead URL must be a public HTTPS URL")

    parts = urlsplit(lead_url)
    base_url = f"https://{parts.netloc}"
    site_host = (parts.hostname or "").lower().removeprefix("www.")
    pages_to_check = [lead_url]
    for path in ("/contact", "/about"):
        candidate = urljoin(base_url, path)
        if candidate not in pages_to_check:
            pages_to_check.append(candidate)

    headers = {"User-Agent": "LeadSense/1.0", "Accept": "text/html,application/xhtml+xml"}
    mailto_hits: list[str] = []
    text_hits: list[str] = []
    pages_checked: list[str] = []
    homepage_html = ""
    summary = ""

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS), headers=headers) as session:
        for page_url in pages_to_check:
            try:
                raw = await fetch_with_safe_redirects(session, page_url)
            except Exception:
                continue
            if not raw:
                continue
            html = raw.decode("utf-8", errors="ignore")
            pages_checked.append(page_url)
            if page_url == lead_url:
                homepage_html = html
                title_match = TITLE_RE.search(html)
                if title_match:
                    summary = strip_html(title_match.group(1))[:200]
            mailto_hits.extend(MAILTO_RE.findall(html))
            text_hits.extend(EMAIL_RE.findall(strip_html(html)))

        contact_email = _pick_best_email(mailto_hits, site_host) or _pick_best_email(text_hits, site_host)
        email_source = "mailto" if contact_email and contact_email in [m.lower() for m in mailto_hits] else ("website" if contact_email else None)

        mx_domain = contact_email.split("@", 1)[1] if contact_email else site_host
        mx_verified = await check_domain_mx(session, mx_domain) if mx_domain else False

    detected_gaps: list[str] = []
    if homepage_html:
        if not VIDEO_RE.search(homepage_html):
            detected_gaps.append("No hero product video detected")
        if "/changelog" not in homepage_html.lower():
            detected_gaps.append("No public changelog link on homepage")
    elif not pages_checked:
        detected_gaps.append("Website unreachable during check")

    return {
        "contact_email": contact_email,
        "email_source": email_source,
        "mx_verified": mx_verified,
        "mx_label": "Domain accepts email (MX)" if mx_verified else "MX not verified",
        "company_summary": summary,
        "detected_gaps": detected_gaps,
        "pages_checked": pages_checked,
    }
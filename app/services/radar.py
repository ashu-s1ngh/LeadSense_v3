from datetime import datetime, timezone
import re
from typing import Iterable

from app.db.models import Lead, RadarConfig
from app.services.scorer import ProgressionEngine, detect_intent_cues

LOCATION_SYNONYMS: dict[str, tuple[str, ...]] = {
    "india": ("india", "indian", "bengaluru", "bangalore", "mumbai", "delhi", "gurgaon", "gurugram", "hyderabad", "pune", "chennai", "noida", ".in"),
    "us": ("united states", "usa", "san francisco", "new york", "austin", "yc"),
    "united states": ("united states", "usa", "san francisco", "new york", "austin"),
    "europe": ("europe", "uk", "london", "berlin", "paris", "amsterdam", "eu"),
}

SAFE_KEYWORD_RE = re.compile(r"^[A-Za-z0-9.][A-Za-z0-9 +.#-]{0,49}$")
OFFER_STOPWORDS = frozenset({"and", "for", "the", "with", "from", "your", "our", "into", "strategy"})


def _split_terms(raw: str) -> list[str]:
    return [part.strip().lower() for part in re.split(r"[,;/&]+", raw or "") if part.strip()]


def _extract_offer_terms(offer: str) -> list[str]:
    words = re.findall(r"[a-z0-9]{3,}", (offer or "").lower())
    return [word for word in words if word not in OFFER_STOPWORDS]


def build_radar_search_keywords(config: RadarConfig | None, max_keywords: int = 3) -> list[str]:
    """Build up to `max_keywords` safe search keywords from the saved Radar ICP (industry first)."""
    if config is None:
        return ["saas"]

    candidates = _split_terms(config.industry)
    keywords: list[str] = []
    for candidate in candidates:
        if SAFE_KEYWORD_RE.fullmatch(candidate) and candidate not in keywords:
            keywords.append(candidate)
        if len(keywords) >= max_keywords:
            break

    return keywords or ["saas"]


def build_radar_search_keyword(config: RadarConfig | None) -> str:
    """Pick a safe primary search keyword from the saved Radar ICP."""
    return build_radar_search_keywords(config, max_keywords=1)[0]


def _recency_subscore(created_at: datetime | None, now: datetime) -> tuple[float, str | None]:
    if created_at is None:
        return 0.6, None
    ts = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    age_hours = max(0.0, (now - ts).total_seconds() / 3600.0)
    if age_hours <= 48:
        return 1.0, "Fresh signal (<=48h)"
    if age_hours <= 168:
        return 0.6, "Recent signal (<=7d)"
    return 0.2, None


def _contact_subscore(lead: Lead) -> tuple[float, str | None]:
    if lead.contact_email and lead.mx_verified:
        return 1.0, "Verified contact email (MX)"
    if lead.contact_email:
        return 0.7, "Public contact email found"
    author = (lead.author or "").strip()
    if author and author.lower() not in {"unknown", "unknown author"}:
        return 0.4, "Author handle available"
    return 0.1, None


def calculate_radar_score(
    lead: Lead,
    config: RadarConfig,
    engine: ProgressionEngine,
    *,
    now: datetime | None = None,
) -> tuple[int, list[str]]:
    """Compute a 0-100 weighted Radar score and human-readable rationale for one lead."""
    current_time = now or datetime.now(timezone.utc)
    loc_terms = _split_terms(config.target_location)
    ind_terms = _split_terms(config.industry)
    offer_terms = _extract_offer_terms(config.offer)

    expanded_loc: list[str] = []
    for term in loc_terms:
        expanded_loc.extend(LOCATION_SYNONYMS.get(term, (term,)))

    haystack = " ".join([
        lead.title or "",
        lead.author or "",
        lead.url or "",
        " ".join(lead.tech_stack or []),
    ]).lower()

    reasons: list[str] = []

    # 1. Gap / Buying-Intent sub-score (0.0 - 1.0)
    cues = detect_intent_cues(lead.title or "", lead.source or "", list(lead.tech_stack or []))
    skill_signal = engine.max_skill_signal(list(lead.tech_stack or []))
    if cues:
        gap_score = min(1.0, 0.4 + 0.25 * len(cues))
        reasons.extend(cues[:3])
    elif skill_signal > 0:
        gap_score = 0.5 * skill_signal
    else:
        gap_score = 0.15

    # 2. Recency sub-score (0.0 - 1.0)
    recency_score, recency_reason = _recency_subscore(lead.created_at, current_time)
    if recency_reason:
        reasons.append(recency_reason)

    # 3. ICP Fit sub-score (0.0 - 1.0)
    fit_score = 0.0
    matched_ind = [t for t in ind_terms if t in haystack]
    if matched_ind:
        fit_score += 0.5
        reasons.append(f"Industry match: {matched_ind[0]}")

    matched_loc = [t for t in expanded_loc if t in haystack]
    if matched_loc:
        fit_score += 0.35
        reasons.append(f"Location match: {matched_loc[0]}")

    matched_offer = [t for t in offer_terms if t in haystack]
    if matched_offer:
        fit_score += 0.25
        reasons.append(f"Offer match: {matched_offer[0]}")
    fit_score = min(1.0, fit_score)

    # 4. Contactability sub-score (0.0 - 1.0)
    contact_score, contact_reason = _contact_subscore(lead)
    if contact_reason:
        reasons.append(contact_reason)

    # Normalize slider weights safely (clamp 0..100, guard against zero sum)
    w_gap = max(0, min(100, config.weight_gap))
    w_rec = max(0, min(100, config.weight_recency))
    w_fit = max(0, min(100, config.weight_fit))
    w_con = max(0, min(100, config.weight_contact))
    total_weight = w_gap + w_rec + w_fit + w_con

    if total_weight == 0:
        weighted = 0.25 * (gap_score + recency_score + fit_score + contact_score)
    else:
        weighted = (
            w_gap * gap_score
            + w_rec * recency_score
            + w_fit * fit_score
            + w_con * contact_score
        ) / total_weight

    score_100 = min(100, max(0, round(weighted * 100)))
    reasons.insert(0, f"Radar score: {score_100}/100")

    existing = [r for r in (lead.score_rationale or []) if not r.startswith("Radar score:")]
    combined = [item[:120] for item in dict.fromkeys(reasons + existing)]
    return score_100, combined[:8]


def apply_radar_scoring(leads: Iterable[Lead], config: RadarConfig | None, engine: ProgressionEngine) -> None:
    """Score and annotate leads using all 4 Radar sliders and buying-intent cues."""
    if config is None:
        return

    now = datetime.now(timezone.utc)
    for lead in leads:
        score_100, rationale = calculate_radar_score(lead, config, engine, now=now)
        lead.comfort_score = min(5, max(0, round(score_100 / 20)))
        if score_100 >= 70:
            lead.confidence_tier = "high_fit"
        elif score_100 >= 40:
            lead.confidence_tier = "medium_fit"
        else:
            lead.confidence_tier = "low_fit"
        lead.score_rationale = rationale
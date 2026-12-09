import re
from typing import Iterable

from app.db.models import Lead, RadarConfig
from app.services.scorer import ProgressionEngine

LOCATION_SYNONYMS: dict[str, tuple[str, ...]] = {
    "india": ("india", "indian", "bengaluru", "bangalore", "mumbai", "delhi", "gurgaon", "gurugram", "hyderabad", "pune", "chennai", "noida", ".in"),
    "us": ("united states", "usa", "san francisco", "new york", "austin", "yc"),
    "united states": ("united states", "usa", "san francisco", "new york", "austin"),
    "europe": ("europe", "uk", "london", "berlin", "paris", "amsterdam", "eu"),
}

SAFE_KEYWORD_RE = re.compile(r"^[A-Za-z0-9.][A-Za-z0-9 +.#-]{0,49}$")


def _split_terms(raw: str) -> list[str]:
    return [part.strip().lower() for part in re.split(r"[,;/&]+", raw or "") if part.strip()]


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


def apply_radar_scoring(leads: Iterable[Lead], config: RadarConfig | None, engine: ProgressionEngine) -> None:
    """Score and annotate leads using both base weights and the saved Signal Radar ICP."""
    if config is None:
        return

    loc_terms = _split_terms(config.target_location)
    ind_terms = _split_terms(config.industry)
    expanded_loc: list[str] = []
    for term in loc_terms:
        expanded_loc.extend(LOCATION_SYNONYMS.get(term, (term,)))

    fit_weight = max(0, min(100, config.weight_fit))
    gap_weight = max(0, min(100, config.weight_gap))

    for lead in leads:
        haystack = " ".join([
            lead.title or "",
            lead.author or "",
            lead.url or "",
            " ".join(lead.tech_stack or []),
        ]).lower()

        base = engine.calculate_score(lead.tech_stack or [])
        rationale = list(lead.score_rationale or [])
        bonus = 0

        matched_loc = [t for t in expanded_loc if t in haystack]
        if matched_loc:
            bonus += 2 if fit_weight >= 20 else 1
            rationale.append(f"Location match: {matched_loc[0]}")

        matched_ind = [t for t in ind_terms if t in haystack]
        if matched_ind:
            bonus += 1
            rationale.append(f"Industry match: {matched_ind[0]}")

        if "needs_demo" in (lead.tech_stack or []) and gap_weight >= 25:
            bonus += 1
            rationale.append("Content/demo gap detected")

        lead.comfort_score = min(5, max(0, base + bonus))
        lead.score_rationale = list(dict.fromkeys(rationale))[:8]
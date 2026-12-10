INTENT_PHRASES: tuple[str, ...] = (
    "looking for",
    "need help",
    "recommend",
    "recommendation",
    "feedback",
    "anyone know",
    "alternative to",
    "hiring",
)


def detect_intent_cues(title: str, source: str, tech_stack: list[str]) -> list[str]:
    """Detect buying-intent cues from a lead's title, source, and tags."""
    text = f"{title} {source} {' '.join(tech_stack)}".lower()
    tags_lower = {t.lower() for t in tech_stack}
    cues: list[str] = []

    if "product_hunt" in tags_lower or "launch" in tags_lower or "show_hn" in tags_lower or "show hn" in text:
        cues.append("Launch signal")
    if "vc_funding" in tags_lower or "funded" in tags_lower or any(
        word in text for word in ("raised", "seed round", "series a", "series b", "funding")
    ):
        cues.append("Funding signal")
    if any(tag in tags_lower for tag in ("needs_demo", "no_video", "cadence_drop")):
        cues.append("Demo/content gap")
    if any(tag in tags_lower for tag in ("hiring", "greenhouse", "retainer_fit")) or "greenhouse" in source.lower():
        cues.append("Hiring/growth signal")

    for phrase in INTENT_PHRASES:
        if phrase in title.lower():
            cues.append(f"Intent phrase: {phrase}")
            break

    return cues


class ProgressionEngine:
    def __init__(self):
        self.my_skills = {
            "python": 5,
            "fastapi": 4,
            "sqlalchemy": 4,
            "pydantic": 4,
            "sqlite": 4,
            "docker": 1,
            "aws lambda": 0,
            "selenium": 2,
            "django": 3,
            "flask": 3,
            "jwt": 3,
            # Retainer-ready agency & launch signals
            "product_hunt": 5,
            "vc_funding": 5,
            "funded": 5,
            "retainer_fit": 5,
            "needs_demo": 5,
            "show_hn": 4,
            "launch": 4,
            "saas": 4,
            "b2b": 4,
            "youtube": 4,
            "reddit": 3,
        }

    def calculate_score(self, lead_tech_stack: list[str]) -> int:
        if not lead_tech_stack:
            return 0

        score_total = sum(self.my_skills.get(tech.lower(), 0) for tech in lead_tech_stack)
        score = (score_total + len(lead_tech_stack) // 2) // len(lead_tech_stack)
        return min(5, max(0, score))

    def max_skill_signal(self, lead_tech_stack: list[str]) -> float:
        """Return normalized 0.0-1.0 skill signal without penalizing custom keywords."""
        if not lead_tech_stack:
            return 0.0
        best = max(self.my_skills.get(tech.lower(), 0) for tech in lead_tech_stack)
        return min(1.0, max(0.0, best / 5.0))
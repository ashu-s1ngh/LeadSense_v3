import asyncio

from app.api.leads import source_cooldowns
from app.core.config import settings
from app.schemas.lead import LeadCreate
from app.services import automation
from app.services.limits import Cooldown


def test_sync_enforces_cooldown_on_non_github_sources(client, monkeypatch):
    class FakeRedditProvider:
        source_name = "reddit"

        async def fetch_leads(self, keyword: str = "saas"):
            return [
                LeadCreate(
                    title="Looking for video agency",
                    url="https://reddit.com/r/saas/comments/abc123",
                    source="Reddit",
                    author="founder1",
                    tech_stack=["reddit"],
                )
            ]

    monkeypatch.setitem(source_cooldowns, "reddit", Cooldown(30))
    monkeypatch.setattr("app.api.leads.get_provider", lambda source: FakeRedditProvider())

    first = client.post("/leads/sync?source=reddit&keyword=saas")
    assert first.status_code == 200
    assert len(first.json()) == 1

    second = client.post("/leads/sync?source=reddit&keyword=saas")
    assert second.status_code == 429
    assert "Retry-After" in second.headers


def test_scheduled_job_uses_saved_radar_config_and_scores_leads(client, monkeypatch):
    put_resp = client.put(
        "/leads/radar",
        json={
            "industry": "Fintech, AI tools",
            "company_size": "2-50 employees",
            "offer": "Product videos",
            "target_location": "India",
            "enabled_sources": ["product_hunt"],
            "weight_gap": 40,
            "weight_recency": 30,
            "weight_fit": 20,
            "weight_contact": 10,
            "auto_tune": True,
        },
    )
    assert put_resp.status_code == 200

    seen_keywords = []

    class FakePHProvider:
        source_name = "product_hunt"

        async def fetch_leads(self, keyword: str = "all"):
            seen_keywords.append(keyword)
            return [
                LeadCreate(
                    title="Fintech AI launch in Bengaluru",
                    url="https://www.producthunt.com/posts/fintech-ai",
                    source="Product Hunt",
                    author="ananya",
                    tech_stack=["product_hunt", "launch"],
                )
            ]

    monkeypatch.setattr(automation, "get_provider", lambda source: FakePHProvider())

    asyncio.run(automation.auto_sync_github_gigs())

    assert seen_keywords == ["fintech,ai tools"]
    leads = client.get("/leads/").json()
    assert len(leads) == 1
    assert leads[0]["score_rationale"][0].startswith("Radar score:")
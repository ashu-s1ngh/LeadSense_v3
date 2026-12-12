import json


def test_research_lead_extracts_email_checks_mx_and_detects_gaps(client, monkeypatch):
    lead_resp = client.post(
        "/leads/",
        json={"title": "Acme AI Launch", "url": "https://acme.example.com", "source": "manual"},
    )
    assert lead_resp.status_code == 200
    lead_id = lead_resp.json()["id"]

    async def fake_fetch(session, url, **kwargs):
        if "dns.google" in url:
            return json.dumps({"Status": 0, "Answer": [{"type": 15, "data": "10 mx.acme.example.com."}]}).encode()
        if url.rstrip("/") == "https://acme.example.com":
            return b"<html><head><title>Acme AI - Workflow Automation</title></head><body><h1>Hello</h1></body></html>"
        if url.endswith("/contact"):
            return b'<html><body><a href="mailto:founders@acme.example.com">Email us</a></body></html>'
        return None

    monkeypatch.setattr("app.services.enrichment.fetch_with_safe_redirects", fake_fetch)

    resp = client.post(f"/leads/{lead_id}/research")
    assert resp.status_code == 200
    data = resp.json()

    assert data["lead"]["contact_email"] == "founders@acme.example.com"
    assert data["lead"]["email_source"] == "mailto"
    assert data["lead"]["mx_verified"] is True
    assert data["mx_label"] == "Domain accepts email (MX)"
    assert "No hero product video detected" in data["detected_gaps"]


def test_research_lead_rejects_private_url(client, monkeypatch):
    lead_resp = client.post(
        "/leads/",
        json={"title": "Public Lead", "url": "https://example.org/app", "source": "manual"},
    )
    lead_id = lead_resp.json()["id"]

    monkeypatch.setattr("app.services.enrichment.is_public_https_url", lambda url: False)
    resp = client.post(f"/leads/{lead_id}/research")
    assert resp.status_code == 400
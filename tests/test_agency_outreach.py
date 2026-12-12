def test_team_outreach_queue_and_25_per_day_send_cap(client):
    member_resp = client.post(
        "/team",
        json={"name": "Ashu Singh", "role": "Founder", "specialty": "ai", "initials": "AS"},
    )
    assert member_resp.status_code == 200
    member_id = member_resp.json()["id"]

    lead_resp = client.post(
        "/leads/",
        json={"title": "Need AI workflow", "url": "https://example.com/ai-1", "source": "manual"},
    )
    assert lead_resp.status_code == 200
    lead_id = lead_resp.json()["id"]

    # Assign lead to team member
    patch_lead = client.patch(f"/leads/{lead_id}", json={"assigned_to_id": member_id, "estimated_value": 2500})
    assert patch_lead.status_code == 200

    # Queue 26 outreach items and mark 25 as sent; 26th must return 429
    outreach_ids = []
    for step in range(26):
        create_resp = client.post(
            f"/leads/{lead_id}/outreach",
            json={"member_id": member_id, "step_number": (step % 4) + 1, "channel": "email"},
        )
        assert create_resp.status_code == 200
        outreach_ids.append(create_resp.json()["id"])

    due_resp = client.get("/outreach/due?limit=50")
    assert due_resp.status_code == 200
    assert len(due_resp.json()) == 26

    for oid in outreach_ids[:25]:
        sent_resp = client.patch(f"/outreach/{oid}", json={"status": "sent"})
        assert sent_resp.status_code == 200

    capped = client.patch(f"/outreach/{outreach_ids[25]}", json={"status": "sent"})
    assert capped.status_code == 429

    # Lead status moved to contacted, and team pipeline reflects estimated_value
    updated_lead = client.get("/leads/").json()[0]
    assert updated_lead["status"] == "contacted"

    team = client.get("/team").json()
    assert team[0]["assigned_count"] == 1
    assert team[0]["contacted_count"] == 1
    assert team[0]["pipeline_value"] == 2500
import asyncio


def test_manual_and_scheduled_sync_record_scan_runs(client, fake_github, issue):
    fake_github([issue(1), issue(2), issue(2)])
    sync_resp = client.post("/leads/sync")
    assert sync_resp.status_code == 200
    assert len(sync_resp.json()) == 2

    from app.services.automation import auto_sync_github_gigs

    asyncio.run(auto_sync_github_gigs())

    runs_resp = client.get("/runs/recent?limit=5")
    assert runs_resp.status_code == 200
    runs = runs_resp.json()
    assert len(runs) == 2

    # Newest first: scheduled run skipped all 2 duplicates, manual run saved 2 of 3
    assert runs[0]["status"] == "success"
    assert runs[0]["fetched_count"] == 3
    assert runs[0]["saved_count"] == 0
    assert runs[0]["skipped_count"] == 3

    assert runs[1]["source"] == "github"
    assert runs[1]["saved_count"] == 2
    assert runs[1]["skipped_count"] == 1
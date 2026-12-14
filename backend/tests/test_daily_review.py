"""Database tests for the daily-cycle review endpoints in routes/staging.py:
GET /review, POST /approve-all and POST /discard.

Skipped unless SJH_TEST_DATABASE_URL points at a disposable database (same
setup as test_promote.py). Never point this at production.
"""
import uuid

import pytest

from tests.test_promote import ADMIN_KEY, BASE_URL, setup  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not BASE_URL, reason="SJH_TEST_DATABASE_URL not set")
H = {"X-Admin-Key": ADMIN_KEY}


def _company(cur, name, ctype=None, extra=()):
    cur.execute("INSERT INTO companies (name, company_type, extra_company_types) "
                "VALUES (%s, %s, %s) RETURNING id", (name, ctype, list(extra)))
    return cur.fetchone()[0]


def _job(cur, cid, url, active=True, text="desc"):
    cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text, is_active) "
                "VALUES (%s, 'Job', %s, %s, %s) RETURNING id", (cid, url, text, active))
    return cur.fetchone()[0]


def _stage(cur, cid, url, status="approved", reason=None, batch=None):
    cur.execute("INSERT INTO jobs_staging (company_id, title, source_url, raw_text, batch_id, "
                "review_status, reject_reason) VALUES (%s, 'Job', %s, 'text', %s, %s, %s)",
                (cid, url, batch or str(uuid.uuid4()), status, reason))


def _run(client, cur, status="awaiting_approval"):
    client.get("/api/admin/staging/runs", headers=H)  # creates pipeline_runs
    cur.execute("INSERT INTO pipeline_runs (company_type, status) VALUES ('creative_jobs', %s) "
                "RETURNING id", (status,))
    return cur.fetchone()[0]


def _scenario(client, cur):
    """Run type creative_jobs.
    Acme: 1 still listed, 1 gone, 1 returning, 1 new.
    Big: 20 active, only 2 seen now -> 18 deactivated (no partial-scrape exception).
    Silent (creative_jobs, returned nothing): its 1 job is deactivated.
    Extra (fortune500 + creative_jobs extra type, returned nothing): deactivated.
    OtherType (fortune500 only, not in staging): untouched."""
    acme = _company(cur, "Acme", "creative_jobs")
    _job(cur, acme, "a/listed")
    gone = _job(cur, acme, "a/gone")
    back = _job(cur, acme, "a/back", active=False)
    _stage(cur, acme, "a/listed", "rejected", "already in jobs")
    _stage(cur, acme, "a/back", "rejected", "already in jobs")
    _stage(cur, acme, "a/new")
    big = _company(cur, "Big", "creative_jobs")
    for i in range(20):
        _job(cur, big, f"b/{i}")
    _stage(cur, big, "b/0", "rejected", "already in jobs")
    _stage(cur, big, "b/1", "rejected", "already in jobs")
    silent = _job(cur, _company(cur, "Silent", "creative_jobs"), "s/1")
    extra = _job(cur, _company(cur, "Extra", "fortune500", ["creative_jobs"]), "e/1")
    untouched = _job(cur, _company(cur, "OtherType", "fortune500"), "o/1")
    return gone, back, untouched, silent, extra, _run(client, cur)


def test_review_previews_without_changing_anything(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, silent, extra, run_id = _scenario(client, cur)

    body = client.get("/api/admin/staging/review", headers=H).get_json()
    assert body["can_approve"] is True
    assert body["run"]["id"] == run_id
    assert body["live_changes"] == {"promote_new_jobs": 1, "reactivate_returning_jobs": 1,
                                    "deactivate_gone_jobs": 21, "protected_companies": 0,
                                    "sharp_drop_companies": 1}
    by_name = {c["name"]: c for c in body["companies"]}
    assert by_name["Big"]["sharp_drop"] is True and by_name["Big"]["would_deactivate"] == 18
    assert by_name["Acme"]["would_deactivate"] == 1 and by_name["Acme"]["new_jobs"] == 1
    assert by_name["Silent"]["returned_nothing"] is True and by_name["Silent"]["would_deactivate"] == 1
    assert "OtherType" not in by_name

    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 25  # nothing changed yet


def test_approve_all_applies_everything_and_empties_staging(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, silent, extra, run_id = _scenario(client, cur)

    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert (body["promoted"], body["reactivated"], body["deactivated"]) == (1, 1, 21)
    assert body["staging_rows_deleted"] == 5
    assert body["active_jobs_without_description"] == 0

    cur.execute("SELECT id, is_active FROM jobs WHERE id IN (%s, %s, %s, %s, %s)",
                (gone, back, untouched, silent, extra))
    assert dict(cur.fetchall()) == {gone: False, back: True, untouched: True,
                                    silent: False, extra: False}
    cur.execute("SELECT count(*) FROM jobs WHERE company_id = (SELECT id FROM companies WHERE name='Big') AND is_active")
    assert cur.fetchone()[0] == 2  # only the 2 it still lists
    cur.execute("SELECT count(*) FROM jobs_staging")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM jobs_gone_log WHERE run_id = %s", (run_id,))
    assert cur.fetchone()[0] == 21
    cur.execute("SELECT status, approved_by FROM pipeline_runs WHERE id = %s", (run_id,))
    assert cur.fetchone() == ("promoted", "tester")

    # A second click is refused, not applied twice.
    again = client.post("/api/admin/staging/approve-all", headers=H, json={"run_id": run_id})
    assert again.status_code == 409


def test_approve_refused_while_running_or_wrong_run(setup):
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme")
    _stage(cur, acme, "a/1")
    run_id = _run(client, cur, status="running")
    assert client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id}).status_code == 409
    assert client.post("/api/admin/staging/discard", headers=H,
                       json={"run_id": run_id}).status_code == 409
    cur.execute("UPDATE pipeline_runs SET status='awaiting_approval'")
    assert client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id + 99}).status_code == 409
    cur.execute("SELECT count(*) FROM jobs")
    assert cur.fetchone()[0] == 0


def test_company_whose_fetch_failed_keeps_its_jobs(setup):
    """Rate-limited / timed out = we couldn't look, so nothing is closed.
    Reached and returned nothing = its jobs are closed."""
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme", "creative_jobs")
    _job(cur, acme, "a/1")
    _stage(cur, acme, "a/1", "rejected", "already in jobs")
    limited = _company(cur, "Limited", "creative_jobs")
    kept = _job(cur, limited, "l/1")
    empty = _company(cur, "Empty", "creative_jobs")
    closed = _job(cur, empty, "e/1")
    run_id = _run(client, cur)
    cur.execute("INSERT INTO scrape_company_status (company_id, stage, failed) VALUES "
                "(%s, 'ats_api_rate_limited', true), (%s, 'ats_api_empty_board', false)",
                (limited, empty))
    body = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"}).get_json()
    assert body["deactivated"] == 1
    cur.execute("SELECT id, is_active FROM jobs WHERE id IN (%s, %s)", (kept, closed))
    assert dict(cur.fetchall()) == {kept: True, closed: False}


def test_auto_promote_stops_when_most_of_the_segment_would_vanish(setup):
    """Run-level breaker: a broken scrape must not empty a segment on its own."""
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, silent, extra, run_id = _scenario(client, cur)  # 21 of 25 in scope
    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "auto"})
    assert resp.status_code == 409 and resp.get_json()["would_deactivate"] == 21
    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 25
    cur.execute("SELECT status FROM pipeline_runs WHERE id = %s", (run_id,))
    assert cur.fetchone()[0] == "awaiting_approval"
    # A person can still approve it.
    ok = client.post("/api/admin/staging/approve-all", headers=H,
                     json={"run_id": run_id, "approved_by": "monte"})
    assert ok.status_code == 200 and ok.get_json()["deactivated"] == 21


def test_discard_empties_staging_without_touching_jobs(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, silent, extra, run_id = _scenario(client, cur)
    resp = client.post("/api/admin/staging/discard", headers=H, json={"run_id": run_id})
    assert resp.status_code == 200
    assert resp.get_json()["staging_rows_deleted"] == 5
    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 25
    cur.execute("SELECT status FROM pipeline_runs WHERE id = %s", (run_id,))
    assert cur.fetchone()[0] == "discarded"


def test_endpoints_need_admin_key(setup):
    client, _ = setup
    assert client.get("/api/admin/staging/review").status_code == 401
    assert client.post("/api/admin/staging/approve-all", json={}).status_code == 401


def test_manual_removals_are_never_reactivated(setup):
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme")
    manual = _job(cur, acme, "a/manual", active=False)
    was_gone = _job(cur, acme, "a/was-gone", active=False)
    _stage(cur, acme, "a/manual", "rejected", "already in jobs")
    _stage(cur, acme, "a/was-gone", "rejected", "already in jobs")
    cur.execute("CREATE TABLE cleanup_20261120 (id INTEGER, reason TEXT)")
    cur.execute("INSERT INTO cleanup_20261120 VALUES (%s, 'non-job page'), (%s, 'gone_20261125')",
                (manual, was_gone))
    run_id = _run(client, cur)
    body = client.post("/api/admin/staging/approve-all", headers=H, json={"run_id": run_id}).get_json()
    assert body["reactivated"] == 1
    cur.execute("SELECT id, is_active FROM jobs")
    assert dict(cur.fetchall()) == {manual: False, was_gone: True}

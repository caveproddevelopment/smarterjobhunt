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


def _company(cur, name):
    cur.execute("INSERT INTO companies (name) VALUES (%s) RETURNING id", (name,))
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
    """Acme: 1 still listed, 1 gone, 1 returning, 1 new.
    Big: 20 active, only 2 seen now -> protected (partial scrape)."""
    acme = _company(cur, "Acme")
    _job(cur, acme, "a/listed")
    gone = _job(cur, acme, "a/gone")
    back = _job(cur, acme, "a/back", active=False)
    _stage(cur, acme, "a/listed", "rejected", "already in jobs")
    _stage(cur, acme, "a/back", "rejected", "already in jobs")
    _stage(cur, acme, "a/new")
    big = _company(cur, "Big")
    for i in range(20):
        _job(cur, big, f"b/{i}")
    _stage(cur, big, "b/0", "rejected", "already in jobs")
    _stage(cur, big, "b/1", "rejected", "already in jobs")
    other = _company(cur, "NotScraped")
    untouched = _job(cur, other, "o/1")
    return gone, back, untouched, _run(client, cur)


def test_review_previews_without_changing_anything(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, run_id = _scenario(client, cur)

    body = client.get("/api/admin/staging/review", headers=H).get_json()
    assert body["can_approve"] is True
    assert body["run"]["id"] == run_id
    assert body["live_changes"] == {"promote_new_jobs": 1, "reactivate_returning_jobs": 1,
                                    "deactivate_gone_jobs": 1, "protected_companies": 1}
    by_name = {c["name"]: c for c in body["companies"]}
    assert by_name["Big"]["protected"] is True and by_name["Big"]["would_deactivate"] == 0
    assert by_name["Acme"]["would_deactivate"] == 1 and by_name["Acme"]["new_jobs"] == 1

    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 23  # nothing changed yet


def test_approve_all_applies_everything_and_empties_staging(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, run_id = _scenario(client, cur)

    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    assert (body["promoted"], body["reactivated"], body["deactivated"]) == (1, 1, 1)
    assert body["staging_rows_deleted"] == 5
    assert body["active_jobs_without_description"] == 0

    cur.execute("SELECT id, is_active FROM jobs WHERE id IN (%s, %s, %s)", (gone, back, untouched))
    assert dict(cur.fetchall()) == {gone: False, back: True, untouched: True}
    cur.execute("SELECT count(*) FROM jobs WHERE company_id = (SELECT id FROM companies WHERE name='Big') AND is_active")
    assert cur.fetchone()[0] == 20  # protected company untouched
    cur.execute("SELECT count(*) FROM jobs_staging")
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT job_id FROM jobs_gone_log WHERE run_id = %s", (run_id,))
    assert cur.fetchall() == [(gone,)]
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


def test_discard_empties_staging_without_touching_jobs(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, run_id = _scenario(client, cur)
    resp = client.post("/api/admin/staging/discard", headers=H, json={"run_id": run_id})
    assert resp.status_code == 200
    assert resp.get_json()["staging_rows_deleted"] == 5
    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 23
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

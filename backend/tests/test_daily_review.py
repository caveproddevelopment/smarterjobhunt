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
                "VALUES (%s, 'Staff Nurse', %s, %s, %s) RETURNING id", (cid, url, text, active))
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


def _statuses(cur, run_id, ok=0, failed=0):
    """Per-company scrape outcomes for a run, as the scraper records them."""
    for i in range(ok + failed):
        cid = _company(cur, f"Status{run_id}-{i}-{uuid.uuid4().hex[:6]}")
        cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) "
                    "VALUES (%s, %s, %s, %s)",
                    (run_id, cid, "scrape_browser_error" if i < failed else "ok_ats_api", i < failed))


def _scenario(client, cur):
    """Run type creative_jobs.
    Acme: 1 still listed, 1 gone, 1 returning, 1 new.
    Big: 20 active, only 2 seen now -> 18 deactivated (their links say closed).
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
    silent_co = _company(cur, "Silent", "creative_jobs")
    silent = _job(cur, silent_co, "s/1")
    extra_co = _company(cur, "Extra", "fortune500", ["creative_jobs"])
    extra = _job(cur, extra_co, "e/1")
    untouched = _job(cur, _company(cur, "OtherType", "fortune500"), "o/1")
    run_id = _run(client, cur)
    # The scraper read every list in full (Silent and Extra: board empty).
    for cid, stage in ((acme, "ok_career_scrape"), (big, "ok_ats_api"),
                       (silent_co, "ats_api_empty_board"), (extra_co, "ats_api_empty_board")):
        _outcome(cur, run_id, cid, stage)
    _close_links_of_unlisted(cur, run_id)   # the link check found them all closed
    return gone, back, untouched, silent, extra, run_id


def _link(cur, run_id, job_ids, result="closed", misses=0, last_miss_run=None, attempts=1):
    """What the scraper's link check (agent link_check step) recorded."""
    for jid in job_ids:
        cur.execute("INSERT INTO job_link_checks (job_id, result, checked_run, misses, last_miss_run, "
                    "attempts) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (job_id) DO UPDATE SET "
                    "result = EXCLUDED.result, checked_run = EXCLUDED.checked_run, "
                    "attempts = EXCLUDED.attempts",
                    (jid, result, run_id, misses, last_miss_run, attempts))


def _close_links_of_unlisted(cur, run_id):
    """Every live job not in staging: its link says closed (this run)."""
    cur.execute("SELECT j.id FROM jobs j WHERE j.is_active AND NOT EXISTS "
                "(SELECT 1 FROM jobs_staging s WHERE s.company_id = j.company_id "
                " AND s.source_url = j.source_url)")
    _link(cur, run_id, [r[0] for r in cur.fetchall()])


def _outcome(cur, run_id, cid, stage, failed=False):
    cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) "
                "VALUES (%s, %s, %s, %s)", (run_id, cid, stage, failed))


def test_review_previews_without_changing_anything(setup):
    client, conn = setup
    cur = conn.cursor()
    gone, back, untouched, silent, extra, run_id = _scenario(client, cur)

    body = client.get("/api/admin/staging/review", headers=H).get_json()
    assert body["can_approve"] is True
    assert body["run"]["id"] == run_id
    assert body["live_changes"] == {"promote_new_jobs": 1, "reactivate_returning_jobs": 1,
                                    "deactivate_gone_jobs": 21,
                                    "not_listed_by_decision": {"link_closed": 21},
                                    "deactivate_duplicate_jobs": 0,
                                    "protected_companies": 0, "unverified_jobs_kept": 0,
                                    "unverified_companies": 0,
                                    "sharp_drop_companies": 1, "companies_checked": 4,
                                    "failed_fetches": 0}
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
    cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) VALUES "
                "(%s, %s, 'ats_api_rate_limited', true), (%s, %s, 'ats_api_empty_board', false)",
                (run_id, limited, run_id, empty))
    _close_links_of_unlisted(cur, run_id)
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
    _statuses(cur, run_id, ok=10)          # the scrape itself worked (scenario's 4 + 10 more)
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


def test_auto_promote_stops_when_too_many_fetches_failed(setup):
    """Run 26: 894 of 964 fetches failed (no browser), so failed companies were
    left out of the closure check and it looked clean. Over 20% failed ->
    automatic promotion waits for a person; nothing changes."""
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme", "creative_jobs")
    _job(cur, acme, "a/1")
    _stage(cur, acme, "a/new")
    run_id = _run(client, cur)
    _statuses(cur, run_id, ok=7, failed=3)      # 30% failed
    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "auto"})
    body = resp.get_json()
    assert resp.status_code == 409 and body["failed_fetches"] == 3 and body["companies_checked"] == 10
    assert "3 of 10 company fetches failed" in body["error"]
    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 1
    cur.execute("SELECT status FROM pipeline_runs WHERE id = %s", (run_id,))
    assert cur.fetchone()[0] == "awaiting_approval"
    review = client.get("/api/admin/staging/review", headers=H).get_json()
    assert review["live_changes"]["failed_fetches"] == 3 and review["live_changes"]["companies_checked"] == 10
    # A person can still decide.
    ok = client.post("/api/admin/staging/approve-all", headers=H,
                     json={"run_id": run_id, "approved_by": "aatish"})
    assert ok.status_code == 200


def test_auto_promote_goes_ahead_at_20_percent_or_less(setup):
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme", "creative_jobs")
    _job(cur, acme, "a/1")
    _stage(cur, acme, "a/1", "rejected", "already in jobs")
    _stage(cur, acme, "a/new")
    run_id = _run(client, cur)
    _statuses(cur, run_id, ok=8, failed=2)      # exactly 20%
    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "auto"})
    assert resp.status_code == 200 and resp.get_json()["promoted"] == 1


def test_auto_promote_stops_when_no_company_results_were_recorded(setup):
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme", "creative_jobs")
    _stage(cur, acme, "a/new")
    run_id = _run(client, cur)
    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "auto"})
    assert resp.status_code == 409 and "no per-company results" in resp.get_json()["error"]


def test_only_this_runs_failures_keep_jobs(setup):
    """A company that failed in an EARLIER run but was reached this run has
    its unlisted jobs closed: statuses are per run now, not overwritten."""
    client, conn = setup
    cur = conn.cursor()
    acme = _company(cur, "Acme", "creative_jobs")
    _job(cur, acme, "a/1")
    _stage(cur, acme, "a/1", "rejected", "already in jobs")
    old_fail = _company(cur, "WasDown", "creative_jobs")
    stale = _job(cur, old_fail, "w/1")
    run_id = _run(client, cur)
    cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) VALUES "
                "(%s, %s, 'website_unreachable', true), (%s, %s, 'ats_api_empty_board', false)",
                (run_id - 1, old_fail, run_id, old_fail))
    _close_links_of_unlisted(cur, run_id)
    body = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"}).get_json()
    assert body["deactivated"] == 1
    cur.execute("SELECT is_active FROM jobs WHERE id = %s", (stale,))
    assert cur.fetchone()[0] is False
    cur.execute("SELECT count(*) FROM scrape_company_status WHERE company_id = %s", (old_fail,))
    assert cur.fetchone()[0] == 2                 # both runs' rows kept as history


def test_status_table_migrates_from_one_row_per_company(setup):
    """The first layout (company_id primary key, no run_id) is upgraded in
    place; existing rows become run 0."""
    client, conn = setup
    cur = conn.cursor()
    client.get("/api/admin/staging/runs", headers=H)
    cur.execute("DROP TABLE scrape_company_status")
    cur.execute("CREATE TABLE scrape_company_status (company_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, "
                "failed BOOLEAN NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    cid = _company(cur, "Old")
    cur.execute("INSERT INTO scrape_company_status (company_id, stage, failed) VALUES (%s, 'x', true)", (cid,))
    assert client.get("/api/admin/staging/review", headers=H).status_code == 200
    cur.execute("SELECT run_id FROM scrape_company_status WHERE company_id = %s", (cid,))
    assert cur.fetchone()[0] == 0
    cur.execute("""SELECT a.attname FROM pg_constraint c JOIN pg_attribute a
                   ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                   WHERE c.conrelid = 'scrape_company_status'::regclass AND c.contype = 'p'""")
    assert sorted(r[0] for r in cur.fetchall()) == ["company_id", "run_id"]


# ---- run 27 fixes (2026-12-14) ---------------------------------------------

def test_links_match_after_normalising_and_duplicates_close(setup):
    """Synergy: live rows stored with ?_=<timestamp>, scraped again without it.
    They are still listed (not gone); the extra copies of one job close as
    duplicates; only one inactive copy comes back."""
    client, conn = setup
    cur = conn.cursor()
    syn = _company(cur, "Synergy", "creative_jobs")
    keep = _job(cur, syn, "https://apploi.com/view/1")                # clean link
    dup1 = _job(cur, syn, "https://apploi.com/view/1?_=1702500000123")
    dup2 = _job(cur, syn, "https://apploi.com/view/1?_=17&utm_source=x")
    _job(cur, syn, "https://apploi.com/view/2?_=1702500000999", active=False)
    newest2 = _job(cur, syn, "https://apploi.com/view/2?_=1702500000555", active=False)
    _stage(cur, syn, "https://apploi.com/view/1", "rejected", "already in jobs")
    _stage(cur, syn, "https://apploi.com/view/2", "rejected", "no description after backfill")
    run_id = _run(client, cur)
    _outcome(cur, run_id, syn, "ok_career_scrape")

    live = client.get("/api/admin/staging/review", headers=H).get_json()["live_changes"]
    assert (live["deactivate_gone_jobs"], live["deactivate_duplicate_jobs"],
            live["reactivate_returning_jobs"]) == (0, 2, 1)

    body = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"}).get_json()
    assert (body["deactivated"], body["duplicates_closed"], body["reactivated"]) == (0, 2, 1)
    cur.execute("SELECT id FROM jobs WHERE company_id = %s AND is_active ORDER BY id", (syn,))
    assert [r[0] for r in cur.fetchall()] == [keep, newest2]   # newest copy of job 2 returns
    cur.execute("SELECT reason, count(*) FROM jobs_gone_log WHERE run_id = %s GROUP BY 1", (run_id,))
    assert dict(cur.fetchall()) == {"duplicate_link": 2}
    cur.execute("SELECT count(*) FROM jobs WHERE id IN (%s, %s) AND NOT is_active", (dup1, dup2))
    assert cur.fetchone()[0] == 2


def test_only_a_returned_list_counts(setup):
    """Failed fetches, "no careers page found" etc. and a missing outcome row
    keep their jobs and count no miss. Partial lists get link checks but
    count no miss. A company not scraped by design (needs_review) closes."""
    client, conn = setup
    cur = conn.cursor()
    jobs, cos = {}, {}
    stages = (("Partial", "ok_career_scrape_partial"), ("WdPartial", "ok_ats_api_partial"),
              ("NoPage", "no_careers_url_found"), ("Filtered", "scrape_all_links_filtered_out"),
              ("Invalid", "scrape_invalid_page"), ("AtsNot", "ats_detected_not_scraped"))
    for name, _ in stages + (("NoRow", None),):
        cos[name] = _company(cur, name, "creative_jobs")
        jobs[name] = _job(cur, cos[name], f"{name}/1")
    review = _company(cur, "Review", "creative_jobs")
    cur.execute("UPDATE companies SET listing_status = 'needs_review' WHERE id = %s", (review,))
    closed = _job(cur, review, "r/1")
    run_id = _run(client, cur)
    for name, stage in stages:
        _outcome(cur, run_id, cos[name], stage)
    _link(cur, run_id, [jobs["Partial"]], "closed")          # a partial list's job, link closed
    _link(cur, run_id - 1, [jobs["WdPartial"]], "unclear", misses=5, last_miss_run=run_id - 1)

    live = client.get("/api/admin/staging/review", headers=H).get_json()["live_changes"]
    assert live["not_listed_by_decision"] == {"not_scraped": 1, "link_closed": 1, "keep_wait": 1}
    assert (live["unverified_jobs_kept"], live["unverified_companies"]) == (5, 5)
    body = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"}).get_json()
    assert body["deactivated"] == 2
    cur.execute("SELECT id FROM jobs WHERE NOT is_active ORDER BY id")
    assert [r[0] for r in cur.fetchall()] == sorted([closed, jobs["Partial"]])
    cur.execute("SELECT misses FROM job_link_checks WHERE job_id = %s", (jobs["WdPartial"],))
    assert cur.fetchone()[0] == 5                             # partial list: no miss counted
    cur.execute("SELECT reason, count(*) FROM jobs_gone_log WHERE run_id = %s GROUP BY 1", (run_id,))
    assert dict(cur.fetchall()) == {"not_scraped": 1, "link_closed": 1}


def _approve(client, run_id):
    resp = client.post("/api/admin/staging/approve-all", headers=H,
                       json={"run_id": run_id, "approved_by": "tester"})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_link_check_decides_and_two_misses_close(setup):
    """Run 28: website scrapes missed open jobs. A job the scrape didn't find:
    link closed -> closed now; link open -> kept, count reset; unclear or not
    checked -> kept the first time, closed when the next scrape misses it too.
    A job listed again starts over."""
    client, conn = setup
    cur = conn.cursor()
    co = _company(cur, "Site", "creative_jobs")
    listed = _job(cur, co, "s/listed")
    gone = _job(cur, co, "s/gone")
    still_open = _job(cur, co, "s/open")
    unclear = _job(cur, co, "s/unclear")
    unchecked = _job(cur, co, "s/unchecked")
    comes_back = _job(cur, co, "s/back")
    _stage(cur, co, "s/listed", "rejected", "already in jobs")

    # Run 1: one miss for each of the five.
    r1 = _run(client, cur)
    _outcome(cur, r1, co, "ok_career_scrape")
    _link(cur, r1, [gone], "closed")
    _link(cur, r1, [still_open], "open")
    _link(cur, r1, [unclear, comes_back], "unclear")
    live = client.get("/api/admin/staging/review", headers=H).get_json()["live_changes"]
    assert live["not_listed_by_decision"] == {"link_closed": 1, "keep_open": 1, "keep_wait": 3}
    body = _approve(client, r1)
    assert body["deactivated"] == 1
    cur.execute("SELECT job_id, misses FROM job_link_checks ORDER BY job_id")
    assert dict(cur.fetchall()) == {still_open: 0, unclear: 1, unchecked: 1, comes_back: 1}

    # Run 2: listed again: comes_back. Missed again: the rest.
    cur.execute("UPDATE pipeline_runs SET status = 'promoted' WHERE id = %s", (r1,))
    _stage(cur, co, "s/listed", "rejected", "already in jobs")
    _stage(cur, co, "s/back", "rejected", "already in jobs")
    r2 = _run(client, cur)
    _outcome(cur, r2, co, "ok_career_scrape")
    _link(cur, r2, [still_open], "open")
    _link(cur, r2, [unclear], "unclear")
    body = _approve(client, r2)
    assert body["not_listed_by_decision"] == {"keep_open": 1, "missed_twice": 2}
    cur.execute("SELECT id, is_active FROM jobs WHERE company_id = %s", (co,))
    assert dict(cur.fetchall()) == {listed: True, gone: False, still_open: True, unclear: False,
                                    unchecked: False, comes_back: True}
    cur.execute("SELECT job_id, misses FROM job_link_checks ORDER BY job_id")
    assert dict(cur.fetchall()) == {still_open: 0}            # closed and listed jobs start over
    cur.execute("SELECT reason, count(*) FROM jobs_gone_log WHERE run_id = %s GROUP BY 1", (r2,))
    assert dict(cur.fetchall()) == {"missed_twice": 2}


def test_junk_links_never_bring_old_rows_back(setup):
    """Run 28 reactivated 114 menu/filter links ("All Brands", "‹‹ previous")."""
    client, conn = setup
    cur = conn.cursor()
    co = _company(cur, "APlus", "creative_jobs")
    junk = _job(cur, co, "a/all-brands", active=False)
    real = _job(cur, co, "a/nurse-42", active=False)
    _stage(cur, co, "a/all-brands", "rejected", "junk/placeholder title")
    _stage(cur, co, "a/nurse-42", "rejected", "already in jobs")
    run_id = _run(client, cur)
    _outcome(cur, run_id, co, "ok_career_scrape")
    body = _approve(client, run_id)
    assert body["reactivated"] == 1
    cur.execute("SELECT id, is_active FROM jobs WHERE company_id = %s", (co,))
    assert dict(cur.fetchall()) == {junk: False, real: True}


def test_unclear_after_three_link_checks_closes(setup):
    """Monte, 2026-12-15: no job is better than a bad job. A job the scrape
    didn't find whose link still can't tell after 3 checks closes now
    ('link_unclear'), on a full or a partial list. Fewer checks (the time
    budget ran out) -> it waits as before."""
    client, conn = setup
    cur = conn.cursor()
    full = _company(cur, "Full", "creative_jobs")
    part = _company(cur, "Part", "creative_jobs")
    stuck = _job(cur, full, "f/stuck")
    short = _job(cur, full, "f/short")
    stuck_p = _job(cur, part, "p/stuck")
    run_id = _run(client, cur)
    _outcome(cur, run_id, full, "ok_career_scrape")
    _outcome(cur, run_id, part, "ok_career_scrape_partial")
    _link(cur, run_id, [stuck, stuck_p], "unclear", attempts=3)
    _link(cur, run_id, [short], "unclear", attempts=1)
    live = client.get("/api/admin/staging/review", headers=H).get_json()["live_changes"]
    assert live["not_listed_by_decision"] == {"link_unclear": 2, "keep_wait": 1}
    body = _approve(client, run_id)
    assert body["deactivated"] == 2
    cur.execute("SELECT id FROM jobs WHERE is_active")
    assert [r[0] for r in cur.fetchall()] == [short]
    cur.execute("SELECT reason, count(*) FROM jobs_gone_log WHERE run_id = %s GROUP BY 1", (run_id,))
    assert dict(cur.fetchall()) == {"link_unclear": 2}


def test_old_junk_rows_never_come_back_even_if_staging_let_them_through(setup):
    """Run 29: ~115 A Plus "All Brands"-type rows came back because their
    staging rows weren't rejected. The production row's own title is checked
    too when a job would come back."""
    client, conn = setup
    cur = conn.cursor()
    co = _company(cur, "APlus2", "creative_jobs")
    ids = {}
    for url, title in (("x/1", "All Brands"), ("x/2", "‹‹ Previous"), ("x/3", "2"),
                       ("x/4", "View all jobs"), ("x/5", "Registered Nurse")):
        cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text, is_active) "
                    "VALUES (%s, %s, %s, 'desc', false) RETURNING id", (co, title, url))
        ids[title] = cur.fetchone()[0]
        _stage(cur, co, url, "rejected", "already in jobs")
    run_id = _run(client, cur)
    _outcome(cur, run_id, co, "ok_career_scrape")
    body = _approve(client, run_id)
    assert body["reactivated"] == 1
    cur.execute("SELECT title FROM jobs WHERE company_id = %s AND is_active", (co,))
    assert [r[0] for r in cur.fetchall()] == ["Registered Nurse"]

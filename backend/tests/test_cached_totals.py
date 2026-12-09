"""The homepage totals (/api/stats, /api/jobs/company-type-counts) are cached
per worker: counting the whole jobs table is slow, and the totals only change
when a batch is promoted.

Skipped unless SJH_TEST_DATABASE_URL points at a disposable database (same
setup as test_promote.py). Never point this at production.
"""
import sys
import time

import pytest

from tests.test_promote import BASE_URL, setup  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not BASE_URL, reason="SJH_TEST_DATABASE_URL not set")


@pytest.fixture
def app(setup):
    """(client, conn, routes.jobs) -- the setup fixture re-imports the app, so
    take the module it loaded, with an empty cache."""
    client, conn = setup
    conn.cursor().execute("ALTER TABLE companies ADD COLUMN IF NOT EXISTS company_type TEXT, "
                          "ADD COLUMN IF NOT EXISTS extra_company_types TEXT[] NOT NULL DEFAULT '{}'")
    J = sys.modules["routes.jobs"]
    J._totals.clear()
    yield client, conn, J
    J._totals.clear()


def _add_job(conn, url):
    cur = conn.cursor()
    cur.execute("INSERT INTO companies (name, company_type) VALUES (%s, 'funded') "
                "ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id", ("Acme",))
    cid = cur.fetchone()[0]
    cur.execute("INSERT INTO jobs (company_id, title, source_url, is_active) VALUES (%s, 'Job', %s, true)",
                (cid, url))
    conn.commit()


def _wait_for(pred, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_totals_are_cached_then_refreshed_in_background(app):
    client, conn, J = app
    _add_job(conn, "a/1")
    assert client.get("/api/stats").get_json()["job_count"] == 1

    _add_job(conn, "a/2")
    # Within the TTL: the remembered value, no recount.
    assert client.get("/api/stats").get_json()["job_count"] == 1

    # Past the TTL: still answers at once with the old value...
    J._totals["site_stats"] = (time.monotonic() - J.TOTALS_TTL - 1, J._totals["site_stats"][1])
    assert client.get("/api/stats").get_json()["job_count"] == 1
    # ...while a background recount picks up the new job.
    assert _wait_for(lambda: J._totals["site_stats"][1]["job_count"] == 2)
    assert client.get("/api/stats").get_json()["job_count"] == 2
    assert not J._totals_refreshing


def test_company_type_counts_cached(app):
    client, conn, J = app
    _add_job(conn, "a/1")
    body = client.get("/api/jobs/company-type-counts").get_json()
    assert body["counts"]["funded"] == 1 and body["counts"]["all"] == 1
    _add_job(conn, "a/2")
    assert client.get("/api/jobs/company-type-counts").get_json()["counts"]["funded"] == 1


def test_failed_refresh_keeps_old_value(app, monkeypatch):
    client, conn, J = app
    _add_job(conn, "a/1")
    client.get("/api/stats")
    J._totals["site_stats"] = (time.monotonic() - J.TOTALS_TTL - 1, J._totals["site_stats"][1])
    monkeypatch.setattr(J.psycopg2, "connect", lambda dsn: (_ for _ in ()).throw(RuntimeError("db down")))
    assert client.get("/api/stats").get_json()["job_count"] == 1
    assert _wait_for(lambda: not J._totals_refreshing)
    assert client.get("/api/stats").get_json()["job_count"] == 1

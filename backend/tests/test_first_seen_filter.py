"""Database tests for the ?first_seen=YYYY-MM-DD filter on GET /api/jobs and
GET /api/jobs/variant-counts (HyperPosting links: jobs our scraper first
saw on that day, UTC, from jobs.scraped_at).

Skipped unless SJH_TEST_DATABASE_URL points at a disposable database. Never
point this at production.
"""
import os
import sys
import uuid
from urllib.parse import quote

import pytest

psycopg2 = pytest.importorskip("psycopg2")

BASE_URL = os.environ.get("SJH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not BASE_URL, reason="SJH_TEST_DATABASE_URL not set")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (title, company, scraped_at in UTC)
JOBS = [
    ("Caregiver", "Care Co", "2026-11-25 03:00:00+00"),
    ("Caregiver", "Care Co", "2026-11-25 23:59:00+00"),
    ("Caregiver", "Care Co", "2026-11-26 00:01:00+00"),  # next UTC day
    ("Caregiver", "Care Co", "2026-11-18 10:00:00+00"),  # previous scrape
    ("Caregiver", "Startup Inc", "2026-11-25 05:00:00+00"),  # other segment
]


@pytest.fixture
def client(monkeypatch):
    schema = "t_" + uuid.uuid4().hex[:10]
    admin = psycopg2.connect(BASE_URL)
    admin.autocommit = True
    admin.cursor().execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    admin.cursor().execute("CREATE EXTENSION IF NOT EXISTS citext")
    admin.cursor().execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in BASE_URL else "?"
    url = f"{BASE_URL}{sep}options={quote(f'-csearch_path={schema},public')}"

    conn = psycopg2.connect(url)
    conn.autocommit = True
    cur = conn.cursor()
    with open(os.path.join(BACKEND_DIR, "db", "schema.sql"), encoding="utf-8") as f:
        cur.execute(f.read())
    ids = {}
    for name, ctype in (("Care Co", "healthcare"), ("Startup Inc", "funded")):
        cur.execute("INSERT INTO companies (name, company_type) VALUES (%s, %s) RETURNING id", (name, ctype))
        ids[name] = cur.fetchone()[0]
    for title, company, scraped_at in JOBS:
        cur.execute(
            "INSERT INTO jobs (company_id, title, scraped_at) VALUES (%s, %s, %s)",
            (ids[company], title, scraped_at),
        )

    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.syspath_prepend(BACKEND_DIR)
    for name in [m for m in sys.modules if m in ("app", "config") or m.startswith(("routes", "db"))]:
        del sys.modules[name]
    import app as app_module
    import routes.jobs as jobs_module

    monkeypatch.setattr(jobs_module, "_has_premium_access", lambda user_id: True)

    yield app_module.create_app().test_client()

    conn.close()
    admin.cursor().execute(f"DROP SCHEMA {schema} CASCADE")
    admin.close()


def _total(client, query):
    res = client.get(f"/api/jobs?title=caregiver{query}")
    assert res.status_code == 200, res.get_json()
    return res.get_json()["total_count"]


def test_first_seen_keeps_only_that_utc_day(client):
    assert _total(client, "&company_type=healthcare&first_seen=2026-11-25") == 2


def test_first_seen_combines_with_segment(client):
    # Without the segment filter, the funded-startup job on that day counts too.
    assert _total(client, "&first_seen=2026-11-25") == 3


def test_no_first_seen_means_no_date_filter(client):
    assert _total(client, "&company_type=healthcare") == 4


@pytest.mark.parametrize("bad", ["bad", "2026-13-01", "2026-11-25;DROP TABLE jobs", ""])
def test_bad_first_seen_is_ignored(client, bad):
    assert _total(client, f"&company_type=healthcare&first_seen={quote(bad)}") == 4


def test_variant_counts_respect_first_seen(client):
    res = client.get(
        "/api/jobs/variant-counts?variant_title=Caregiver&company_type=healthcare&first_seen=2026-11-25"
    )
    assert res.status_code == 200
    assert res.get_json()["counts"] == {"Caregiver": 2}

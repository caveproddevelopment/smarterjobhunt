"""Database tests for run_daily_cycle.py against a real Postgres. The scraper
and backfill subprocesses are faked. Skipped unless SJH_TEST_DATABASE_URL
points at a disposable database; never point this at production."""
import os
import uuid
from urllib.parse import quote

import pytest

psycopg2 = pytest.importorskip("psycopg2")

import run_daily_cycle as D

BASE_URL = os.environ.get("SJH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not BASE_URL, reason="SJH_TEST_DATABASE_URL not set")

DDL = """
CREATE TABLE companies (id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, company_type TEXT,
    extra_company_types TEXT[] NOT NULL DEFAULT '{}', listing_status TEXT DEFAULT 'active');
CREATE TABLE jobs (
    id SERIAL PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
    title TEXT NOT NULL, department TEXT, location TEXT,
    date_posted DATE NOT NULL DEFAULT CURRENT_DATE, source_url TEXT, raw_text TEXT,
    is_active BOOLEAN NOT NULL DEFAULT true, scraped_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE UNIQUE INDEX ON jobs (company_id, source_url) WHERE source_url IS NOT NULL;
CREATE TABLE jobs_staging (
    id SERIAL PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
    title TEXT NOT NULL, department TEXT, location TEXT,
    date_posted DATE NOT NULL DEFAULT CURRENT_DATE, source_url TEXT, raw_text TEXT,
    scraped_at TIMESTAMPTZ NOT NULL DEFAULT now(), batch_id UUID NOT NULL,
    review_status TEXT NOT NULL DEFAULT 'pending', reject_reason TEXT, promoted_at TIMESTAMPTZ);
CREATE TABLE description_fetch_failures (company_id INTEGER, source_url TEXT, last_error TEXT);
"""


@pytest.fixture(autouse=True)
def no_backend(monkeypatch):
    """Tests never reach a real backend; auto-promotion stays off unless a test sets a key.
    The real-browser start check is skipped unless a test exercises it."""
    monkeypatch.setattr(D.Cycle, "browser_check", lambda self: None)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("AUTO_PROMOTE", raising=False)
    monkeypatch.delenv("BACKEND_URL", raising=False)


@pytest.fixture
def db():
    schema = "t_" + uuid.uuid4().hex[:10]
    admin = psycopg2.connect(BASE_URL)
    admin.autocommit = True
    admin.cursor().execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in BASE_URL else "?"
    url = f"{BASE_URL}{sep}options={quote('-csearch_path=' + schema)}"
    conn = psycopg2.connect(url)
    conn.cursor().execute(DDL)
    conn.commit()
    yield url, conn
    conn.close()
    admin.cursor().execute(f"DROP SCHEMA {schema} CASCADE")
    admin.close()


RETRY_FILES = []      # (path, company names) of each --companies-file, as the scraper saw it


def fake_tools(conn, calls, scrape_results, envs=None):
    """scrape_results[n] = list of (company, url, text) rows scrape n adds.
    envs (optional) collects the PIPELINE_RUN_ID each scrape was given."""
    cur = conn.cursor()
    envs = envs if envs is not None else []

    def call(cmd, cwd=None, env=None):
        calls.append(cmd[1:])
        if env is not None:
            envs.append(env.get("PIPELINE_RUN_ID"))
        if "--companies-file" in cmd:            # read it now: it is removed afterwards
            path = cmd[cmd.index("--companies-file") + 1]
            RETRY_FILES.append((path, open(path, encoding="utf-8").read().split()))
        if cmd[1] == "run_ingestion_db_async.py":
            n = sum(1 for c in calls if c[0] == "run_ingestion_db_async.py")
            for name, url, text in scrape_results.get(n, []):
                cur.execute("INSERT INTO jobs_staging (company_id, title, source_url, raw_text, batch_id) "
                            "SELECT id, 'Engineer', %s, %s, %s FROM companies WHERE name=%s",
                            (url, text, str(uuid.uuid4()), name))
        else:  # backfill: fills every description except URLs containing 'nodesc'
            cur.execute("UPDATE jobs_staging SET raw_text = 'A real description of the job, '"
                        " || repeat('details ', 20) WHERE raw_text IS NULL AND source_url NOT LIKE '%%nodesc%%'")
        conn.commit()
        return 0
    return call


def test_full_cycle_stops_at_awaiting_approval(db, monkeypatch):
    url, conn = db
    cur = conn.cursor()
    cur.executemany("INSERT INTO companies (name, company_type) VALUES (%s, 'creative_jobs')",
                    [("A",), ("B",), ("C",), ("D",)])
    cur.execute("INSERT INTO companies (name, company_type) VALUES ('X', 'healthcare')")
    cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text) "
                "SELECT id, 'Old', 'a/live', 'x' FROM companies WHERE name='A'")
    # Stored before links were normalised; scraped again without the "?_=".
    cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text) "
                "SELECT id, 'Old', 'a/apploi?_=1702500000123', 'x' FROM companies WHERE name='A'")
    conn.commit()
    calls = []
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, calls, {
        1: [("A", "a/live", None), ("A", "a/new", None), ("A", "a/new", None), ("A", "a/menu", None),
            ("A", "a/apploi", None)],
        2: [("B", "b/1", None)],                     # B recovered on the 2nd scrape
        3: [("C", "c/nodesc", None)],                # C on the 3rd, but no description
    }))
    rc = D.main(["--company-type", "creative_jobs", "--database-url", url])
    assert rc == 0

    scrapes = [c for c in calls if c[0] == "run_ingestion_db_async.py"]
    assert len(scrapes) == 3
    assert "--companies-file" in scrapes[1] and "--companies-file" in scrapes[2]
    assert [names for _, names in RETRY_FILES[-2:]] == [["B", "C", "D"], ["C", "D"]]
    assert not any(os.path.exists(p) for p, _ in RETRY_FILES)      # cleaned up
    backfills = [c for c in calls if c[0] == "run_description_backfill.py"]
    assert len(backfills) == 2 and "--per-host" in backfills[1]

    cur.execute("SELECT status, step, stats FROM pipeline_runs")
    status, step, stats = cur.fetchone()
    assert (status, step) == ("awaiting_approval", "awaiting_approval")
    assert stats["zero_job_companies"] == ["D"]
    assert stats["final"]["ready_to_promote"] == 3          # a/new, a/menu, b/1
    cur.execute("SELECT source_url, review_status, reject_reason FROM jobs_staging ORDER BY id")
    rows = cur.fetchall()
    assert ("a/live", "rejected", "already in jobs") in rows
    assert ("a/apploi", "rejected", "already in jobs") in rows
    assert ("c/nodesc", "rejected", "no description after backfill") in rows
    assert sum(1 for r in rows if r[0] == "a/new" and r[1] == "approved") == 1
    # live site untouched
    cur.execute("SELECT count(*) FROM jobs")
    assert cur.fetchone()[0] == 2


def test_nothing_starts_while_a_batch_waits_for_approval(db, monkeypatch):
    url, conn = db
    cur = conn.cursor()
    cur.execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    calls = []
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, calls, {1: [("A", "a/1", None)]}))
    D.main(["--company-type", "funded", "--database-url", url])
    calls.clear()
    D.main(["--company-type", "funded", "--database-url", url])
    assert calls == []
    cur.execute("SELECT count(*) FROM pipeline_runs")
    assert cur.fetchone()[0] == 1        # no 'skipped' rows piling up every 10 minutes


def test_empty_first_scrape_marks_run_failed(db, monkeypatch):
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, [], {}))
    with pytest.raises(RuntimeError):
        D.main(["--company-type", "funded", "--database-url", url])
    cur = conn.cursor()
    cur.execute("SELECT status FROM pipeline_runs")
    assert cur.fetchone()[0] == "failed"


# ---------------------------------------------------------------- two types a day

import datetime as dt

UTC = dt.timezone.utc
THU = dt.date(2026, 12, 3)                 # a Thursday


def at_ist(day, hh, mm=0):
    """UTC datetime for an India wall-clock time."""
    return dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=D.IST).astimezone(UTC)


@pytest.fixture
def planned(db, monkeypatch):
    """Two companies per type; the fake scraper stages one new job per company each scrape 1."""
    url, conn = db
    cur = conn.cursor()
    for t in ("healthcare", "indianmajor", "funded", "midmarket"):
        cur.execute("INSERT INTO companies (name, company_type) VALUES (%s, %s)", (f"{t}-co", t))
    conn.commit()
    monkeypatch.setenv("DAILY_PLAN", "thu=healthcare+indianmajor;fri=funded+midmarket;sun=")
    monkeypatch.delenv("DAILY_PLAN_DATES", raising=False)
    monkeypatch.delenv("FIRST_RUN_AT", raising=False)
    calls = []

    def call(cmd, cwd=None, env=None):
        calls.append(cmd[1:])
        c = conn.cursor()
        if cmd[1] == "run_ingestion_db_async.py" and "--companies-file" not in cmd:
            t = cmd[cmd.index("--company-type") + 1]
            c.execute("INSERT INTO jobs_staging (company_id, title, source_url, batch_id) "
                      "SELECT id, 'Engineer', name || '/job', %s FROM companies WHERE company_type = %s",
                      (str(uuid.uuid4()), t))
        else:
            c.execute("UPDATE jobs_staging SET raw_text = 'A real description ' || repeat('text ', 30) "
                      "WHERE raw_text IS NULL")
        conn.commit()
        return 0
    monkeypatch.setattr(D.subprocess, "call", call)

    def tick(when):
        calls.clear()
        D.main(["--database-url", url], now=when)
        return [c[c.index("--company-type") + 1] for c in calls
                if c[0] == "run_ingestion_db_async.py" and "--companies-file" not in c]

    def approve():
        c = conn.cursor()
        c.execute("DELETE FROM jobs_staging")
        c.execute("UPDATE pipeline_runs SET status = 'promoted' WHERE status = 'awaiting_approval'")
        conn.commit()

    return conn, tick, approve


def test_first_type_waits_for_0930_ist(planned):
    conn, tick, approve = planned
    assert tick(at_ist(THU, 9, 20)) == []
    assert tick(at_ist(THU, 9, 30)) == ["healthcare"]


def test_second_type_starts_after_first_is_approved(planned):
    conn, tick, approve = planned
    assert tick(at_ist(THU, 9, 30)) == ["healthcare"]
    assert tick(at_ist(THU, 11, 0)) == []          # waiting for approval
    approve()
    assert tick(at_ist(THU, 13, 10)) == ["indianmajor"]
    approve()
    assert tick(at_ist(THU, 18, 0)) == []          # both done for today
    cur = conn.cursor()
    cur.execute("SELECT company_type, plan_date, plan_slot FROM pipeline_runs ORDER BY id")
    assert cur.fetchall() == [("healthcare", THU, 1), ("indianmajor", THU, 2)]


def test_discarded_first_still_starts_second(planned):
    conn, tick, approve = planned
    tick(at_ist(THU, 9, 30))
    c = conn.cursor()
    c.execute("DELETE FROM jobs_staging")
    c.execute("UPDATE pipeline_runs SET status = 'discarded'")
    conn.commit()
    assert tick(at_ist(THU, 10, 0)) == ["indianmajor"]


def test_late_approval_runs_yesterdays_second_before_todays_first(planned):
    conn, tick, approve = planned
    fri = THU + dt.timedelta(days=1)
    tick(at_ist(THU, 9, 30))                        # healthcare, approved only after midnight
    approve()
    assert tick(at_ist(fri, 0, 20)) == ["indianmajor"]   # Thursday's second type
    approve()
    assert tick(at_ist(fri, 0, 40)) == []           # Friday's first waits for 09:30
    assert tick(at_ist(fri, 9, 30)) == ["funded"]


def test_no_scraping_on_a_day_without_a_plan(planned):
    conn, tick, approve = planned
    sun = THU + dt.timedelta(days=3)
    assert tick(at_ist(sun, 10, 0)) == []


def test_one_off_date_replaces_weekly_plan(planned, monkeypatch):
    conn, tick, approve = planned
    monkeypatch.setenv("DAILY_PLAN_DATES", f"{THU.isoformat()}=funded+midmarket")
    assert tick(at_ist(THU, 9, 30)) == ["funded"]


def test_run_from_before_plan_tracking_counts_for_its_slot(planned):
    """Today's first type already ran under the old code (no plan_date): don't rerun it."""
    conn, tick, approve = planned
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS pipeline_runs (id SERIAL PRIMARY KEY, company_type TEXT NOT NULL, "
              "status TEXT NOT NULL, step TEXT, started_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
              "finished_at TIMESTAMPTZ, stats JSONB NOT NULL DEFAULT '{}'::jsonb, note TEXT, "
              "approved_at TIMESTAMPTZ, approved_by TEXT, result JSONB)")
    c.execute("INSERT INTO pipeline_runs (company_type, status, started_at) VALUES ('healthcare', 'promoted', %s)",
              (at_ist(THU, 9, 30),))
    conn.commit()
    assert tick(at_ist(THU, 12, 0)) == ["indianmajor"]


def test_parse_plan():
    assert D.parse_plan("mon=a+b; TUE = c ;sun=") == {"mon": ["a", "b"], "tue": ["c"], "sun": []}
    weekly = D.parse_plan(D.DEFAULT_PLAN)
    assert [len(weekly[d]) for d in D.DAYS] == [2, 2, 2, 2, 2, 2, 0]


# ---------------------------------------------------------------- always-on worker

def _cut_off(conn):
    """Simulate the worker being restarted mid-run: the run row stays 'running'."""
    c = conn.cursor()
    c.execute("UPDATE pipeline_runs SET status = 'running', step = 'scrape_1' WHERE status = 'awaiting_approval'")
    conn.commit()


def test_worker_restart_reruns_the_interrupted_slot(planned, monkeypatch):
    conn, tick, approve = planned
    tick(at_ist(THU, 9, 30))                     # healthcare starts...
    _cut_off(conn)                               # ...and the worker is restarted mid-run
    assert tick(at_ist(THU, 9, 50)) == []        # a stale 'running' row blocks plain checks
    url = conn.dsn
    monkeypatch.setattr(D.time, "sleep", lambda s: None)
    D.main(["--loop", "--max-ticks", "1", "--database-url", url], now=at_ist(THU, 10, 0))
    c = conn.cursor()
    c.execute("SELECT company_type, status, plan_slot FROM pipeline_runs ORDER BY id")
    rows = c.fetchall()
    assert rows[0][:2] == ("healthcare", "interrupted")
    assert rows[1] == ("healthcare", "awaiting_approval", 1)   # same slot ran again from the start
    c.execute("SELECT count(*) FROM jobs_staging")
    assert c.fetchone()[0] == 1                  # only the new run's rows, partial ones cleared


def test_slot_interrupted_twice_is_given_up(planned, monkeypatch):
    conn, tick, approve = planned
    monkeypatch.setattr(D.time, "sleep", lambda s: None)
    url = conn.dsn
    tick(at_ist(THU, 9, 30))
    for minute in (40, 50):
        _cut_off(conn)
        D.main(["--loop", "--max-ticks", "1", "--database-url", url], now=at_ist(THU, 9, minute))
    c = conn.cursor()
    c.execute("SELECT status FROM pipeline_runs ORDER BY id")
    statuses = [r[0] for r in c.fetchall()]
    # two interruptions -> healthcare counts as failed, so the second type started instead
    assert statuses[:2] == ["interrupted", "interrupted"]
    c.execute("SELECT company_type FROM pipeline_runs ORDER BY id DESC LIMIT 1")
    assert c.fetchone()[0] == "indianmajor"


def test_worker_keeps_checking_after_a_failed_run(db, monkeypatch):
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, [], {}))   # scrape stages nothing
    monkeypatch.setattr(D.time, "sleep", lambda s: None)
    monkeypatch.setenv("DAILY_PLAN", "thu=funded")
    assert D.main(["--loop", "--max-ticks", "2", "--database-url", url], now=at_ist(THU, 10, 0)) == 0
    c = conn.cursor()
    c.execute("SELECT status FROM pipeline_runs")
    assert [r[0] for r in c.fetchall()] == ["failed"]    # failed once, not retried in a loop


# ---- auto-promotion ----------------------------------------------------------

class FakeBackend:
    """Stands in for the backend's admin staging API: approve-all marks the run
    promoted and empties staging, as the real endpoint does."""
    def __init__(self, conn, fail=0):
        self.conn, self.fail, self.calls = conn, fail, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url.rsplit("/", 1)[-1], json, headers))
        if self.fail:
            self.fail -= 1
            raise D.requests.ConnectionError("backend down")
        cur = self.conn.cursor()
        status = "promoted" if url.endswith("/approve-all") else "discarded"
        cur.execute("UPDATE pipeline_runs SET status=%s WHERE id=%s", (status, json["run_id"]))
        cur.execute("DELETE FROM jobs_staging")
        self.conn.commit()
        return FakeResponse()


class FakeResponse:
    status_code = 200

    def json(self):
        return {"promoted": 3, "reactivated": 0, "deactivated": 0}


def run_statuses(conn):
    c = conn.cursor()
    c.execute("SELECT status FROM pipeline_runs WHERE status <> 'skipped' ORDER BY id")
    rows = [r[0] for r in c.fetchall()]
    conn.commit()           # don't sit in a transaction: the worker's DDL would wait on it
    return rows


def test_finished_run_is_promoted_automatically(db, monkeypatch):
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    backend = FakeBackend(conn)
    monkeypatch.setattr(D.requests, "post", backend.post)
    monkeypatch.setenv("ADMIN_API_KEY", "k")
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, [], {1: [("A", "a/1", None)]}))
    D.main(["--company-type", "funded", "--database-url", url])
    assert [c[0] for c in backend.calls] == ["approve-all"]
    assert backend.calls[0][1]["approved_by"] == "auto"
    assert backend.calls[0][2] == {"X-Admin-Key": "k"}
    assert run_statuses(conn) == ["promoted"]


def test_second_type_follows_without_waiting_for_anyone(planned, monkeypatch):
    conn, tick, _ = planned
    backend = FakeBackend(conn)
    monkeypatch.setattr(D.requests, "post", backend.post)
    monkeypatch.setenv("ADMIN_API_KEY", "k")
    assert tick(at_ist(THU, 9, 30)) == ["healthcare"]
    assert tick(at_ist(THU, 9, 40)) == ["indianmajor"]     # no one clicked anything
    assert tick(at_ist(THU, 9, 50)) == []                   # both done for today
    assert run_statuses(conn) == ["promoted", "promoted"]


def test_promotion_retried_when_backend_was_down(db, monkeypatch):
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    backend = FakeBackend(conn, fail=1)
    monkeypatch.setattr(D.requests, "post", backend.post)
    monkeypatch.setenv("ADMIN_API_KEY", "k")
    calls = []
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, calls, {1: [("A", "a/1", None)]}))
    D.main(["--company-type", "funded", "--database-url", url])
    assert run_statuses(conn) == ["awaiting_approval"]
    calls.clear()
    D.main(["--company-type", "funded", "--database-url", url])   # next check
    assert run_statuses(conn)[0] == "promoted"


def test_auto_promote_off_waits_for_admin(db, monkeypatch):
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    backend = FakeBackend(conn)
    monkeypatch.setattr(D.requests, "post", backend.post)
    monkeypatch.setenv("ADMIN_API_KEY", "k")
    monkeypatch.setenv("AUTO_PROMOTE", "0")
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, [], {1: [("A", "a/1", None)]}))
    D.main(["--company-type", "funded", "--database-url", url])
    assert backend.calls == []
    assert run_statuses(conn) == ["awaiting_approval"]


def test_failed_run_leftovers_are_discarded(db, monkeypatch):
    url, conn = db
    cur = conn.cursor()
    cur.execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    backend = FakeBackend(conn)
    monkeypatch.setattr(D.requests, "post", backend.post)
    monkeypatch.setenv("ADMIN_API_KEY", "k")
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, [], {1: [("A", "a/1", None)]}))
    monkeypatch.setattr(D.Cycle, "cleanup", lambda self: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        D.main(["--company-type", "funded", "--database-url", url])
    assert [c[0] for c in backend.calls] == ["discard"]
    cur.execute("SELECT count(*) FROM jobs_staging")
    assert cur.fetchone()[0] == 0


# ---- browser check and per-run statuses --------------------------------------

class FakeCompleted:
    def __init__(self, rc, err=""):
        self.returncode, self.stderr, self.stdout = rc, err, ""


def test_run_fails_before_scraping_when_the_browser_cannot_start(db, monkeypatch):
    """Run 26: no browser -> most companies 'found nothing' -> 7,677 jobs closed.
    Now the run stops before the first scrape and nothing is staged."""
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    conn.commit()
    monkeypatch.undo()                          # use the real browser_check
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    err = ("playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist at "
           "/root/.cache/ms-playwright/chromium_headless_shell-1255/chrome-linux/headless_shell")
    monkeypatch.setattr(D.subprocess, "run", lambda *a, **k: FakeCompleted(1, err))
    calls = []
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, calls, {1: [("A", "a/1", None)]}))
    with pytest.raises(RuntimeError, match="browser check failed"):
        D.main(["--company-type", "funded", "--database-url", url])
    assert calls == []                          # nothing scraped
    c = conn.cursor()
    c.execute("SELECT status, note FROM pipeline_runs")
    status, note = c.fetchone()
    conn.commit()
    assert status == "failed" and "Executable doesn't exist" in note
    c.execute("SELECT count(*) FROM jobs_staging")
    assert c.fetchone()[0] == 0


def test_browser_check_passes_when_chromium_starts(db, monkeypatch):
    url, conn = db
    monkeypatch.undo()
    seen = {}

    def fake_run(cmd, **kw):
        seen["code"] = cmd[2]
        return FakeCompleted(0)
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    cycle = D.Cycle.__new__(D.Cycle)
    cycle.browser_check()
    assert "chromium.launch" in seen["code"]


def test_each_scrape_is_told_its_run_id(db, monkeypatch):
    url, conn = db
    conn.cursor().execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded'), ('B', 'funded')")
    conn.commit()
    calls, envs = [], []
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, calls, {1: [("A", "a/1", None)]}, envs))
    D.main(["--company-type", "funded", "--database-url", url])
    c = conn.cursor()
    c.execute("SELECT id FROM pipeline_runs")
    run_id = c.fetchone()[0]
    conn.commit()
    assert envs and set(envs) == {str(run_id)}


def test_scraper_saves_statuses_per_run_and_upgrades_the_old_table(db, monkeypatch):
    """The first table layout (one row per company, emptied every run) is
    upgraded in place; each run then keeps its own rows."""
    import run_ingestion_db_async as R
    url, conn = db
    c = conn.cursor()
    c.execute("INSERT INTO companies (name, company_type) VALUES ('A', 'funded')")
    c.execute("DROP TABLE IF EXISTS scrape_company_status")
    c.execute("CREATE TABLE scrape_company_status (company_id INTEGER PRIMARY KEY, stage TEXT NOT NULL, "
              "failed BOOLEAN NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    conn.commit()
    for run_id, stage in (("7", "scrape_browser_error"), ("8", "ok_ats_api"), ("8", "ats_api_empty_board")):
        monkeypatch.setenv("PIPELINE_RUN_ID", run_id)
        R._save_status_to_db(conn, [{"company_name": "A", "stage": stage}])
    c.execute("SELECT run_id, stage, failed FROM scrape_company_status ORDER BY run_id")
    assert c.fetchall() == [(7, "scrape_browser_error", True), (8, "ats_api_empty_board", False)]
    conn.commit()


def test_link_check_opens_the_link_of_every_job_the_scrape_missed(db, monkeypatch):
    """Run 28 closed open jobs a website scrape missed. Now every live job the
    scrape didn't find (at a company whose scrape returned a list) gets its
    own link checked, recorded in job_link_checks for the backend to use."""
    url, conn = db
    cur = conn.cursor()
    cur.executemany("INSERT INTO companies (name, company_type) VALUES (%s, 'creative_jobs')",
                    [("A",), ("Down",)])
    for name, link in (("A", "a/live"), ("A", "a/missed?_=1702500000123"), ("Down", "d/1")):
        cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text) "
                    "SELECT id, 'Old', %s, 'x' FROM companies WHERE name=%s", (link, name))
    conn.commit()
    calls, envs = [], []
    tools = fake_tools(conn, calls, {1: [("A", "a/live", None), ("A", "a/new", None)]}, envs)

    def scrape_and_record(cmd, cwd=None, env=None):
        rc = tools(cmd, cwd, env)
        if cmd[1] == "run_ingestion_db_async.py":
            run_id = int(env["PIPELINE_RUN_ID"])
            cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) "
                        "SELECT %s, id, CASE name WHEN 'A' THEN 'ok_career_scrape' "
                        "ELSE 'website_unreachable' END, name <> 'A' FROM companies "
                        "ON CONFLICT DO NOTHING", (run_id,))
            conn.commit()
        return rc
    monkeypatch.setattr(D.subprocess, "call", scrape_and_record)
    checked = []

    def fake_check(link, title, session=None):
        checked.append(link)
        return "closed", 404, "http 404"
    monkeypatch.setattr(D, "check_link", fake_check)

    assert D.main(["--company-type", "creative_jobs", "--database-url", url]) == 0
    assert checked == ["a/missed?_=1702500000123"]      # not the listed job, not the failed company's
    cur.execute("SELECT r.id, r.stats FROM pipeline_runs r")
    run_id, stats = cur.fetchone()
    assert stats["link_check"] == {"jobs": 1, "closed": 1, "unclear_after_all_tries": 0,
                                   "passes": [{"pass": 1, "checked": 1, "closed": 1}]}
    cur.execute("SELECT j.source_url, k.result, k.http_status, k.checked_run "
                "FROM job_link_checks k JOIN jobs j ON j.id = k.job_id")
    assert cur.fetchall() == [("a/missed?_=1702500000123", "closed", 404, run_id)]
    cur.execute("SELECT count(*) FROM jobs WHERE is_active")
    assert cur.fetchone()[0] == 3                        # nothing closed here; the backend decides


def test_unclear_links_are_checked_three_times(db, monkeypatch):
    """Monte, 2026-12-15: a link that can't tell is checked again, up to 3
    times in all; only the still-unclear ones go round again. attempts records
    how many checks ran, so the backend can close the ones still unclear."""
    url, conn = db
    cur = conn.cursor()
    cur.execute("INSERT INTO companies (name, company_type) VALUES ('A', 'creative_jobs')")
    for link in ("a/listed", "a/flaky", "a/stuck", "a/dead"):
        cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text) "
                    "SELECT id, 'Old', %s, 'x' FROM companies WHERE name='A'", (link,))
    conn.commit()
    calls, envs = [], []
    tools = fake_tools(conn, calls, {1: [("A", "a/listed", None)]}, envs)

    def scrape_and_record(cmd, cwd=None, env=None):
        rc = tools(cmd, cwd, env)
        if cmd[1] == "run_ingestion_db_async.py":
            cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) "
                        "SELECT %s, id, 'ok_career_scrape', false FROM companies "
                        "ON CONFLICT DO NOTHING", (int(env["PIPELINE_RUN_ID"]),))
            conn.commit()
        return rc
    monkeypatch.setattr(D.subprocess, "call", scrape_and_record)
    monkeypatch.setattr(D, "LINK_CHECK_RETRY_WAIT", 0)
    monkeypatch.setattr(D, "LINK_CHECK_RENDER", False)
    seen = []

    def fake_check(link, title, session=None):
        seen.append(link)
        if link == "a/dead":
            return "closed", 404, "http 404"
        if link == "a/flaky" and seen.count(link) == 2:
            return "open", 200, "title on page"
        return "unclear", None, "Timeout"
    monkeypatch.setattr(D, "check_link", fake_check)

    assert D.main(["--company-type", "creative_jobs", "--database-url", url]) == 0
    assert sorted(seen) == ["a/dead", "a/flaky", "a/flaky", "a/stuck", "a/stuck", "a/stuck"]
    cur.execute("SELECT stats FROM pipeline_runs")
    lc = cur.fetchone()[0]["link_check"]
    assert (lc["jobs"], lc["closed"], lc["open"], lc["unclear"]) == (3, 1, 1, 1)
    assert [p["checked"] for p in lc["passes"]] == [3, 2, 1]
    cur.execute("SELECT j.source_url, k.result, k.attempts FROM job_link_checks k "
                "JOIN jobs j ON j.id = k.job_id ORDER BY 1")
    assert cur.fetchall() == [("a/dead", "closed", 1), ("a/flaky", "open", 2),
                              ("a/stuck", "unclear", 3)]


def test_browser_settles_what_a_plain_request_could_not(db, monkeypatch):
    """2026-12-17: a JavaScript page a plain request can't read is opened in
    a browser in the same pass (like the description backfill); a feed's own
    "unclear" (e.g. Workday 429) is not."""
    url, conn = db
    cur = conn.cursor()
    cur.execute("INSERT INTO companies (name, company_type) VALUES ('B', 'creative_jobs')")
    for link in ("b/listed", "b/js-open", "b/js-dead", "b/wd-busy"):
        cur.execute("INSERT INTO jobs (company_id, title, source_url, raw_text) "
                    "SELECT id, 'Old', %s, 'x' FROM companies WHERE name='B'", (link,))
    conn.commit()
    calls, envs = [], []
    tools = fake_tools(conn, calls, {1: [("B", "b/listed", None)]}, envs)

    def scrape_and_record(cmd, cwd=None, env=None):
        rc = tools(cmd, cwd, env)
        if cmd[1] == "run_ingestion_db_async.py":
            cur.execute("INSERT INTO scrape_company_status (run_id, company_id, stage, failed) "
                        "SELECT %s, id, 'ok_career_scrape', false FROM companies "
                        "ON CONFLICT DO NOTHING", (int(env["PIPELINE_RUN_ID"]),))
            conn.commit()
        return rc
    monkeypatch.setattr(D.subprocess, "call", scrape_and_record)
    monkeypatch.setattr(D, "LINK_CHECK_RETRY_WAIT", 0)
    monkeypatch.setattr(D, "check_link", lambda link, title, session=None:
                        ("unclear", 429, "workday api: http 429") if link == "b/wd-busy"
                        else ("unclear", 200, "title not on page"))
    rendered = []

    async def fake_render(rows, deadline, pages):
        rendered.append(sorted(r[2] for r in rows))
        return {r[0]: (("open", 200, "browser: title on page") if r[2] == "b/js-open"
                       else ("closed", 200, "browser: page says 'no longer available'")) for r in rows}
    monkeypatch.setattr(D, "render_checks", fake_render)

    assert D.main(["--company-type", "creative_jobs", "--database-url", url]) == 0
    assert rendered[0] == ["b/js-dead", "b/js-open"]          # never the Workday 429
    cur.execute("SELECT j.source_url, k.result, k.attempts FROM job_link_checks k "
                "JOIN jobs j ON j.id = k.job_id ORDER BY 1")
    assert cur.fetchall() == [("b/js-dead", "closed", 1), ("b/js-open", "open", 1),
                              ("b/wd-busy", "unclear", 3)]


def test_retry_file_left_by_another_user_does_not_break_the_run(db, monkeypatch):
    """Runs 36/37: a root-owned /tmp/daily_retry_2.txt from a console run made
    the worker fail with PermissionError. Retry files are now unique per run."""
    url, conn = db
    cur = conn.cursor()
    cur.executemany("INSERT INTO companies (name, company_type) VALUES (%s, 'funded')", [("A",), ("B",)])
    conn.commit()
    real_open = open

    def guarded_open(path, *a, **k):
        if str(path).startswith("/tmp/daily_retry_2") and "w" in (a[0] if a else k.get("mode", "r")):
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", guarded_open)
    calls = []
    monkeypatch.setattr(D.subprocess, "call", fake_tools(conn, calls, {1: [("A", "a/1", None)]}))
    assert D.main(["--company-type", "funded", "--database-url", url]) == 0
    retries = [c for c in calls if c[0] == "run_ingestion_db_async.py" and "--companies-file" in c]
    assert retries and all("/daily_retry_" in c[c.index("--companies-file") + 1] for c in retries)
    cur.execute("SELECT status FROM pipeline_runs")
    assert cur.fetchone()[0] != "failed"
    conn.commit()

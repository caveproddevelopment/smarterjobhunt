"""Daily scrape cycle: two company types a day, each promoted automatically when done.

Railway runs this as an always-on worker (no cron schedule):

    python run_daily_cycle.py --loop

It checks every 10 minutes (LOOP_SECONDS) whether there is anything to do, runs
it to the end, then goes back to checking. A cron schedule must not be used:
Railway starts a new container on every cron tick and stops the old one, which
cut long scrapes off. When the worker starts it marks any run left 'running'
(the worker was restarted or redeployed mid-run) as 'interrupted', clears its
partial rows from jobs_staging, and runs that slot again -- at most twice.

Each check decides whether there is anything to do:

  * a run is in progress, or a batch is in jobs_staging (waiting for approval,
    or leftovers to discard)                          -> exit, nothing to do
  * today's first type not started and it is past FIRST_RUN_AT (09:30 IST)
                                                      -> run the first type
  * today's first type approved (or discarded/failed) -> run the second type
  * yesterday's first type was approved after midnight and its second type
    never ran                                         -> run that first
  * otherwise                                         -> exit, nothing to do

With auto-promotion on (the default) a finished batch is promoted straight away,
so the second type of the day starts within ~10 minutes of the first finishing.

Without --loop it does a single check and exits (handy for a manual run).

Each run (recorded in pipeline_runs, so the admin panel can show where it is):

  1. scrape_1   normal scrape of every active company of the type
  2. scrape_2   rescrape the companies that got 0 jobs, slower
  3. scrape_3   rescrape the ones still at 0 jobs, slowest
  4. cleanup    reject junk titles, rows with no link, duplicates and jobs
                that are already live (staging only -- the live jobs table
                is not touched)
  5. backfill_1 fetch job descriptions
  6. backfill_2 retry the descriptions that failed: a slow pass for sites that
                rate-limited us, then text extraction for PDF / Word job ads
  7. finalize   approve rows with a real description, reject the rest, and
                set the run to 'awaiting_approval'

Then the batch is promoted: the worker calls the backend's
POST /api/admin/staging/approve-all -- the same step as the admin panel's
"Approve all & promote" button -- which reactivates returning jobs,
deactivates every job of the type the scrape did not find, promotes the
new jobs and empties jobs_staging. If that call fails (backend down, slow),
the run stays 'awaiting_approval' and the worker tries again on its next
check; the admin button still works too. A failed run's leftover rows in
jobs_staging are discarded the same way, so the next type can start.

Auto-promotion:
  LINK_CHECK_MAX    most job links checked per run (default 6000), oldest
                    misses first; LINK_CHECK_MINUTES time cap (default 45),
                    LINK_CHECK_WORKERS (12), LINK_CHECK_PER_HOST (2),
                    LINK_CHECK_PAUSE seconds between requests to a host (0.3)
  AUTO_PROMOTE      1 (default) to promote automatically; 0 to go back to
                    waiting for the admin panel's button
  ADMIN_API_KEY     the backend's admin key (in Railway, set it to the
                    reference ${{smarterjobhuntbackend.ADMIN_API_KEY}}).
                    Without it, batches wait for the admin panel as before.
  BACKEND_URL       default https://smarterjobhunt-production.up.railway.app

The plan (days are India days):
  DAILY_PLAN        weekly plan, e.g.
                    "mon=healthcare+indianmajor;tue=funded+midmarket;..."
                    (a day left out or empty = no scraping that day)
  DAILY_PLAN_DATES  one-off dates that replace the weekly plan, e.g.
                    "2026-12-04=fortune500+creative_jobs;2026-12-05="
  FIRST_RUN_AT      earliest start of a day's first type, IST (default 09:30)

Options:
    --loop               keep running: check every LOOP_SECONDS (default 600)
    --company-type X     run this type now, ignoring the plan (manual run)
    --max-workers N      concurrent companies in scrape 1 (default 10)
    --backfill-minutes   time cap for backfill 1 (default 240)
    --backfill2-minutes  time cap for backfill 2 (default 120)
"""
import argparse
import asyncio
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import psycopg2
import psycopg2.extras
import requests

from agent.company_source import company_type_db_values
from agent.link_check import check_link, render_checks, worth_rendering
from agent.url_normalize import JOB_URL_NORM_SQL

HERE = os.path.dirname(os.path.abspath(__file__))

# Link check (step after finalize): every live job the scrape didn't find, at
# companies whose scrape returned a list, has its own link opened. Keep
# RETURNED_STAGES and the job_link_checks table in step with
# backend/routes/staging.py.
RETURNED_STAGES = ("ok_ats_api", "ok_career_scrape", "ats_api_empty_board",
                   "ok_ats_api_partial", "ok_career_scrape_partial")
LINK_CHECK_MAX = int(os.environ.get("LINK_CHECK_MAX") or 6000)
LINK_CHECK_MINUTES = float(os.environ.get("LINK_CHECK_MINUTES") or 45)
LINK_CHECK_WORKERS = int(os.environ.get("LINK_CHECK_WORKERS") or 12)
LINK_CHECK_PER_HOST = int(os.environ.get("LINK_CHECK_PER_HOST") or 2)
LINK_CHECK_PAUSE = float(os.environ.get("LINK_CHECK_PAUSE") or 0.3)
# A link that can't tell is checked again, up to LINK_CHECK_TRIES times in all
# (only the still-unclear ones each pass), LINK_CHECK_RETRY_WAIT seconds apart,
# each retry pass capped at LINK_CHECK_RETRY_MINUTES. Still unclear after the
# last try -> the backend closes it ('link_unclear'). Keep LINK_CHECK_TRIES
# equal to the backend's (backend/routes/staging.py).
LINK_CHECK_TRIES = int(os.environ.get("LINK_CHECK_TRIES") or 3)
LINK_CHECK_RETRY_WAIT = float(os.environ.get("LINK_CHECK_RETRY_WAIT") or 60)
LINK_CHECK_RETRY_MINUTES = float(os.environ.get("LINK_CHECK_RETRY_MINUTES") or 20)
# Browser step (2026-12-17): links a plain request couldn't read are opened in
# headless Chromium each pass, like the description backfill does.
# LINK_CHECK_RENDER=0 turns it off; LINK_CHECK_RENDER_MINUTES caps it per pass.
LINK_CHECK_RENDER = (os.environ.get("LINK_CHECK_RENDER") or "1") != "0"
LINK_CHECK_RENDER_PAGES = int(os.environ.get("LINK_CHECK_RENDER_PAGES") or 4)
LINK_CHECK_RENDER_MINUTES = float(os.environ.get("LINK_CHECK_RENDER_MINUTES") or 30)
LINK_CHECKS_DDL = """
CREATE TABLE IF NOT EXISTS job_link_checks (
    job_id        INTEGER PRIMARY KEY,
    misses        INTEGER NOT NULL DEFAULT 0,
    last_miss_run INTEGER,
    result        TEXT,
    http_status   INTEGER,
    detail        TEXT,
    checked_run   INTEGER,
    checked_at    TIMESTAMPTZ,
    attempts      INTEGER NOT NULL DEFAULT 0
);
ALTER TABLE job_link_checks ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
"""
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT_PLAN = ("mon=healthcare+indianmajor;tue=funded+midmarket;wed=fortune500+creative_jobs;"
                "thu=healthcare+indianmajor;fri=funded+midmarket;sat=fortune500+creative_jobs;sun=")
# A slot counts as used once its run reaches any of these (a failed run is not retried
# automatically; run it by hand with --company-type if needed).
DONE_STATUSES = ("running", "awaiting_approval", "promoted", "discarded", "failed")
MAX_INTERRUPTS = 2

# Short text matching this is a placeholder, not a description. Same pattern
# as JUNK_DESCRIPTION_SQL in backend/routes/staging.py and
# agent/description_fetch.py -- keep them in sync.
JUNK_DESC = (
    r"^\W*(loading|please wait)\W*$|^\W*loading (job|jobs|content|page|details|data|position)"
    r"|enable javascript|javascript is (required|disabled)"
    r"|enable cookies|we use cookies|cookies? (policy|settings|preferences)"
    r"|page not found|\y404\y|access denied|just a moment|checking your browser"
    r"|^\W*(sign in|log in|apply now|click here|undefined|null|n/?a|error)\W*$"
)

# Menu, filter and pager text that is never a job title. Copy of
# JUNK_TITLE_RE in backend/routes/staging.py, which also checks it on old rows
# coming back (reactivation) -- keep the two identical.
JUNK_TITLE_RE = (
    r"^(apply now|apply|careers?|jobs?|job openings?|open positions?|current openings?|home|menu"
    r"|navigation|login|log in|sign in|search jobs?|view all jobs?|n/?a|null|undefined|lorem ipsum"
    r"|test|read more|learn more|click here|read (the )?full (job )?description"
    r"|view (job|details|job details|position|opening)|job details|more details|details"
    r"|see details|join our team"
    r"|all (brands?|locations?|categories|departments?|jobs|positions|openings|roles|teams|types)"
    r"|(see|show|view) all( (jobs|positions|openings|roles))?|filters?|clear (all|filters?)"
    r"|reset( filters?)?|sort by.*|(‹|«|<|>|»|›|\s)+|(‹+|«+|<+)? ?prev(ious)?( page)?"
    r"|next( page)? ?(›+|»+|>+)?|first( page)?|last( page)?|page \d+|\d{1,3})$"
)

RUNS_DDL = """
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id            SERIAL PRIMARY KEY,
    company_type  TEXT NOT NULL,
    status        TEXT NOT NULL,       -- running | awaiting_approval | promoted | discarded | failed | skipped
    step          TEXT,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    stats         JSONB NOT NULL DEFAULT '{}'::jsonb,
    note          TEXT,
    approved_at   TIMESTAMPTZ,
    approved_by   TEXT,
    result        JSONB
);
ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS plan_date DATE;
ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS plan_slot INTEGER;
"""


DEFAULT_BACKEND_URL = "https://smarterjobhunt-production.up.railway.app"
BROWSER_CHECK_TIMEOUT = 120

# Same definition as run_ingestion_db_async.py's STATUS_DDL (keep them in
# step). Migrates the first version of the table (one row per company,
# emptied every run) to one row per (run, company).
STATUS_DDL = """
CREATE TABLE IF NOT EXISTS scrape_company_status (
    run_id      INTEGER NOT NULL DEFAULT 0,
    company_id  INTEGER NOT NULL,
    stage       TEXT NOT NULL,
    failed      BOOLEAN NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, company_id)
);
DO $$ BEGIN
    -- Only alters (and locks) the table the first time, on the old layout.
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'scrape_company_status'::regclass
                   AND attname = 'run_id' AND NOT attisdropped) THEN
        ALTER TABLE scrape_company_status ADD COLUMN run_id INTEGER NOT NULL DEFAULT 0;
    END IF;
    IF (SELECT array_length(conkey, 1) FROM pg_constraint
        WHERE conrelid = 'scrape_company_status'::regclass AND contype = 'p') = 1 THEN
        ALTER TABLE scrape_company_status DROP CONSTRAINT scrape_company_status_pkey;
        ALTER TABLE scrape_company_status ADD PRIMARY KEY (run_id, company_id);
    END IF;
END $$;
"""
PROMOTE_TIMEOUT = 900      # seconds; a big batch takes a few minutes to promote


def log(msg):
    print(f"[daily] {msg}", flush=True)


def auto_promote_on():
    return (os.environ.get("AUTO_PROMOTE") or "1").strip().lower() not in ("0", "false", "no", "off")


def backend_post(path, body):
    """POST to the backend's admin staging API. Returns (status_code, json or text),
    or (None, reason) when it could not be called."""
    key = os.environ.get("ADMIN_API_KEY")
    if not key:
        return None, "ADMIN_API_KEY is not set on this service"
    base = (os.environ.get("BACKEND_URL") or DEFAULT_BACKEND_URL).rstrip("/")
    try:
        r = requests.post(f"{base}/api/admin/staging{path}", json=body,
                          headers={"X-Admin-Key": key}, timeout=PROMOTE_TIMEOUT)
    except requests.RequestException as e:
        return None, f"{type(e).__name__}: {e}"
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text[:300]


def settle_latest(conn):
    """Auto-promotion: promote the latest batch if it is waiting for approval, or
    discard the leftovers of a failed run, so the next type can start."""
    if not auto_promote_on():
        return
    try:
        _settle_latest(conn)
    except Exception as e:      # never let this hide a run's own error, or stop the worker
        conn.rollback()
        log(f"auto-promote check failed: {type(e).__name__}: {e}")


def _settle_latest(conn):
    cur = conn.cursor()
    cur.execute("""SELECT id, company_type, status FROM pipeline_runs
                   WHERE status <> 'skipped' ORDER BY id DESC LIMIT 1""")
    row = cur.fetchone()
    conn.commit()
    if not row:
        return
    run_id, ctype, status = row
    if status == "awaiting_approval":
        code, data = backend_post("/approve-all", {"run_id": run_id, "approved_by": "auto"})
        if code == 200:
            log(f"run #{run_id} ({ctype}) promoted automatically: {data.get('promoted')} new, "
                f"{data.get('reactivated')} reactivated, {data.get('deactivated')} deactivated")
        else:
            log(f"auto-promote of run #{run_id} ({ctype}) did not go through "
                f"({code or 'not sent'}: {data}); will try again on the next check")
    elif status == "failed":
        cur.execute("SELECT count(*) FROM jobs_staging")
        staged = cur.fetchone()[0]
        conn.commit()
        if staged:
            code, data = backend_post("/discard", {"run_id": run_id})
            if code == 200:
                log(f"failed run #{run_id} ({ctype}): discarded its {staged} leftover staging rows")
            else:
                log(f"could not discard failed run #{run_id}'s leftovers ({code or 'not sent'}: {data})")


class Cycle:
    def __init__(self, conn, company_type, args, plan_date=None, plan_slot=None):
        self.plan_date = plan_date
        self.plan_slot = plan_slot
        self.conn = conn
        self.cur = conn.cursor()
        self.type = company_type
        self.args = args
        self.run_id = None
        self.stats = {}

    # ---- bookkeeping -------------------------------------------------
    def one(self, q, params=None):
        self.cur.execute(q, params)
        return self.cur.fetchone()[0]

    def exec(self, label, q, params=None):
        self.cur.execute(q, params)
        n = self.cur.rowcount
        self.conn.commit()
        log(f"{label}: {n}")
        return n

    def start(self):
        # Per-company outcomes, one set of rows per run (same table as
        # STATUS_DDL in run_ingestion_db_async.py; the backend reads this
        # run's rows at approve-all). Kept as history, trimmed after 90 days.
        self.cur.execute(STATUS_DDL)
        self.cur.execute("DELETE FROM scrape_company_status WHERE updated_at < now() - interval '90 days'")
        self.cur.execute("INSERT INTO pipeline_runs (company_type, status, step, plan_date, plan_slot) "
                         "VALUES (%s, 'running', 'scrape_1', %s, %s) RETURNING id",
                         (self.type, self.plan_date, self.plan_slot))
        self.run_id = self.cur.fetchone()[0]
        self.conn.commit()
        slot = f" (slot {self.plan_slot} of {self.plan_date})" if self.plan_slot else " (manual run)"
        log(f"run #{self.run_id}: company type {self.type}{slot}")

    def save(self, step=None, status=None, note=None, finished=False):
        self.cur.execute(
            """UPDATE pipeline_runs SET stats = %s,
                   step = COALESCE(%s, step), status = COALESCE(%s, status),
                   note = COALESCE(%s, note),
                   finished_at = CASE WHEN %s THEN now() ELSE finished_at END
               WHERE id = %s""",
            (json.dumps(self.stats), step, status, note, finished, self.run_id))
        self.conn.commit()

    # ---- scraping ----------------------------------------------------
    def zero_job_companies(self):
        vals = company_type_db_values(self.type)
        self.cur.execute(
            """SELECT c.name FROM companies c
               WHERE COALESCE(c.listing_status, 'active') = 'active'
                 AND (c.company_type = ANY(%s) OR c.extra_company_types && %s::text[])
                 AND NOT EXISTS (SELECT 1 FROM jobs_staging s WHERE s.company_id = c.id)
               ORDER BY c.name""", (vals, vals))
        return [r[0] for r in self.cur.fetchall()]

    def scrape(self, n, workers, names=None):
        cmd = [sys.executable, "run_ingestion_db_async.py", "--company-type", self.type,
               "--max-workers", str(workers)]
        path = None
        if names is not None:
            # A fresh file for every retry, removed afterwards. A fixed name
            # (/tmp/daily_retry_2.txt) broke runs 36 and 37: a manual run
            # from the Railway console (root) left the file behind, and the
            # worker (user) wasn't allowed to overwrite it.
            fd, path = tempfile.mkstemp(prefix=f"daily_retry_{self.run_id}_{n}_", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(names) + "\n")
            cmd += ["--companies-file", path]
        log(f"scrape {n}: {' '.join(cmd[1:])}")
        try:
            # The scraper records each company's outcome against this run.
            rc = subprocess.call(cmd, cwd=HERE, env={**os.environ, "PIPELINE_RUN_ID": str(self.run_id)})
        finally:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        staged = self.one("SELECT count(*) FROM jobs_staging")
        zero = self.zero_job_companies()
        self.stats[f"scrape_{n}"] = {"exit_code": rc, "staged_rows_after": staged,
                                     "zero_job_companies_after": len(zero)}
        log(f"scrape {n} finished (exit {rc}): {staged} rows staged, "
            f"{len(zero)} companies still at 0 jobs")
        return rc, zero

    # ---- clean-up (staging only) -------------------------------------
    def cleanup(self):
        c = {}
        c["missing_or_malformed_title"] = self.exec("rejected: missing/malformed title", """
            UPDATE jobs_staging SET review_status='rejected', reject_reason='missing or malformed title'
            WHERE review_status='pending' AND (title IS NULL OR btrim(title)=''
                  OR char_length(btrim(title))<3 OR char_length(title)>200)""")
        c["junk_title"] = self.exec("rejected: junk/placeholder title", """
            UPDATE jobs_staging SET review_status='rejected', reject_reason='junk/placeholder title'
            WHERE review_status='pending' AND btrim(title) ~* %s""", (JUNK_TITLE_RE,))
        c["no_source_url"] = self.exec("rejected: no source_url", """
            UPDATE jobs_staging SET review_status='rejected', reject_reason='no source_url'
            WHERE review_status='pending' AND (source_url IS NULL OR btrim(source_url)='')""")
        # Links are compared after job_url_norm_v1() (tracking / cache-buster
        # parameters removed), the same way the backend matches them, so a
        # job stored as ".../1037164?_=1702..." is "already in jobs" when
        # scraped again as ".../1037164".
        self.cur.execute(JOB_URL_NORM_SQL)
        self.conn.commit()
        c["duplicate"] = self.exec("rejected: duplicate (same company + link)", """
            UPDATE jobs_staging s SET review_status='rejected', reject_reason='duplicate across staging'
            FROM (SELECT company_id, job_url_norm_v1(source_url) AS url, min(id) AS keep FROM jobs_staging
                  WHERE source_url IS NOT NULL GROUP BY 1, 2 HAVING count(*)>1) d
            WHERE s.company_id=d.company_id AND job_url_norm_v1(s.source_url)=d.url AND s.id<>d.keep
              AND s.review_status='pending'""")
        c["already_in_jobs"] = self.exec("rejected: already in jobs", """
            UPDATE jobs_staging s SET review_status='rejected', reject_reason='already in jobs'
            WHERE s.review_status='pending' AND EXISTS (SELECT 1 FROM jobs j
                  WHERE j.company_id=s.company_id
                    AND job_url_norm_v1(j.source_url)=job_url_norm_v1(s.source_url))""")
        c["pending_after_cleanup"] = self.one(
            "SELECT count(*) FROM jobs_staging WHERE review_status='pending'")
        self.stats["cleanup"] = c

    # ---- descriptions ------------------------------------------------
    def missing_descriptions(self):
        return self.one("""SELECT count(DISTINCT (company_id, source_url)) FROM jobs_staging
                           WHERE review_status='pending' AND source_url IS NOT NULL
                             AND (raw_text IS NULL OR btrim(raw_text)='')""")

    def backfill(self, n, extra):
        before = self.missing_descriptions()
        cmd = [sys.executable, "run_description_backfill.py", "--all-batches",
               "--limit", "100000"] + extra
        log(f"backfill {n}: {before} links need a description; {' '.join(cmd[1:])}")
        rc = subprocess.call(cmd, cwd=HERE)
        after = self.missing_descriptions()
        self.stats[f"backfill_{n}"] = {"exit_code": rc, "missing_before": before,
                                       "missing_after": after, "filled": before - after}
        log(f"backfill {n} finished (exit {rc}): filled {before - after}, still missing {after}")

    def documents(self):
        """PDF / Word job ads: the backfill only reads HTML pages."""
        try:
            import requests
            from pypdf import PdfReader
            import docx
            from agent.description_fetch import (is_junk_description, MIN_DESCRIPTION_CHARS,
                                                 PAGE_HEADERS)
        except Exception as e:
            log(f"document extraction skipped ({e})")
            return
        self.cur.execute("""
            SELECT DISTINCT s.company_id, s.source_url FROM jobs_staging s
            LEFT JOIN description_fetch_failures f
              ON f.company_id = s.company_id AND f.source_url = s.source_url
            WHERE s.review_status='pending' AND s.source_url IS NOT NULL
              AND (s.raw_text IS NULL OR btrim(s.raw_text)='')
              AND (f.last_error LIKE 'not_html%%'
                   OR lower(split_part(s.source_url, '?', 1)) ~ '\\.(pdf|docx)$')""")
        rows = self.cur.fetchall()
        stats = Counter()
        for cid, url in rows:
            try:
                r = requests.get(url, headers=PAGE_HEADERS, timeout=45, allow_redirects=True)
                if r.status_code != 200:
                    stats["http_error"] += 1
                    continue
                ct = r.headers.get("Content-Type", "").lower()
                data, low = r.content, url.lower().split("?")[0]
                if "pdf" in ct or data[:4] == b"%PDF" or low.endswith(".pdf"):
                    text = "\n".join((p.extract_text() or "")
                                     for p in PdfReader(io.BytesIO(data)).pages[:15])
                elif "wordprocessingml" in ct or low.endswith(".docx"):
                    text = "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
                else:
                    stats["not_a_document"] += 1
                    continue
                lines = (" ".join(l.split()) for l in text.splitlines())
                text = "\n".join(l for l in lines if l).strip()
                if len(text) < MIN_DESCRIPTION_CHARS or is_junk_description(text):
                    stats["too_short_or_scanned"] += 1
                    continue
                self.cur.execute("""UPDATE jobs_staging SET raw_text=%s
                                    WHERE company_id=%s AND source_url=%s
                                      AND (raw_text IS NULL OR btrim(raw_text)='')""", (text, cid, url))
                self.cur.execute("DELETE FROM description_fetch_failures "
                                 "WHERE company_id=%s AND source_url=%s", (cid, url))
                self.conn.commit()
                stats["filled"] += 1
            except Exception as e:
                self.conn.rollback()
                stats["error " + type(e).__name__] += 1
        self.stats["documents"] = {"tried": len(rows), **stats}
        log(f"documents: tried {len(rows)}, {dict(stats)}")

    # ---- finalize ----------------------------------------------------
    def finalize(self):
        approved = self.exec("approved (real description)", """
            UPDATE jobs_staging SET review_status='approved'
            WHERE review_status='pending' AND raw_text IS NOT NULL AND btrim(raw_text)<>''
              AND NOT (char_length(btrim(raw_text))<100 AND raw_text ~* %s)""", (JUNK_DESC,))
        rejected = self.exec("rejected: no usable description", """
            UPDATE jobs_staging SET review_status='rejected', reject_reason='no description after backfill'
            WHERE review_status='pending'""")
        self.cur.execute("""SELECT coalesce(reject_reason, review_status), count(*)
                            FROM jobs_staging GROUP BY 1 ORDER BY 2 DESC""")
        self.stats["final"] = {
            "staged_rows": self.one("SELECT count(*) FROM jobs_staging"),
            "companies_with_jobs": self.one("SELECT count(DISTINCT company_id) FROM jobs_staging"),
            "ready_to_promote": approved,
            "no_description": rejected,
            "breakdown": {k: v for k, v in self.cur.fetchall()},
        }

    # ---- link check --------------------------------------------------
    def link_check(self):
        """Open the link of every live job this scrape didn't find, at
        companies whose scrape returned a list, and record whether the
        posting is still open (job_link_checks). Links that can't tell are
        checked again, up to LINK_CHECK_TRIES times in all. The backend closes
        a job when its link says closed, when it is still unclear after every
        try, or when it isn't listed on 2 scrapes in a row and its link didn't
        show it open. Same company scope and link
        matching as the backend's COMPANY_STATS_CTE (backend/routes/staging.py)."""
        self.cur.execute(LINK_CHECKS_DDL)
        self.conn.commit()
        self.cur.execute("""
            SELECT j.id, j.title, j.source_url
            FROM jobs j
            JOIN scrape_company_status o ON o.company_id = j.company_id AND o.run_id = %s
            LEFT JOIN job_link_checks k ON k.job_id = j.id
            WHERE j.is_active AND o.stage = ANY(%s)
              AND coalesce(k.checked_run, 0) <> %s
              AND NOT EXISTS (SELECT 1 FROM jobs_staging s
                              WHERE s.company_id = j.company_id AND s.source_url IS NOT NULL
                                AND job_url_norm_v1(s.source_url) = job_url_norm_v1(j.source_url))
            ORDER BY coalesce(k.misses, 0) DESC, j.id
            LIMIT %s""", (self.run_id, list(RETURNED_STAGES), self.run_id, LINK_CHECK_MAX))
        rows = self.cur.fetchall()
        log(f"link check: {len(rows)} jobs the scrape didn't find")
        host_locks = defaultdict(lambda: threading.Semaphore(LINK_CHECK_PER_HOST))
        local = threading.local()
        final = {}            # job id -> result of its last check
        passes = []
        pending = rows
        for attempt in range(1, LINK_CHECK_TRIES + 1):
            if not pending:
                break
            if attempt > 1:
                log(f"link check: pass {attempt} for {len(pending)} unclear links "
                    f"(after {LINK_CHECK_RETRY_WAIT:.0f}s)")
                time.sleep(LINK_CHECK_RETRY_WAIT)
            minutes = LINK_CHECK_MINUTES if attempt == 1 else LINK_CHECK_RETRY_MINUTES
            deadline = time.time() + minutes * 60

            def one(row, deadline=deadline):
                jid, title, url = row
                if time.time() > deadline:
                    return jid, None
                if not hasattr(local, "s"):
                    local.s = requests.Session()
                with host_locks[(urlparse(url or "").hostname or "").lower()]:
                    res = check_link(url, title, local.s)
                    time.sleep(LINK_CHECK_PAUSE)
                return jid, res

            pc = Counter()
            unclear_ids = set()
            got = {}
            with ThreadPoolExecutor(max_workers=LINK_CHECK_WORKERS) as pool:
                for jid, res in pool.map(one, pending):
                    if res is None:
                        pc["not checked (time budget)"] += 1
                    else:
                        got[jid] = res
            # Browser step for what a plain request couldn't read.
            to_render = [r for r in pending if r[0] in got and worth_rendering(got[r[0]][0], got[r[0]][2])]
            if LINK_CHECK_RENDER and to_render:
                log(f"link check pass {attempt}: opening {len(to_render)} unclear links in a browser")
                rendered = asyncio.run(render_checks(
                    to_render, time.time() + LINK_CHECK_RENDER_MINUTES * 60, LINK_CHECK_RENDER_PAGES))
                pc["browser opened"] = len(rendered)
                pc["browser settled"] = sum(1 for v in rendered.values() if v[0] != "unclear")
                got.update(rendered)
            for jid, (result, status, detail) in got.items():
                pc[result] += 1
                final[jid] = result
                if result == "unclear":
                    unclear_ids.add(jid)
                # attempts = how many checks this run; the backend closes
                # a job still "unclear" after LINK_CHECK_TRIES of them.
                self.cur.execute("""
                    INSERT INTO job_link_checks (job_id, result, http_status, detail,
                                                 checked_run, checked_at, attempts)
                    VALUES (%s, %s, %s, %s, %s, now(), %s)
                    ON CONFLICT (job_id) DO UPDATE SET result = EXCLUDED.result,
                        http_status = EXCLUDED.http_status, detail = EXCLUDED.detail,
                        checked_run = EXCLUDED.checked_run, checked_at = EXCLUDED.checked_at,
                        attempts = EXCLUDED.attempts""",
                                 (jid, result, status, (detail or "")[:300], self.run_id, attempt))
            self.conn.commit()
            passes.append({"pass": attempt, "checked": len(pending), **pc})
            log(f"link check pass {attempt}: {dict(pc)}")
            pending = [r for r in pending if r[0] in unclear_ids]
        counts = Counter(final.values())
        counts["not checked (time budget)"] = len(rows) - len(final)
        if not counts["not checked (time budget)"]:
            del counts["not checked (time budget)"]
        self.stats["link_check"] = {"jobs": len(rows), **counts,
                                    "unclear_after_all_tries": counts.get("unclear", 0),
                                    "passes": passes}
        log(f"link check: {dict(counts)}")

    def browser_check(self):
        """Launch the scraper's browser once before scraping anything. If it
        can't start (missing executable, broken build), fail the run here:
        with no browser most companies "find" nothing, and run 26 closed
        7,677 live jobs that way."""
        code = ("import asyncio\n"
                "from playwright.async_api import async_playwright\n"
                "async def main():\n"
                "    async with async_playwright() as p:\n"
                "        b = await p.chromium.launch(headless=True)\n"
                "        page = await b.new_page()\n"
                "        await page.set_content('<p>ok</p>')\n"
                "        await b.close()\n"
                "asyncio.run(main())\n")
        try:
            r = subprocess.run([sys.executable, "-c", code], cwd=HERE, capture_output=True,
                               text=True, timeout=BROWSER_CHECK_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"browser check: Chromium did not start within {BROWSER_CHECK_TIMEOUT}s")
        if r.returncode != 0:
            last = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
            raise RuntimeError("browser check failed, nothing scraped: " + " | ".join(last)[:400])
        log("browser check: Chromium starts")

    def run(self):
        a = self.args
        self.start()
        try:
            self.browser_check()
            rc, zero = self.scrape(1, a.max_workers)
            if self.one("SELECT count(*) FROM jobs_staging") == 0:
                raise RuntimeError(f"scrape 1 staged no jobs (exit code {rc})")
            for n, workers in ((2, max(1, a.max_workers // 3)), (3, 2)):
                self.save(step=f"scrape_{n}")
                if not zero:
                    log(f"scrape {n} skipped: every company returned jobs")
                    break
                _, zero = self.scrape(n, workers, zero)
            self.stats["zero_job_companies"] = zero[:500]
            self.save(step="cleanup")
            self.cleanup()
            self.save(step="backfill_1")
            self.backfill(1, ["--max-minutes", str(a.backfill_minutes)])
            self.save(step="backfill_2")
            if self.missing_descriptions():
                self.backfill(2, ["--max-minutes", str(a.backfill2_minutes),
                                  "--per-host", "1", "--concurrency", "4"])
                self.documents()
            else:
                log("backfill 2 skipped: nothing missing")
            self.save(step="finalize")
            self.finalize()
            self.save(step="link_check")
            self.link_check()
            self.save(step="awaiting_approval", status="awaiting_approval", finished=True)
            log(f"run #{self.run_id} done: {self.stats['final']['ready_to_promote']} jobs ready to promote")
        except Exception as e:
            self.conn.rollback()
            self.stats["error"] = "".join(traceback.format_exception_only(type(e), e)).strip()
            self.save(status="failed", note=self.stats["error"], finished=True)
            log(f"run #{self.run_id} FAILED: {self.stats['error']}")
            raise


def parse_plan(text):
    """'mon=a+b;tue=c' -> {'mon': ['a', 'b'], 'tue': ['c']} (keys lower-cased)."""
    plan = {}
    for part in (text or "").replace("\n", ";").split(";"):
        if "=" not in part:
            continue
        key, _, val = part.partition("=")
        plan[key.strip().lower()] = [t.strip() for t in val.split("+") if t.strip()]
    return plan


def plan_for(day, weekly, dates):
    """Company types planned for an India date: a one-off date entry wins over the weekly plan."""
    if day.isoformat() in dates:
        return dates[day.isoformat()]
    return weekly.get(DAYS[day.weekday()], [])


def slot_status(cur, day, slot, ctype):
    """Status of the run that used this slot, or None. Runs from before plan tracking (no
    plan_date) count when they were of the same type and started that India day. A slot
    interrupted MAX_INTERRUPTS times counts as 'failed' so it isn't retried forever."""
    cur.execute(
        """SELECT status FROM pipeline_runs
           WHERE status = ANY(%s)
             AND ((plan_date = %s AND plan_slot = %s)
                  OR (plan_date IS NULL AND company_type = %s
                      AND (started_at AT TIME ZONE 'Asia/Kolkata')::date = %s))
           ORDER BY id DESC LIMIT 1""",
        (list(DONE_STATUSES), day, slot, ctype, day))
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute("""SELECT count(*) FROM pipeline_runs
                   WHERE status = 'interrupted' AND plan_date = %s AND plan_slot = %s""",
                (day, slot))
    return "failed" if cur.fetchone()[0] >= MAX_INTERRUPTS else None


def recover_interrupted(conn):
    """Worker start-up: a run still 'running' was cut off (only one worker runs, so
    nothing else can be running it). Mark it interrupted and clear its partial batch,
    so its slot runs again from the start."""
    cur = conn.cursor()
    cur.execute("""UPDATE pipeline_runs
                   SET status = 'interrupted', finished_at = now(),
                       note = 'stopped before finishing (the scraper was restarted); will run again'
                   WHERE status = 'running' RETURNING id, company_type""")
    runs = cur.fetchall()
    if runs:
        cur.execute("DELETE FROM jobs_staging")
        cleared = cur.rowcount
        log(f"recovered interrupted run(s) {', '.join(f'#{i} ({t})' for i, t in runs)}; "
            f"cleared {cleared} partial staging rows")
    conn.commit()
    return runs


def busy_reason(cur):
    """Why nothing may start now (a run in progress, or a batch in staging), or None."""
    cur.execute("""SELECT id, company_type FROM pipeline_runs
                   WHERE status = 'running' AND started_at > now() - interval '30 hours'
                   ORDER BY id DESC LIMIT 1""")
    row = cur.fetchone()
    if row:
        return f"run #{row[0]} ({row[1]}) is still running"
    cur.execute("SELECT count(*) FROM jobs_staging")
    staged = cur.fetchone()[0]
    if staged:
        cur.execute("""SELECT id, company_type, status FROM pipeline_runs
                       WHERE status IN ('awaiting_approval', 'failed', 'running')
                       ORDER BY id DESC LIMIT 1""")
        row = cur.fetchone()
        if row and row[2] == "awaiting_approval":
            return f"run #{row[0]} ({row[1]}) is waiting for approval"
        return f"jobs_staging has {staged} rows from an unfinished run -- discard them in the admin panel"
    return None


def next_slot(cur, now_ist, weekly, dates, first_run_at):
    """(date, slot, company_type) to run now, or None.

    Yesterday's second type comes first when yesterday's first type was dealt with
    (its approval came after midnight). Today's first type waits for first_run_at;
    the second waits for the first to be approved, discarded or failed (busy_reason
    already holds it back while that batch is in staging)."""
    today = now_ist.date()
    yesterday = today - datetime.timedelta(days=1)
    for day in (yesterday, today):
        types = plan_for(day, weekly, dates)
        for slot, ctype in enumerate(types, start=1):
            if slot_status(cur, day, slot, ctype):
                continue
            if slot == 1:
                if day == yesterday:
                    break              # yesterday never started: don't catch up a whole day
                if now_ist.time() < first_run_at:
                    return None
                return day, 1, ctype
            prev = slot_status(cur, day, slot - 1, types[slot - 2])
            if prev in ("promoted", "discarded", "failed"):
                return day, slot, ctype
            break
    return None


def tick(args, now=None):
    """One check: start whatever is due (and run it to the end), or do nothing."""
    conn = psycopg2.connect(args.database_url)
    try:
        cur = conn.cursor()
        cur.execute(RUNS_DDL)
        conn.commit()

        settle_latest(conn)                     # a batch left waiting (e.g. backend was down)
        reason = busy_reason(cur)
        if reason:
            log(f"nothing to start: {reason}")
            return

        if args.company_type:                   # manual run: ignore the plan
            try:
                Cycle(conn, args.company_type, args).run()
            finally:
                settle_latest(conn)
            return

        weekly = parse_plan(os.environ.get("DAILY_PLAN") or DEFAULT_PLAN)
        dates = parse_plan(os.environ.get("DAILY_PLAN_DATES", ""))
        hh, _, mm = (os.environ.get("FIRST_RUN_AT") or "09:30").partition(":")
        first_run_at = datetime.time(int(hh), int(mm or 0))
        now_ist = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(IST)

        pick = next_slot(cur, now_ist, weekly, dates, first_run_at)
        if not pick:
            log(f"nothing to start at {now_ist:%a %Y-%m-%d %H:%M} IST "
                f"(today's plan: {' + '.join(plan_for(now_ist.date(), weekly, dates)) or 'no scraping'})")
            return
        day, slot, ctype = pick
        try:
            Cycle(conn, ctype, args, plan_date=day, plan_slot=slot).run()
        finally:
            settle_latest(conn)
    finally:
        conn.close()


def main(argv=None, now=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--loop", action="store_true")
    p.add_argument("--company-type", default=None)
    p.add_argument("--max-workers", type=int, default=10)
    p.add_argument("--backfill-minutes", type=float, default=240)
    p.add_argument("--backfill2-minutes", type=float, default=120)
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    p.add_argument("--max-ticks", type=int, default=0, help=argparse.SUPPRESS)  # tests
    args = p.parse_args(argv)

    if not args.loop:
        tick(args, now)
        return 0

    every = float(os.environ.get("LOOP_SECONDS") or 600)
    conn = psycopg2.connect(args.database_url)
    try:
        conn.cursor().execute(RUNS_DDL)
        conn.commit()
        recover_interrupted(conn)
    finally:
        conn.close()
    log(f"worker started: checking every {every:g}s")
    ticks = 0
    while True:
        try:
            tick(args, now)
        except Exception as e:          # a failed run is recorded in pipeline_runs; keep going
            log(f"check failed: {type(e).__name__}: {e}")
        ticks += 1
        if args.max_ticks and ticks >= args.max_ticks:
            return 0
        time.sleep(every)


if __name__ == "__main__":
    sys.exit(main())

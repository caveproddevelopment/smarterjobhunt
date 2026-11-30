"""Daily scrape cycle: one company type per day, stopped before promotion.

Railway cron runs this once a day:

    python run_daily_cycle.py

Steps (each one is recorded in the pipeline_runs table, so the admin panel
can show where a run is):

  1. scrape_1   normal scrape of every active company of today's type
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

Nothing changes on the live site until an admin clicks "Approve all &
promote" (POST /api/admin/staging/approve-all), which reactivates returning
jobs, deactivates jobs that are gone, promotes the new jobs and empties
jobs_staging. If the previous batch is still waiting for approval, today's
run is skipped so two batches never mix.

Options:
    --company-type X     scrape this type instead of today's rotation slot
    --max-workers N      concurrent companies in scrape 1 (default 10)
    --backfill-minutes   time cap for backfill 1 (default 240)
    --backfill2-minutes  time cap for backfill 2 (default 120)

The rotation can be overridden with the DAILY_ROTATION env var: seven
comma-separated company types, Monday first.
"""
import argparse
import datetime
import io
import json
import os
import subprocess
import sys
import time
import traceback
from collections import Counter

import psycopg2
import psycopg2.extras

from agent.company_source import company_type_db_values

HERE = os.path.dirname(os.path.abspath(__file__))
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# Monday first (datetime.weekday() order).
DEFAULT_ROTATION = ["fortune500", "healthcare", "indianmajor", "creative_jobs",
                    "funded", "midmarket", "midsize"]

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
"""


def log(msg):
    print(f"[daily] {msg}", flush=True)


class Cycle:
    def __init__(self, conn, company_type, args):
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
        self.cur.execute("INSERT INTO pipeline_runs (company_type, status, step) "
                         "VALUES (%s, 'running', 'scrape_1') RETURNING id", (self.type,))
        self.run_id = self.cur.fetchone()[0]
        self.conn.commit()
        log(f"run #{self.run_id}: company type {self.type}")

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
        if names is not None:
            path = f"/tmp/daily_retry_{n}.txt"
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(names) + "\n")
            cmd += ["--companies-file", path]
        log(f"scrape {n}: {' '.join(cmd[1:])}")
        rc = subprocess.call(cmd, cwd=HERE)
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
        c["junk_title"] = self.exec("rejected: junk/placeholder title", r"""
            UPDATE jobs_staging SET review_status='rejected', reject_reason='junk/placeholder title'
            WHERE review_status='pending'
              AND btrim(title) ~* '^(apply now|apply|careers?|jobs?|job openings?|open positions?|current openings?|home|menu|navigation|login|log in|sign in|search jobs?|view all jobs?|n/?a|null|undefined|lorem ipsum|test|read more|learn more|click here)$'""")
        c["no_source_url"] = self.exec("rejected: no source_url", """
            UPDATE jobs_staging SET review_status='rejected', reject_reason='no source_url'
            WHERE review_status='pending' AND (source_url IS NULL OR btrim(source_url)='')""")
        c["duplicate"] = self.exec("rejected: duplicate (same company + link)", """
            UPDATE jobs_staging s SET review_status='rejected', reject_reason='duplicate across staging'
            FROM (SELECT company_id, source_url, min(id) AS keep FROM jobs_staging
                  WHERE source_url IS NOT NULL GROUP BY company_id, source_url HAVING count(*)>1) d
            WHERE s.company_id=d.company_id AND s.source_url=d.source_url AND s.id<>d.keep
              AND s.review_status='pending'""")
        c["already_in_jobs"] = self.exec("rejected: already in jobs", """
            UPDATE jobs_staging s SET review_status='rejected', reject_reason='already in jobs'
            WHERE s.review_status='pending' AND EXISTS (SELECT 1 FROM jobs j
                  WHERE j.company_id=s.company_id AND j.source_url=s.source_url)""")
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

    def run(self):
        a = self.args
        self.start()
        try:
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
            self.save(step="awaiting_approval", status="awaiting_approval", finished=True)
            log(f"run #{self.run_id} done: {self.stats['final']['ready_to_promote']} jobs ready, "
                "waiting for approval in the admin panel")
        except Exception as e:
            self.conn.rollback()
            self.stats["error"] = "".join(traceback.format_exception_only(type(e), e)).strip()
            self.save(status="failed", note=self.stats["error"], finished=True)
            log(f"run #{self.run_id} FAILED: {self.stats['error']}")
            raise


def pick_type(override):
    if override:
        return override
    rotation = [t.strip() for t in os.environ.get("DAILY_ROTATION", "").split(",") if t.strip()]
    if len(rotation) != 7:
        rotation = DEFAULT_ROTATION
    return rotation[datetime.datetime.now(IST).weekday()]


def skip_reason(cur):
    """Why today's run must not start, or None."""
    cur.execute("SELECT count(*) FROM jobs_staging")
    staged = cur.fetchone()[0]
    cur.execute("""SELECT id, company_type, status, started_at FROM pipeline_runs
                   WHERE status IN ('running', 'awaiting_approval', 'failed')
                   ORDER BY id DESC LIMIT 1""")
    last = cur.fetchone()
    if last and last[2] == "running" and last[3] > datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=30):
        return f"run #{last[0]} ({last[1]}) is still running"
    if staged:
        if last and last[2] == "awaiting_approval":
            return (f"run #{last[0]} ({last[1]}) is still waiting for approval -- "
                    "approve or discard it in the admin panel")
        return (f"jobs_staging still has {staged} rows from an unfinished run -- "
                "discard them in the admin panel")
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--company-type", default=None)
    p.add_argument("--max-workers", type=int, default=10)
    p.add_argument("--backfill-minutes", type=float, default=240)
    p.add_argument("--backfill2-minutes", type=float, default=120)
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    args = p.parse_args(argv)

    conn = psycopg2.connect(args.database_url)
    cur = conn.cursor()
    cur.execute(RUNS_DDL)
    conn.commit()

    ctype = pick_type(args.company_type)
    reason = skip_reason(cur)
    if reason:
        cur.execute("""INSERT INTO pipeline_runs (company_type, status, note, finished_at)
                       VALUES (%s, 'skipped', %s, now())""", (ctype, reason))
        conn.commit()
        log(f"skipped {ctype}: {reason}")
        return 0
    Cycle(conn, ctype, args).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

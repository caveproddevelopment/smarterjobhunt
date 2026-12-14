#!/usr/bin/env python3
"""
Async SJH.com Ingestion Agent — Railway scheduled-run entrypoint (async version).

Same as run_ingestion_db.py but uses async_ingestion_orchestrator.py instead,
which eliminates Playwright greenlet sync-to-async issues by using pure asyncio.
This is the recommended entry point for Railway deployments.

Writes scraped jobs into the `jobs_staging` landing table (see
agent/job_sink.py's StagingJobSink and backend/routes/staging.py),
tagged with one uuid.uuid4() batch_id per run, in sequential chunks of
--batch-size companies at a time (default 500) — see
async_ingestion_orchestrator.py's module docstring for why.

jobs_staging is NOT cleared before a run by default (changed 2026-09-10
— it used to be, unconditionally). Rows accumulate across runs until
you explicitly wipe it with --clear-staging, or promote what you want
to keep via /api/admin/staging/promote. Jobs not seen in a run are no longer closed
out (is_active stays as it was, changed 2026-11-16); new/updated
listings only reach the live `jobs` table (and the backend API /
frontend search) once a batch is cleaned and promoted.

Pass --auto-clean and/or --auto-promote to call the backend's
staging-review endpoints for this batch once ingestion finishes:
  --auto-clean    POST /api/admin/staging/clean   (rule-based auto
                   approve/reject pass — see routes/staging.py)
  --auto-promote  POST /api/admin/staging/promote (implies --auto-clean;
                   only ever touches rows already 'approved', so it's
                   safe to run unattended even with manual review still
                   in the mix — anything left 'pending' just sits there
                   untouched until someone reviews it, or a later
                   --auto-promote call picks it up)
Both require --backend-url/--admin-key (or BACKEND_URL/ADMIN_API_KEY
env vars) — see routes/auth_utils.py's require_admin_key.

Usage (Railway sets DATABASE_URL automatically):
    export DATABASE_URL=postgresql://user:pass@host:5432/dbname
    python run_ingestion_db_async.py
    python run_ingestion_db_async.py --max-workers 10 --limit 50
    python run_ingestion_db_async.py --batch-size 500
    python run_ingestion_db_async.py --clear-staging   # old default behavior
    python run_ingestion_db_async.py --companies-file retry_timeouts.txt
    python run_ingestion_db_async.py --auto-clean --auto-promote \
        --backend-url https://api.example.com --admin-key <ADMIN_API_KEY>

Forced-exit fix (2026-09-10, matching run_ingestion_db.py's existing
fix for the sync pipeline): asyncio.to_thread() calls in
async_ingestion_orchestrator.py (added the same day, see that module's
docstring) mean a hung detect_ats()/fetch_jobs() call now only strands
its own background thread instead of freezing the whole event loop --
but that thread isn't forcibly killed either. Left alone, Python's
concurrent.futures.thread module registers an atexit hook that joins
*every* thread pool worker thread ever created (including asyncio's
default to_thread executor) at normal interpreter shutdown, so the
process would still hang at exit waiting on that one leaked thread even
though every batch had already been written successfully. The
__main__ block below calls os._exit() after asyncio.run(main())
finishes, which skips that shutdown sequence entirely.
"""

import argparse
import asyncio
import csv
import os
import sys
import time
import traceback
import uuid
from collections import Counter

import psycopg2
import requests

from agent.company_source import PostgresCompanySource
from agent.job_sink import StagingJobSink
from agent.async_ingestion_orchestrator import run


RESULT_COLUMNS = [
    "company_name", "website", "stage", "detail", "path", "ats", "ats_token",
    "careers_url", "detected_via", "homepage_status", "jobs_found",
    "elapsed_seconds", "candidate_links", "kept_links", "links_before_descriptions",
    "trace",
]

_RESULTS_DDL = """
CREATE TABLE IF NOT EXISTS scrape_company_results (
    id                         SERIAL PRIMARY KEY,
    batch_id                   TEXT NOT NULL,
    company_name               TEXT NOT NULL,
    website                    TEXT,
    stage                      TEXT NOT NULL,
    detail                     TEXT,
    path                       TEXT,
    ats                        TEXT,
    ats_token                  TEXT,
    careers_url                TEXT,
    detected_via               TEXT,
    homepage_status            TEXT,
    jobs_found                 INTEGER,
    elapsed_seconds            REAL,
    candidate_links            INTEGER,
    kept_links                 INTEGER,
    links_before_descriptions  INTEGER,
    created_at                 TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_scrape_company_results_batch
    ON scrape_company_results (batch_id);
-- 2026-10-14: full per-company step trace (same text as the run log block)
ALTER TABLE scrape_company_results ADD COLUMN IF NOT EXISTS trace TEXT;
"""


def _ensure_results_table(conn) -> bool:
    """Creates scrape_company_results if needed. Diagnostics only: returns
    False (and the run carries on without the table) if that fails."""
    cur = conn.cursor()
    try:
        cur.execute(_RESULTS_DDL)
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        print(f"[run_ingestion_db_async] Could not create scrape_company_results "
              f"({e}); per-company results will not be saved to the DB.", flush=True)
        return False
    finally:
        cur.close()


def _save_results_to_db(conn, batch_id: str, rows: list) -> None:
    if not rows:
        return
    from psycopg2.extras import execute_values
    cur = conn.cursor()
    try:
        execute_values(
            cur,
            "INSERT INTO scrape_company_results (batch_id, " + ", ".join(RESULT_COLUMNS) + ") VALUES %s",
            [(batch_id, *[r.get(c) for c in RESULT_COLUMNS]) for r in rows],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


# 2026-12-14: each company's latest outcome in a run, read by the backend's
# approve-all. A company whose fetch FAILED (rate-limited, timed out,
# unreachable, blocked, browser crashed) keeps its jobs that run: we could not
# look, so nothing is closed. A company we reached keeps nothing it no longer
# lists. Rows are keyed by run (PIPELINE_RUN_ID, set by run_daily_cycle.py;
# 0 for a run outside the daily cycle), so each run's outcomes stay as
# history; scrape passes 2 and 3 of a run overwrite that run's rows.
# Same definition as run_daily_cycle.py's STATUS_DDL (keep them in step).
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


def _run_id() -> int:
    try:
        return int(os.environ.get("PIPELINE_RUN_ID") or 0)
    except ValueError:
        return 0

FETCH_FAILURE_STAGES = {
    "ats_api_rate_limited", "ats_api_error", "blocked_bot_wall", "website_unreachable",
    "website_ssl_error", "scrape_http2_error", "scrape_hard_timeout",
    "scrape_page_load_timeout", "scrape_page_error", "scrape_browser_error", "exception",
}


def is_fetch_failure(stage: str) -> bool:
    return stage in FETCH_FAILURE_STAGES or (stage or "").startswith("timeout_in_")


def _save_status_to_db(conn, rows: list) -> None:
    if not rows:
        return
    cur = conn.cursor()
    try:
        cur.execute(STATUS_DDL)
        run_id = _run_id()
        for r in rows:
            cur.execute(
                """INSERT INTO scrape_company_status (run_id, company_id, stage, failed)
                   SELECT %s, id, %s, %s FROM companies WHERE name = %s
                   ON CONFLICT (run_id, company_id) DO UPDATE
                   SET stage = EXCLUDED.stage, failed = EXCLUDED.failed, updated_at = now()""",
                (run_id, r["stage"], is_fetch_failure(r["stage"]), r["company_name"]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _append_results_to_csv(path: str, rows: list) -> None:
    if not rows:
        return
    is_new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RESULT_COLUMNS, extrasaction="ignore")
        if is_new:
            w.writeheader()
        w.writerows(rows)


def _call_staging_endpoint(backend_url: str, admin_key: str, path: str, batch_id: str) -> dict:
    """POSTs to one of the backend's staging-review endpoints
    (routes/staging.py) for this run's batch. Raises on any non-2xx
    response or network/timeout error — ingestion itself already
    succeeded and committed by the time this runs, so a failure here
    just means the batch sits in jobs_staging waiting for a manual
    /clean or /promote call, not a lost run."""
    resp = requests.post(
        f"{backend_url.rstrip('/')}{path}",
        json={"batch_id": batch_id},
        headers={"X-Admin-Key": admin_key},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


async def main():
    parser = argparse.ArgumentParser(description="SJH.com ingestion agent — DB-backed async run")
    parser.add_argument("--max-workers", type=int, default=10, help="Concurrent companies to process per batch (default 10)")
    parser.add_argument("--batch-size", type=int, default=500,
                         help="Companies processed and written to jobs_staging per sequential chunk "
                              "(default 500). The shared browser is recycled between chunks. Set this "
                              ">= the total company count to reproduce the old one-shot-at-the-end "
                              "behavior.")
    parser.add_argument("--limit", type=int, default=None, help="Only process the first N companies (for smoke tests)")
    parser.add_argument(
        "--company-type",
        choices=["funded", "fortune500", "indianmajor", "midmarket", "midsize", "healthcare", "creative_jobs"],
        default=None,
        help="Only process companies tagged with this type (default: all)"
    )
    parser.add_argument(
        "--companies-file",
        default=None,
        help="Path to a plain text file, one exact company name per line (must match the "
             "`name` column in Postgres). Scopes this run to only those companies -- e.g. "
             "retrying just the ones that hard-timed-out on a previous run. Combines with "
             "--company-type via AND if both are given. Names with no matching row are "
             "silently skipped."
    )
    parser.add_argument(
        "--listing-status",
        default="active",
        help="Comma-separated companies.listing_status values to scrape (default: active). "
             "Use 'active,no_online_listings' for the periodic re-check of companies that had "
             "no online listings, or 'all' to ignore the column. Ignored if the column doesn't "
             "exist (migration not applied yet)."
    )
    parser.add_argument("--with-descriptions", action="store_true",
                         help="Old one-pass behavior: fetch per-job descriptions during the scrape "
                              "(capped at 60 per company). Default since 2026-10-15 is a core-info "
                              "scrape; run run_description_backfill.py afterwards instead.")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--batch-id", default=None,
                         help="Override the generated batch UUID (mainly for testing or re-running against an existing batch)")
    parser.add_argument("--auto-clean", action="store_true",
                         help="Call POST /api/admin/staging/clean on this batch after ingestion finishes")
    parser.add_argument("--auto-promote", action="store_true",
                         help="Call POST /api/admin/staging/promote on this batch after ingestion finishes "
                              "(implies --auto-clean; only touches rows already 'approved')")
    parser.add_argument("--backend-url", default=os.environ.get("BACKEND_URL"),
                         help="Base URL of the backend API (required for --auto-clean/--auto-promote)")
    parser.add_argument("--admin-key", default=os.environ.get("ADMIN_API_KEY"),
                         help="X-Admin-Key value for the backend's staging endpoints (required for --auto-clean/--auto-promote)")
    parser.add_argument("--results-csv", default=None,
                         help="Also append per-company outcome rows (why each company did or didn't "
                              "produce jobs) to this CSV. They are always saved to the "
                              "scrape_company_results table too. Note Railway's disk is ephemeral, "
                              "so use the table there.")
    parser.add_argument("--clear-staging", action="store_true",
                         help="DELETE FROM jobs_staging before this run, wiping every row -- pending, "
                              "approved-unpromoted, rejected, and already-promoted alike -- regardless "
                              "of batch. Off by default as of 2026-09-10: jobs_staging now accumulates "
                              "across runs until you promote what you want to keep (see "
                              "backend/routes/staging.py's /promote). Pass this only when you "
                              "deliberately want a clean slate.")
    args = parser.parse_args()

    if not args.database_url:
        sys.exit("DATABASE_URL not set (pass --database-url or export the env var)")

    if args.auto_promote:
        # promote() only ever touches 'approved' rows, so run clean first
        # or anything auto-approvable never gets there.
        args.auto_clean = True
    if (args.auto_clean or args.auto_promote) and not (args.backend_url and args.admin_key):
        sys.exit("--auto-clean/--auto-promote require --backend-url and --admin-key "
                  "(or BACKEND_URL / ADMIN_API_KEY env vars)")

    batch_id = args.batch_id or str(uuid.uuid4())

    company_names = None
    if args.companies_file:
        with open(args.companies_file, encoding="utf-8-sig") as f:
            company_names = [line.strip() for line in f if line.strip()]
        print(f"[run_ingestion_db_async] Loaded {len(company_names)} company name(s) from "
              f"{args.companies_file} to scope this run.", flush=True)

    conn = psycopg2.connect(args.database_url)
    try:
        if args.clear_staging:
            cur = conn.cursor()
            try:
                cur.execute("DELETE FROM jobs_staging")
                cleared = cur.rowcount
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
            print(f"[run_ingestion_db_async] --clear-staging passed: cleared {cleared} row(s) "
                  f"from jobs_staging before this run.", flush=True)
        else:
            print("[run_ingestion_db_async] jobs_staging left untouched (pass --clear-staging "
                  "to wipe it first).", flush=True)

        statuses = [x.strip() for x in args.listing_status.split(",") if x.strip()]
        if company_names and args.listing_status == "active":
            statuses = ["all"]   # an explicit name list means "these companies", whatever their status
        source = PostgresCompanySource(conn, limit=args.limit, company_type=args.company_type,
                                       names=company_names, listing_statuses=statuses)
        sink = StagingJobSink(conn, batch_id=batch_id)

        def progress(pct, msg):
            print(f"[{int(pct*100):3d}%] {msg}", flush=True)

        # Per-company outcome rows -> scrape_company_results (+ optional CSV).
        # Saved chunk by chunk, so a run that dies partway still leaves the
        # results for every finished chunk. Never allowed to affect the run.
        results_table_ok = _ensure_results_table(conn)

        def save_results(rows):
            try:
                _save_status_to_db(conn, rows)
            except Exception as e:
                print(f"[run_ingestion_db_async] Saving company status failed: {e}", flush=True)
            if results_table_ok:
                try:
                    _save_results_to_db(conn, batch_id, rows)
                except Exception as e:
                    print(f"[run_ingestion_db_async] Saving per-company results to DB failed: {e}",
                          flush=True)
            if args.results_csv:
                try:
                    _append_results_to_csv(args.results_csv, rows)
                except Exception as e:
                    print(f"[run_ingestion_db_async] Saving per-company results to CSV failed: {e}",
                          flush=True)

        start = time.time()
        summary = await run(
            source, sink,
            max_workers=args.max_workers,
            batch_size=args.batch_size,
            progress_callback=progress,
            result_callback=save_results,
            fetch_descriptions=args.with_descriptions,
        )
        total_elapsed = time.time() - start

        print("\n" + "==" * 30)
        print("RUN SUMMARY")
        print("==" * 30)
        print(f"Batch ID:                {batch_id}")
        print(f"Companies processed:     {summary['companies_total']}")
        if getattr(source, "skipped_by_status", 0):
            print(f"  (skipped by listing_status: {source.skipped_by_status} — see --listing-status)")
        ok_n = summary['companies_ats_hit'] + summary['companies_scraped']
        print(f"  -> Got jobs:           {ok_n}  (ATS API: {summary['companies_ats_hit']}, "
              f"careers-page scrape: {summary['companies_scraped']})")
        print(f"  -> 0 jobs / failed:    {summary['companies_failed']}  (reason for each listed below)")
        print(f"  -> Timed out:          {summary['companies_timed_out']}  (reason for each listed below)")
        print(f"Jobs staged:             {summary['jobs_found']}")
        print(f"Total wall-clock time:   {total_elapsed:.1f}s")
        print(f"Errors:                  {len(summary['errors'])}")

        rows = summary.get("company_results", [])
        stage_counts = Counter(r["stage"] for r in rows)
        if stage_counts:
            print("\nOUTCOME BY STAGE (why each company did or didn't produce jobs):")
            for stage, n in stage_counts.most_common():
                print(f"  {n:6d}  {stage}")

        ok_rows = sorted((r for r in rows if (r.get("jobs_found") or 0) > 0),
                         key=lambda r: -(r.get("jobs_found") or 0))
        if ok_rows:
            print(f"\nJOBS PER COMPANY ({len(ok_rows)} companies with jobs):")
            for r in ok_rows:
                print(f"  {r.get('jobs_found'):5d}  {r['company_name']}  [{r['stage']}"
                      f"{' / ' + str(r.get('ats')) if r.get('ats') else ''}]", flush=True)

        bad = [r for r in rows if not (r.get("jobs_found") or 0) > 0]
        if bad:
            print(f"\nCOMPANIES WITH 0 JOBS — REASON FOR EACH ({len(bad)}):")
            by_stage: dict = {}
            for r in bad:
                by_stage.setdefault(r["stage"], []).append(r)
            for stage, group in sorted(by_stage.items(), key=lambda kv: -len(kv[1])):
                print(f"\n  {stage} ({len(group)}):")
                for r in sorted(group, key=lambda r: r["company_name"]):
                    print(f"    - {r['company_name']} ({r.get('website') or 'no website'}): "
                          f"{(r.get('detail') or 'no detail recorded')[:500]}", flush=True)

        if results_table_ok:
            print(f"\n(per-company rows incl. full step trace: SELECT company_name, stage, jobs_found, "
                  f"detail, trace FROM scrape_company_results WHERE batch_id = '{batch_id}';)")

        if summary["errors"]:
            print(f"\nALL ERRORS ({len(summary['errors'])}):")
            for e in summary["errors"]:
                print(f"  - {e}")

        if args.auto_clean:
            print(f"\nCalling /api/admin/staging/clean for batch {batch_id} ...", flush=True)
            try:
                clean_result = _call_staging_endpoint(
                    args.backend_url, args.admin_key, "/api/admin/staging/clean", batch_id
                )
                print(f"  approved={clean_result.get('approved')} "
                      f"rejected={clean_result.get('rejected')} "
                      f"pending={clean_result.get('pending')}", flush=True)
            except Exception as e:
                print(f"  clean call failed: {e}", flush=True)

        if args.auto_promote:
            print(f"Calling /api/admin/staging/promote for batch {batch_id} ...", flush=True)
            try:
                promote_result = _call_staging_endpoint(
                    args.backend_url, args.admin_key, "/api/admin/staging/promote", batch_id
                )
                print(f"  promoted={promote_result.get('promoted')}", flush=True)
            except Exception as e:
                print(f"  promote call failed: {e}", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        _exit_code = asyncio.run(main())
    except SystemExit as _e:
        _exit_code = _e.code
    except Exception:
        traceback.print_exc()
        _exit_code = 1

    sys.stdout.flush()
    sys.stderr.flush()

    # Force real process termination — see the module docstring's
    # "Forced-exit fix" note. A normal script exit here would still hang
    # if a detect_ats()/fetch_jobs() call got stuck on this run, because
    # Python's own thread-pool cleanup tries to join that leaked thread
    # at interpreter shutdown no matter what.
    if _exit_code is None:
        _exit_code = 0
    elif not isinstance(_exit_code, int):
        print(_exit_code, file=sys.stderr)
        _exit_code = 1
    os._exit(_exit_code)

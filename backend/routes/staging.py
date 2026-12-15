import os

from flask import Blueprint, jsonify, request
from psycopg2.extras import Json as psycopg2_json

from auth_utils import require_admin_key
from db.connection import get_cursor

# Short text (< 100 chars) matching this is a placeholder, not a description.
# Copy of JUNK_DESCRIPTION_SQL in agent/agent/description_fetch.py (the backend
# and the scraper deploy separately) -- keep the two in sync.
JUNK_DESCRIPTION_SQL = (
    r"^\W*(loading|please wait)\W*$|^\W*loading (job|jobs|content|page|details|data|position)"
    r"|enable javascript|javascript is (required|disabled)"
    r"|enable cookies|we use cookies|cookies? (policy|settings|preferences)"
    r"|page not found|\y404\y|access denied|just a moment|checking your browser"
    r"|^\W*(sign in|log in|apply now|click here|undefined|null|n/?a|error)\W*$"
)

bp = Blueprint("staging", __name__, url_prefix="/api/admin/staging")

STAGING_FIELDS = """
    id, company_id, title, department, location, date_posted, source_url,
    raw_text, scraped_at, batch_id, review_status, reject_reason, promoted_at
"""


@bp.get("/batches")
@require_admin_key
def list_batches():
    """One row per scrape run with a status breakdown, most recent first --
    the entry point for review: see at a glance which batches still have
    'pending' rows worth looking at vs. ones that are fully approved,
    rejected, or already promoted."""
    cur = get_cursor()
    cur.execute(
        """
        SELECT
            batch_id,
            MIN(scraped_at) AS scraped_at,
            COUNT(*) AS total,
            COUNT(*) FILTER (WHERE review_status = 'pending')  AS pending,
            COUNT(*) FILTER (WHERE review_status = 'approved' AND promoted_at IS NULL)
                AS approved_unpromoted,
            COUNT(*) FILTER (WHERE review_status = 'rejected') AS rejected,
            COUNT(*) FILTER (WHERE promoted_at IS NOT NULL)    AS promoted
        FROM jobs_staging
        GROUP BY batch_id
        ORDER BY MIN(scraped_at) DESC
        """
    )
    return jsonify(cur.fetchall())


@bp.get("")
@require_admin_key
def list_staged():
    """List staged rows, optionally filtered to one batch. Defaults to
    review_status='pending' since that's what manual review actually needs
    day to day; pass review_status=all to see everything in a batch."""
    batch_id = request.args.get("batch_id")
    review_status = request.args.get("review_status", "pending")
    limit = min(int(request.args.get("limit", 100)), 500)
    offset = int(request.args.get("offset", 0))

    conditions = []
    params = []
    if review_status != "all":
        conditions.append("review_status = %s")
        params.append(review_status)
    if batch_id:
        conditions.append("batch_id = %s")
        params.append(batch_id)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    cur = get_cursor()
    cur.execute(
        f"""
        SELECT {STAGING_FIELDS}
        FROM jobs_staging
        {where_clause}
        ORDER BY scraped_at DESC
        LIMIT %s OFFSET %s
        """,
        (*params, limit, offset),
    )
    return jsonify(cur.fetchall())


@bp.post("/<int:staging_id>/review")
@require_admin_key
def review_one(staging_id):
    """Manually approve or reject one staged row -- what a review UI (or a
    one-off curl call) hits for anything the auto-clean pass left
    'pending', or to override an auto-decision you disagree with."""
    body = request.get_json(silent=True) or {}
    status = body.get("status")
    reason = body.get("reason")

    if status not in ("approved", "rejected"):
        return jsonify({"error": "status must be 'approved' or 'rejected'"}), 400

    cur = get_cursor()
    cur.execute(
        f"""
        UPDATE jobs_staging
        SET review_status = %s, reject_reason = %s
        WHERE id = %s
        RETURNING {STAGING_FIELDS}
        """,
        (status, reason if status == "rejected" else None, staging_id),
    )
    row = cur.fetchone()
    if row is None:
        cur.connection.rollback()
        return jsonify({"error": "Staged job not found"}), 404
    cur.connection.commit()
    return jsonify(row)


@bp.post("/clean")
@require_admin_key
def auto_clean():
    """Rule-based first pass over one batch's 'pending' rows: rejects
    obvious junk, approves rows with nothing wrong and enough content to
    trust, and leaves anything genuinely ambiguous as 'pending' for a
    human to decide on. Safe to re-run -- only ever touches rows still
    'pending', so re-running after a manual review pass won't undo
    anyone's decisions.

    These rules are a starting point, not gospel -- tune the thresholds
    and patterns below once you see what your scraper actually produces.
    """
    body = request.get_json(silent=True) or {}
    batch_id = body.get("batch_id")
    if not batch_id:
        return jsonify({"error": "batch_id is required"}), 400

    cur = get_cursor()

    # 1. Missing or malformed title -- can't be a real posting without one.
    cur.execute(
        """
        UPDATE jobs_staging
        SET review_status = 'rejected', reject_reason = 'missing or malformed title'
        WHERE batch_id = %s AND review_status = 'pending'
          AND (title IS NULL OR btrim(title) = ''
               OR char_length(btrim(title)) < 3 OR char_length(title) > 200)
        """,
        (batch_id,),
    )

    # 2. Obvious placeholder/nav-menu junk titles.
    cur.execute(
        r"""
        UPDATE jobs_staging
        SET review_status = 'rejected', reject_reason = 'junk/placeholder title'
        WHERE batch_id = %s AND review_status = 'pending'
          AND title ~* '^(apply now|careers?|jobs?|home|menu|navigation|n/?a|null|undefined|lorem ipsum|test)$'
        """,
        (batch_id,),
    )

    # 3. No source_url AND no raw_text -- nothing to verify or dedupe
    #    against, almost certainly a scrape failure rather than a real job.
    cur.execute(
        """
        UPDATE jobs_staging
        SET review_status = 'rejected',
            reject_reason = 'no source_url and no raw_text -- likely scrape failure'
        WHERE batch_id = %s AND review_status = 'pending'
          AND (source_url IS NULL OR btrim(source_url) = '')
          AND (raw_text IS NULL OR char_length(btrim(raw_text)) = 0)
        """,
        (batch_id,),
    )

    # 4. Exact duplicate within this batch (same company + source_url) --
    #    keep the earliest row, reject the rest.
    cur.execute(
        """
        UPDATE jobs_staging s
        SET review_status = 'rejected', reject_reason = 'duplicate of another row in this batch'
        WHERE s.batch_id = %s AND s.review_status = 'pending' AND s.source_url IS NOT NULL
          AND s.id > (
              SELECT MIN(s2.id) FROM jobs_staging s2
              WHERE s2.batch_id = s.batch_id AND s2.company_id = s.company_id
                AND s2.source_url = s.source_url
          )
        """,
        (batch_id,),
    )

    # 5. Everything still pending with a title, a source_url, and a real
    #    description has nothing obviously wrong -- auto-approve. Short
    #    descriptions count (some real jobs have them, changed 2026-11-15);
    #    empty raw_text, or short placeholder text ("Loading...", "Please
    #    enable JavaScript", ...), stays 'pending' for manual review.
    #    The junk pattern is a copy of JUNK_DESCRIPTION_SQL in
    #    agent/agent/description_fetch.py -- keep the two in sync.
    cur.execute(
        """
        UPDATE jobs_staging
        SET review_status = 'approved'
        WHERE batch_id = %s AND review_status = 'pending'
          AND source_url IS NOT NULL AND btrim(source_url) <> ''
          AND raw_text IS NOT NULL AND btrim(raw_text) <> ''
          AND NOT (char_length(btrim(raw_text)) < 100 AND raw_text ~* %s)
        """,
        (batch_id, JUNK_DESCRIPTION_SQL),
    )

    cur.connection.commit()

    cur.execute(
        """
        SELECT
            COUNT(*) FILTER (WHERE review_status = 'approved') AS approved,
            COUNT(*) FILTER (WHERE review_status = 'rejected') AS rejected,
            COUNT(*) FILTER (WHERE review_status = 'pending')  AS pending
        FROM jobs_staging WHERE batch_id = %s
        """,
        (batch_id,),
    )
    return jsonify(cur.fetchone())


@bp.post("/promote")
@require_admin_key
def promote():
    """Push every 'approved', not-yet-promoted row in a batch into the
    real jobs table, using the (company_id, source_url) dedup index jobs
    already has.

    Rule: a job that is already in jobs is never overwritten. If an approved
    staged row matches an existing job, promote skips it and the existing
    row stays exactly as it is (title, text, dates, is_active, scraped_at).
    Reactivating jobs that went inactive and later reappear is a separate
    step (agent/run_reactivate_returning_jobs.py), not part of promote.

    Every approved row is still stamped promoted_at, whether it was inserted
    or skipped, so it isn't retried. Staged rows are kept rather than
    deleted, so the raw scrape history sticks around for debugging.

    Response: inserted (new jobs added), skipped_existing (approved rows
    whose job was already in jobs, including duplicate links within the
    same batch), promoted (rows stamped promoted_at = the sum of both).
    """
    body = request.get_json(silent=True) or {}
    batch_id = body.get("batch_id")
    if not batch_id:
        return jsonify({"error": "batch_id is required"}), 400

    cur = get_cursor()
    cur.execute(
        """
        INSERT INTO jobs (company_id, title, department, location, date_posted, source_url, raw_text)
        SELECT company_id, title, department, location, date_posted, source_url, raw_text
        FROM jobs_staging
        WHERE batch_id = %s AND review_status = 'approved' AND promoted_at IS NULL
        ON CONFLICT (company_id, source_url) WHERE source_url IS NOT NULL DO NOTHING
        RETURNING id
        """,
        (batch_id,),
    )
    inserted_count = len(cur.fetchall())

    cur.execute(
        """
        UPDATE jobs_staging
        SET promoted_at = now()
        WHERE batch_id = %s AND review_status = 'approved' AND promoted_at IS NULL
        """,
        (batch_id,),
    )
    promoted_count = cur.rowcount
    cur.connection.commit()

    return jsonify(
        {
            "batch_id": batch_id,
            "inserted": inserted_count,
            "skipped_existing": promoted_count - inserted_count,
            "promoted": promoted_count,
        }
    )


# ---------------------------------------------------------------------------
# Daily-cycle review: agent/run_daily_cycle.py scrapes one company type a day,
# cleans and backfills it, approves rows with a real description and stops
# with its pipeline_runs row at 'awaiting_approval'. Nothing on the live site
# changes until an admin calls approve-all below.
# ---------------------------------------------------------------------------

RUNS_DDL = """
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id            SERIAL PRIMARY KEY,
    company_type  TEXT NOT NULL,
    status        TEXT NOT NULL,
    step          TEXT,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    stats         JSONB NOT NULL DEFAULT '{}'::jsonb,
    note          TEXT,
    approved_at   TIMESTAMPTZ,
    approved_by   TEXT,
    result        JSONB
);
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
CREATE TABLE IF NOT EXISTS jobs_gone_log (
    job_id      INTEGER NOT NULL,
    company_id  INTEGER NOT NULL,
    title       TEXT,
    source_url  TEXT,
    run_id      INTEGER,
    logged_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
""" + r"""
-- Each step only runs (and locks) the first time.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'jobs_gone_log'::regclass
                   AND attname = 'reason' AND NOT attisdropped) THEN
        ALTER TABLE jobs_gone_log ADD COLUMN reason TEXT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'job_url_norm_v1') THEN
        CREATE FUNCTION job_url_norm_v1(u text) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
            SELECT regexp_replace(regexp_replace(regexp_replace(u,
                '([?&])(?:utm_[^=&#]*|gclid|fbclid|msclkid|dclid|yclid|mc_cid|mc_eid|_)=[^&#]*', '\1', 'gi'),
                '([?&])&+', '\1', 'g'),
                '[?&]+(#|$)', '\1', 'g')
        $f$;
    END IF;
    IF to_regclass('jobs_company_url_norm_idx') IS NULL THEN
        CREATE INDEX jobs_company_url_norm_idx ON jobs (company_id, job_url_norm_v1(source_url));
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS job_link_checks (
    job_id        INTEGER PRIMARY KEY,
    misses        INTEGER NOT NULL DEFAULT 0,  -- approved scrapes in a row that didn't list it
    last_miss_run INTEGER,
    result        TEXT,                         -- closed | open | unclear (latest link check)
    http_status   INTEGER,
    detail        TEXT,
    checked_run   INTEGER,
    checked_at    TIMESTAMPTZ,
    attempts      INTEGER NOT NULL DEFAULT 0   -- link checks this run (agent retries "unclear")
);
-- Tables made before 2026-12-15 lack attempts; add it once (no lock after).
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'job_link_checks'::regclass
                   AND attname = 'attempts' AND NOT attisdropped) THEN
        ALTER TABLE job_link_checks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    END IF;
END $$;
"""
# job_url_norm_v1() above is a copy of JOB_URL_NORM_SQL in
# agent/agent/url_normalize.py (the backend and the scraper deploy
# separately) -- keep the two identical.

# Closing jobs (2026-12-14, after run 28): a job is closed only when
#   * its own link says so -- the scraper checks the link of every job the
#     scrape didn't find (agent/agent/link_check.py, results in
#     job_link_checks for this run): 404/410, a redirect away from the job,
#     or a "no longer available" page -> 'link_closed';
#   * or it wasn't listed on MISS_LIMIT (2) approved scrapes in a row and its
#     link didn't show it as open -> 'missed_twice' (the backstop for pages a
#     plain request can't read);
#   * or its company isn't scraped by design (listing_status needs_review,
#     inactive, ...; no outcome row this run): nothing verifies it ->
#     'not_scraped'.
#   * or its link still couldn't tell after LINK_CHECK_TRIES (3) checks in
#     this run -> 'link_unclear' (Monte, 2026-12-15: no job is better than a
#     bad job; it comes back through reactivation if a later scrape lists it).
#     Applies to partial lists too. A job the link check never reached (time
#     budget) has attempts 0 and still waits ('keep_wait').
# A link that shows the job is still open keeps it ('keep_open') and resets
# its count: the scrape missed it (run 28: SOL, 10x Genomics, Belite Bio...).
#
# Only companies whose scrape returned a list count (RETURNED_STAGES). A
# failed fetch, "no careers page found" etc. touch nothing and count no miss.
# A partial list (ok_*_partial) gets link checks but counts no miss: we know
# we didn't see all of it.
FULL_STAGES = ("ok_ats_api", "ok_career_scrape", "ats_api_empty_board")
RETURNED_STAGES = FULL_STAGES + ("ok_ats_api_partial", "ok_career_scrape_partial")
MISS_LIMIT = int(os.environ.get("MISS_LIMIT") or 2)
# Keep equal to LINK_CHECK_TRIES in agent/run_daily_cycle.py.
LINK_CHECK_TRIES = int(os.environ.get("LINK_CHECK_TRIES") or 3)
CLOSE_DECISIONS = ("link_closed", "link_unclear", "missed_twice", "not_scraped")

# Which companies' live jobs the batch speaks for, and how many of their
# active jobs it didn't find.
#
# Links are matched after job_url_norm_v1() on both sides (tracking and
# cache-buster parameters removed), so a live row stored before the scraper
# normalised links ("...?_=1702...") still matches its scrape.
#
# Scope: companies of the run's type (company_type or extra_company_types),
# plus any company with rows in staging, that either returned a list this run
# (RETURNED_STAGES) or aren't scraped by design (no outcome row and
# listing_status not 'active'). "sharp_drop" flags big drops for information.
#
# Named parameters: see _params().
COMPANY_STATS_CTE = """
WITH seen AS (
    SELECT DISTINCT company_id, job_url_norm_v1(source_url) AS url
    FROM jobs_staging WHERE source_url IS NOT NULL
), outcome AS (
    SELECT company_id, stage FROM scrape_company_status WHERE run_id = %(run_id)s
), scope AS (
    SELECT c.id AS company_id, o.stage FROM companies c
    LEFT JOIN outcome o ON o.company_id = c.id
    WHERE (c.company_type = ANY(%(types)s::text[]) OR c.extra_company_types && %(types)s::text[]
           OR c.id IN (SELECT company_id FROM seen))
      AND (o.stage = ANY(%(returned)s::text[])
           OR (o.company_id IS NULL AND coalesce(c.listing_status, 'active') <> 'active'))
), absent AS (
    SELECT j.id, j.company_id, j.title, j.source_url, sc.stage,
           CASE
             WHEN sc.stage IS NULL THEN 'not_scraped'
             WHEN k.checked_run = %(run_id)s AND k.result = 'closed' THEN 'link_closed'
             WHEN k.checked_run = %(run_id)s AND k.result = 'open' THEN 'keep_open'
             WHEN k.checked_run = %(run_id)s AND k.result = 'unclear'
                  AND coalesce(k.attempts, 0) >= %(link_tries)s THEN 'link_unclear'
             WHEN sc.stage = ANY(%(full)s::text[])
                  AND coalesce(k.misses, 0)
                      + CASE WHEN k.last_miss_run = %(run_id)s THEN 0 ELSE 1 END >= %(miss_limit)s
               THEN 'missed_twice'
             ELSE 'keep_wait'
           END AS decision
    FROM jobs j
    JOIN scope sc ON sc.company_id = j.company_id
    LEFT JOIN job_link_checks k ON k.job_id = j.id
    WHERE j.is_active
      AND NOT EXISTS (SELECT 1 FROM seen s
                      WHERE s.company_id = j.company_id AND s.url = job_url_norm_v1(j.source_url))
), cstat AS (
    SELECT j.company_id,
           count(*) AS active,
           count(a.id) AS gone,
           count(a.id) FILTER (WHERE a.decision = ANY(%(close)s::text[])) AS closing,
           count(*) - count(a.id) AS seen_now
    FROM jobs j
    LEFT JOIN absent a ON a.id = j.id
    WHERE j.is_active AND j.company_id IN (SELECT company_id FROM scope)
    GROUP BY j.company_id
), cflag AS (
    SELECT *, false AS protected,
           (gone >= 10 AND gone * 2 >= active) AS sharp_drop
    FROM cstat
)
"""

# Jobs approve-all closes, with why (the decision is logged as the reason).
GONE_JOBS_SQL = COMPANY_STATS_CTE + """
SELECT a.id, a.company_id, a.title, a.source_url, a.decision
FROM absent a WHERE a.decision = ANY(%(close)s::text[])
"""

# Live rows that are the same job as another live row of the company (same
# link once normalised) -- Synergy's ~5,500 "?_=<timestamp>" copies. One row
# per job stays: preferably one whose link is already clean, then the newest.
# Only for companies in scope (we read their list this run).
DUPLICATES_SQL = COMPANY_STATS_CTE + """
SELECT d.id, d.company_id, d.title, d.source_url FROM (
    SELECT j.id, j.company_id, j.title, j.source_url,
           row_number() OVER (PARTITION BY j.company_id, job_url_norm_v1(j.source_url)
                              ORDER BY (j.source_url = job_url_norm_v1(j.source_url)) DESC, j.id DESC) AS rn
    FROM jobs j
    WHERE j.is_active AND j.source_url IS NOT NULL
      AND j.company_id IN (SELECT company_id FROM scope)
) d WHERE d.rn > 1
"""


def _params(run):
    """Named parameters for COMPANY_STATS_CTE: the companies.company_type
    values a run covers, as the scraper selects them (agent/company_source.py's
    company_type_db_values: 'midsize' and 'midmarket' are the same list), the
    run id whose scrape_company_status rows apply, the closable stages and the
    miss rule. No run -> no type scope."""
    ctype = (run or {}).get("company_type") or ""
    if ctype in ("midsize", "midmarket"):
        vals = ["midmarket", "midsize"]
    else:
        vals = [ctype] if ctype else []
    return {"types": vals, "run_id": (run or {}).get("id") or 0,
            "returned": list(RETURNED_STAGES), "full": list(FULL_STAGES),
            "miss_limit": MISS_LIMIT, "close": list(CLOSE_DECISIONS),
            "link_tries": LINK_CHECK_TRIES}


def _fetch_health(cur, run_id):
    """How many companies this run looked at, and how many of those fetches
    failed (scrape_company_status, written by the scraper)."""
    cur.execute("""SELECT count(*) AS checked, count(*) FILTER (WHERE failed) AS failed
                   FROM scrape_company_status WHERE run_id = %s""", (run_id,))
    return cur.fetchone()


def _manual_removal_filter(cur):
    """Jobs removed by hand (not just 'gone') must never be reactivated."""
    clauses = []
    cur.execute("SELECT to_regclass('deactivated_nonjob_pages_20261117') IS NOT NULL AS ok")
    if cur.fetchone()["ok"]:
        clauses.append("j.id NOT IN (SELECT id FROM deactivated_nonjob_pages_20261117 WHERE id IS NOT NULL)")
    cur.execute("SELECT to_regclass('cleanup_20261120') IS NOT NULL AS ok")
    if cur.fetchone()["ok"]:
        clauses.append("j.id NOT IN (SELECT id FROM cleanup_20261120 WHERE id IS NOT NULL "
                       "AND coalesce(reason, '') NOT LIKE 'gone\\_%%')")
    return "".join(" AND " + c for c in clauses)


# Staging rows rejected for these reasons are menu links, filters and pagers
# ("All Brands", "‹‹ previous"), not jobs: they never bring an old row back
# (run 28 reactivated 114 of them).
JUNK_REJECTS = ("junk/placeholder title", "missing or malformed title", "no source_url")
_JUNK_REJECTS_SQL = ", ".join("'" + r.replace("'", "''") + "'" for r in JUNK_REJECTS)

# Menu, filter and pager text that is never a job title. Copy of JUNK_TITLE_RE
# in agent/run_daily_cycle.py (the scraper's cleanup) -- keep the two
# identical. Checked again on the production row itself when a job comes
# back: old rows that went live before a pattern existed must not return
# (run 29 brought back ~115 A Plus "All Brands"-type rows).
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


# Inactive jobs that are listed again: one row per job (company + normalised
# link), the newest, and only when no live row of that job exists -- with
# normalised matching, Synergy's thousands of old "?_=" copies all match one
# link, and only one of them may come back. `filt` is _manual_removal_filter().
def _reactivate_ids_sql(filt):
    return """
    SELECT DISTINCT ON (j.company_id, s.url) j.id
    FROM jobs j
    JOIN (SELECT DISTINCT company_id, job_url_norm_v1(source_url) AS url
          FROM jobs_staging
          WHERE source_url IS NOT NULL
            AND coalesce(reject_reason, '') NOT IN (""" + _JUNK_REJECTS_SQL + """)) s
      ON s.company_id = j.company_id AND s.url = job_url_norm_v1(j.source_url)
    WHERE NOT j.is_active AND j.raw_text IS NOT NULL AND btrim(j.raw_text) <> ''
      AND j.title IS NOT NULL AND char_length(btrim(j.title)) >= 3
      AND btrim(j.title) !~* '""" + JUNK_TITLE_RE.replace("'", "''") + """'""" + filt + """
      AND NOT EXISTS (SELECT 1 FROM jobs a WHERE a.is_active AND a.company_id = j.company_id
                      AND job_url_norm_v1(a.source_url) = s.url)
    ORDER BY j.company_id, s.url, j.id DESC
    """


def _latest_run(cur, for_update=False):
    cur.execute(RUNS_DDL)
    cur.execute("SELECT * FROM pipeline_runs WHERE status <> 'skipped' ORDER BY id DESC LIMIT 1"
                + (" FOR UPDATE" if for_update else ""))
    return cur.fetchone()


@bp.get("/review")
@require_admin_key
def review_summary():
    """Everything the admin panel needs to decide on today's batch: the run
    and its step, what approve-all would do to the live site, and a
    per-company breakdown (sharp drops flagged, for information only)."""
    cur = get_cursor()
    run = _latest_run(cur)
    cur.connection.commit()
    cur.execute(
        """SELECT count(*) AS staged,
                  count(*) FILTER (WHERE review_status = 'approved' AND promoted_at IS NULL) AS ready,
                  count(*) FILTER (WHERE review_status = 'pending') AS pending,
                  count(*) FILTER (WHERE review_status = 'rejected') AS rejected
           FROM jobs_staging""")
    counts = cur.fetchone()
    cur.execute("""SELECT reject_reason AS reason, count(*) AS n FROM jobs_staging
                   WHERE review_status = 'rejected' GROUP BY 1 ORDER BY 2 DESC""")
    rejected = cur.fetchall()

    filt = _manual_removal_filter(cur)
    cur.execute("SELECT count(*) AS n FROM (" + _reactivate_ids_sql(filt) + ") r")
    reactivate = cur.fetchone()["n"]
    params = _params(run)
    health = _fetch_health(cur, params["run_id"])
    cur.execute(COMPANY_STATS_CTE + " SELECT decision, count(*) AS n FROM absent GROUP BY 1", params)
    decisions = {r["decision"]: r["n"] for r in cur.fetchall()}
    deactivate = sum(decisions.get(d, 0) for d in CLOSE_DECISIONS)
    cur.execute("SELECT count(*) AS n FROM (" + DUPLICATES_SQL + ") d", params)
    duplicates = cur.fetchone()["n"]
    # Live jobs of the run's type at companies whose scrape returned nothing
    # usable (failed, no careers page found, ...): kept, not verified.
    cur.execute(COMPANY_STATS_CTE + """
        SELECT count(*) AS jobs, count(DISTINCT j.company_id) AS companies
        FROM jobs j JOIN companies c ON c.id = j.company_id
        WHERE j.is_active
          AND (c.company_type = ANY(%(types)s::text[]) OR c.extra_company_types && %(types)s::text[])
          AND j.company_id NOT IN (SELECT company_id FROM scope)""", params)
    kept = cur.fetchone()

    cur.execute(
        COMPANY_STATS_CTE + """
        , staged AS (
            SELECT company_id,
                   count(*) FILTER (WHERE review_status = 'approved' AND promoted_at IS NULL) AS new_jobs,
                   count(*) FILTER (WHERE reject_reason = 'already in jobs') AS still_listed,
                   count(*) FILTER (WHERE review_status = 'rejected'
                                    AND coalesce(reject_reason, '') <> 'already in jobs') AS rejected
            FROM jobs_staging GROUP BY company_id
        )
        SELECT co.id AS company_id, co.name,
               coalesce(st.new_jobs, 0) AS new_jobs, coalesce(st.still_listed, 0) AS still_listed,
               coalesce(st.rejected, 0) AS rejected,
               coalesce(c.active, 0) AS active_now,
               coalesce(c.closing, 0) AS would_deactivate,
               coalesce(c.gone, 0) AS gone, coalesce(c.protected, false) AS protected,
               coalesce(c.sharp_drop, false) AS sharp_drop,
               (st.company_id IS NULL) AS returned_nothing,
               o.stage AS scrape_outcome
        FROM cflag c FULL JOIN staged st ON st.company_id = c.company_id
        JOIN companies co ON co.id = coalesce(st.company_id, c.company_id)
        LEFT JOIN outcome o ON o.company_id = co.id
        ORDER BY coalesce(c.sharp_drop, false) DESC, would_deactivate DESC, new_jobs DESC
        LIMIT 1000""", params)
    companies = cur.fetchall()
    cur.connection.commit()

    return jsonify({
        "run": run,
        "can_approve": bool(run and run["status"] == "awaiting_approval" and counts["staged"]),
        "staging": counts,
        "rejected_by_reason": rejected,
        "live_changes": {
            "promote_new_jobs": counts["ready"],
            "reactivate_returning_jobs": reactivate,
            "deactivate_gone_jobs": deactivate,
            # why: link_closed (its page says so), link_unclear (3 link checks
            # couldn't tell), missed_twice (not listed on
            # 2 scrapes in a row), not_scraped (needs_review etc.); kept:
            # keep_open (page shows it open), keep_wait (first miss / unclear)
            "not_listed_by_decision": decisions,
            "deactivate_duplicate_jobs": duplicates,
            "protected_companies": sum(1 for c in companies if c["protected"]),
            "unverified_jobs_kept": kept["jobs"],
            "unverified_companies": kept["companies"],
            "companies_checked": health["checked"],
            "failed_fetches": health["failed"],
            "sharp_drop_companies": sum(1 for c in companies if c["sharp_drop"]),
        },
        "companies": companies,
    })


@bp.get("/runs")
@require_admin_key
def list_runs():
    """Recent daily runs, newest first (skipped days included)."""
    limit = min(int(request.args.get("limit", 30)), 200)
    cur = get_cursor()
    cur.execute(RUNS_DDL)
    cur.execute("SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT %s", (limit,))
    rows = cur.fetchall()
    cur.connection.commit()
    return jsonify(rows)


@bp.post("/approve-all")
@require_admin_key
def approve_all():
    """The admin panel's "Approve all & promote" button. In one transaction:
    reactivate returning jobs, deactivate every job the scrape did not find
    for the run's company type (every deactivation logged in jobs_gone_log), promote
    every approved row, and empty jobs_staging.

    Body: {"run_id": <id from /review>, "approved_by": "<name>"}. Refused
    unless that run is the latest one and is 'awaiting_approval', so a batch
    that is still scraping can't be promoted half-done."""
    body = request.get_json(silent=True) or {}
    run_id = body.get("run_id")
    approved_by = (body.get("approved_by") or request.headers.get("X-Admin-User") or "admin")[:100]

    cur = get_cursor()
    try:
        run = _latest_run(cur, for_update=True)
        if not run or run["id"] != run_id or run["status"] != "awaiting_approval":
            cur.connection.rollback()
            return jsonify({"error": "Nothing to approve: that run isn't the latest batch waiting "
                                     "for approval", "run": run}), 409

        # Run-level breaker (not a per-company exception): if an automatic
        # promotion would deactivate more than AUTO_PROMOTE_MAX_GONE_SHARE of
        # the run's in-scope active jobs, the scrape itself probably broke
        # (browser crash, network outage). Stop and leave the batch waiting
        # for a person to approve it in the admin panel; nothing is promoted
        # or kept active by this, it only waits.
        if approved_by == "auto":
            # First: did the scrape itself work? The closure check below can't
            # see a run where most fetches failed (failed companies are left
            # out of it), so a broken run looked clean to it (run 26: 894 of
            # 964 fetches failed, 7,677 jobs closed). No per-company results
            # at all also means something broke.
            fail_limit = float(os.environ.get("AUTO_PROMOTE_MAX_FAILED_SHARE") or 0.2)
            health = _fetch_health(cur, run_id)
            if not health["checked"] or health["failed"] > fail_limit * health["checked"]:
                cur.connection.rollback()
                why = (f"{health['failed']} of {health['checked']} company fetches failed (over {fail_limit:.0%})"
                       if health["checked"] else "the scraper recorded no per-company results")
                return jsonify({"error": f"Auto-promote stopped: {why}. Check the scrape, then approve "
                                         f"or discard in the admin panel.",
                                "companies_checked": health["checked"],
                                "failed_fetches": health["failed"]}), 409

            limit = float(os.environ.get("AUTO_PROMOTE_MAX_GONE_SHARE") or 0.4)
            cur.execute(COMPANY_STATS_CTE + " SELECT coalesce(sum(active), 0)::bigint AS active, "
                        "coalesce(sum(closing), 0)::bigint AS gone FROM cflag",
                        _params(run))
            share = cur.fetchone()
            if share["active"] and share["gone"] > limit * share["active"]:
                cur.connection.rollback()
                return jsonify({"error": f"Auto-promote stopped: it would deactivate {share['gone']} of "
                                         f"{share['active']} active jobs (over {limit:.0%}). Check the scrape, "
                                         f"then approve in the admin panel.",
                                "would_deactivate": share["gone"], "active": share["active"]}), 409

        filt = _manual_removal_filter(cur)
        cur.execute("UPDATE jobs SET is_active = TRUE, scraped_at = now() WHERE id IN ("
                    + _reactivate_ids_sql(filt) + ")")
        reactivated = cur.rowcount

        params = _params(run)
        # Duplicates first (the same job twice, old "?_=" links), then jobs
        # the scrape no longer lists. Both logged in jobs_gone_log with why.
        cur.execute(
            "INSERT INTO jobs_gone_log (job_id, company_id, title, source_url, run_id, reason) "
            "SELECT d.id, d.company_id, d.title, d.source_url, %(run_id)s, 'duplicate_link' "
            "FROM (" + DUPLICATES_SQL + ") d", params)
        cur.execute("UPDATE jobs SET is_active = FALSE WHERE is_active AND id IN "
                    "(SELECT job_id FROM jobs_gone_log WHERE run_id = %s AND reason = 'duplicate_link')",
                    (run_id,))
        duplicates = cur.rowcount
        # Jobs this scrape didn't find, each with its decision (see
        # COMPANY_STATS_CTE). Closed ones are logged with the decision as the
        # reason; the rest are kept and their miss count updated.
        cur.execute("CREATE TEMP TABLE approve_absent ON COMMIT DROP AS " + COMPANY_STATS_CTE
                    + " SELECT id, company_id, title, source_url, stage, decision FROM absent", params)
        cur.execute(
            "INSERT INTO jobs_gone_log (job_id, company_id, title, source_url, run_id, reason) "
            "SELECT id, company_id, title, source_url, %(run_id)s, decision FROM approve_absent "
            "WHERE decision = ANY(%(close)s::text[])", params)
        cur.execute("UPDATE jobs SET is_active = FALSE WHERE is_active AND id IN "
                    "(SELECT id FROM approve_absent WHERE decision = ANY(%(close)s::text[]))", params)
        deactivated = cur.rowcount
        cur.execute("SELECT decision, count(*) AS n FROM approve_absent GROUP BY 1")
        decisions = {r["decision"]: r["n"] for r in cur.fetchall()}
        # Misses: a page that shows the job open resets it; a first miss on a
        # fully read list counts one (once per run); a partial list counts
        # nothing. Jobs this scrape did list, and closed jobs, start over.
        cur.execute("""
            INSERT INTO job_link_checks (job_id, misses, last_miss_run)
            SELECT id, CASE WHEN decision = 'keep_open' THEN 0 ELSE 1 END,
                   CASE WHEN decision = 'keep_open' THEN NULL ELSE %(run_id)s END
            FROM approve_absent
            WHERE decision = 'keep_open' OR (decision = 'keep_wait' AND stage = ANY(%(full)s::text[]))
            ON CONFLICT (job_id) DO UPDATE SET
                misses = CASE WHEN EXCLUDED.misses = 0 THEN 0
                              WHEN job_link_checks.last_miss_run = %(run_id)s THEN job_link_checks.misses
                              ELSE job_link_checks.misses + 1 END,
                last_miss_run = EXCLUDED.last_miss_run""", params)
        cur.execute("""
            DELETE FROM job_link_checks k USING jobs j
            WHERE k.job_id = j.id
              AND (k.job_id IN (SELECT id FROM approve_absent WHERE decision = ANY(%(close)s::text[]))
                   OR (j.is_active AND k.job_id NOT IN (SELECT id FROM approve_absent)
                       AND j.company_id IN (SELECT company_id FROM scrape_company_status
                                            WHERE run_id = %(run_id)s AND stage = ANY(%(returned)s::text[]))))
            """, params)

        cur.execute(
            """INSERT INTO jobs (company_id, title, department, location, date_posted, source_url, raw_text)
               SELECT company_id, title, department, location, date_posted, source_url, raw_text
               FROM jobs_staging WHERE review_status = 'approved' AND promoted_at IS NULL
               ON CONFLICT (company_id, source_url) WHERE source_url IS NOT NULL DO NOTHING""")
        promoted = cur.rowcount

        cur.execute("DELETE FROM jobs_staging")
        cleared = cur.rowcount

        cur.execute("SELECT count(*) AS n FROM jobs WHERE is_active")
        active_total = cur.fetchone()["n"]
        cur.execute("""SELECT count(*) AS n FROM jobs
                       WHERE is_active AND (raw_text IS NULL OR btrim(raw_text) = '')""")
        no_description = cur.fetchone()["n"]

        result = {
            "promoted": promoted,
            "reactivated": reactivated,
            "deactivated": deactivated,
            "not_listed_by_decision": decisions,
            "duplicates_closed": duplicates,
            "staging_rows_deleted": cleared,
            "active_jobs_total": active_total,
            "active_jobs_without_description": no_description,
        }
        cur.execute(
            """UPDATE pipeline_runs SET status = 'promoted', step = 'promoted', approved_at = now(),
                      approved_by = %s, result = %s WHERE id = %s""",
            (approved_by, psycopg2_json(result), run_id))
        cur.connection.commit()
    except Exception:
        cur.connection.rollback()
        raise
    return jsonify({"run_id": run_id, **result})


@bp.post("/discard")
@require_admin_key
def discard_batch():
    """Throw today's batch away without touching the live site (a bad scrape,
    or leftovers from a failed run). Body: {"run_id": <id>}. Refused while
    a run is still scraping."""
    body = request.get_json(silent=True) or {}
    run_id = body.get("run_id")
    cur = get_cursor()
    try:
        run = _latest_run(cur, for_update=True)
        if run and run["status"] == "running":
            cur.connection.rollback()
            return jsonify({"error": "A run is still in progress", "run": run}), 409
        if run and run_id is not None and run["id"] != run_id:
            cur.connection.rollback()
            return jsonify({"error": "That run isn't the latest batch", "run": run}), 409
        cur.execute("DELETE FROM jobs_staging")
        cleared = cur.rowcount
        if run and run["status"] in ("awaiting_approval", "failed"):
            cur.execute("""UPDATE pipeline_runs SET status = 'discarded', approved_at = now(),
                                  result = %s WHERE id = %s""",
                        (psycopg2_json({"staging_rows_deleted": cleared}), run["id"]))
        cur.connection.commit()
    except Exception:
        cur.connection.rollback()
        raise
    return jsonify({"run_id": run["id"] if run else None, "staging_rows_deleted": cleared})

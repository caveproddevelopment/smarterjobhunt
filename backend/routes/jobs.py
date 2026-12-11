import json
import logging
import re
import threading
import time
from datetime import date

import psycopg2
import psycopg2.extras
from flask import Blueprint, current_app, g, jsonify, request

import geo
from auth_utils import optional_auth
from db.connection import get_cursor

bp = Blueprint("jobs", __name__, url_prefix="/api")


# The backend's list of real Company Database categories (distinct from the
# 'both' filter value, which means "no restriction" rather than being a
# category itself). Kept in sync BY HAND with two other places, since Python
# and the frontend's JS can't share this literal directly:
#   - the CHECK (company_type IN (...)) constraints on companies.company_type
#     and saved_searches.company_type in db/schema.sql
#   - COMPANY_TYPES in frontend/src/lib/companyTypes.js
# Unknown values here are silently ignored (see the `if company_type in
# COMPANY_TYPES` checks below) rather than raising an error, so it's easy to
# forget this one when adding a database -- the symptom is the new filter
# quietly doing nothing instead of a visible failure.
COMPANY_TYPES = {"funded", "fortune500", "indianmajor", "midsize", "healthcare", "creative_jobs"}

# Job lists are paged 20 at a time and no request can get more than that,
# so the full listing can't be pulled (and exported) in one go.
PAGE_SIZE = 20


def _first_seen_arg():
    """?first_seen=YYYY-MM-DD from a HyperPosting link: jobs our scraper
    first saw on that day (UTC). jobs.scraped_at is set when a job is first
    promoted into jobs and isn't changed by later scrapes (only the
    reactivate step resets it). Returns a date, or None when missing or not
    a real date -- a bad value is ignored rather than erroring, same as an
    unknown company_type."""
    raw = request.args.get("first_seen", "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _paging_args():
    """(limit, offset) from ?limit=&offset=, with limit capped at PAGE_SIZE."""
    try:
        limit = int(request.args.get("limit", PAGE_SIZE))
    except ValueError:
        limit = PAGE_SIZE
    try:
        offset = int(request.args.get("offset", 0))
    except ValueError:
        offset = 0
    return max(1, min(limit, PAGE_SIZE)), max(0, offset)


def _has_premium_access(user_id):
    """Server-side backstop for every paywalled thing this API does: true
    only for a logged-in user with an active or trialing subscription
    (plan == 'pro' -- see _apply_subscription in routes/billing.py, which
    sets plan = 'pro' for both an active paid subscription and someone
    still inside their 7-day Stripe trial). Anonymous callers (user_id is
    None) always come back False.

    This mirrors the `plan === 'pro'` check the frontend already does
    (see JobListings.jsx / AccessExpiredModal for the title-search gate,
    JobCard.jsx's `isSubscribed = canApply` for the job-card-field blur)
    -- but a frontend check only decides whether the React app *bothers*
    to ask for the gated data. Nothing previously stopped a direct
    request to /api/jobs (title-driven or not) from getting the exact
    same paid results for free: title-driven search results were gated
    nowhere but the UI, and -- separately, and worse -- company,
    department, location and the real application URL
    (source_url/company_website) were always included in the plain-JSON
    /api/jobs response regardless of who was asking, with the "blur" that
    hides them from a non-subscriber being pure CSS the browser applies
    to already-delivered, DOM-readable plaintext. Anyone could read the
    real values straight out of the API response or the page DOM without
    ever subscribing.

    This function -- used both by the title-search reset and by the
    field-redaction step in list_jobs()/company_jobs() below -- closes
    both gaps by re-checking access here, independent of whatever the
    frontend did or didn't send, so the data itself never leaves the
    server for a caller who isn't entitled to see it.
    """
    # JobBeggar is now free: every signed-in user gets full access, no
    # subscription needed. Anonymous callers still get titles only.
    if user_id is None:
        return False
    cur = get_cursor()
    cur.execute("SELECT 1 FROM users WHERE id = %s", (user_id,))
    return cur.fetchone() is not None


def _premium_access_error(user_id):
    if _has_premium_access(user_id):
        return None
    return jsonify({"error": "Log in (free) to search jobs and see full details."}), 402


def _remember_last_search(title, variant_titles, offset, company_id, status_filter):
    """Save a subscriber's job-title search (title + the variant titles it
    was expanded to) as their last search, so Job Listings can pre-fill it
    next time. Only real title searches count: first page only (paging
    through results isn't a new search), and not the company / Track
    Applications lists."""
    if not title or offset or company_id or status_filter:
        return
    if not _has_premium_access(g.user_id):
        return
    # Variants arrive in ranked order; keep that order, drop duplicates.
    variants = list(dict.fromkeys(variant_titles))[:50]
    cur = get_cursor()
    cur.execute(
        """
        UPDATE users
        SET last_search_title = %s, last_search_variants = %s, last_searched_at = now()
        WHERE id = %s
        """,
        (title[:200], json.dumps(variants), g.user_id),
    )
    cur.connection.commit()


def _tokenize_title(title):
    """Split a search title into whitespace-separated terms for word-overlap
    scoring. e.g. "Senior Project Manager" -> ["Senior", "Project", "Manager"].
    """
    return [t for t in title.split() if t]


def _word_boundary_pattern(term):
    """Build a Postgres word-boundary regex (\\y...\\y) for a single term,
    escaping any regex metacharacters in the term itself first so terms like
    "C++" or "UX/UI" are matched literally rather than as regex syntax. \\y
    (not a bare substring) avoids short terms like "PM" false-positive
    matching inside an unrelated word.
    """
    return r"\y" + re.escape(term) + r"\y"


# Location box + distance slider. The slider goes up to 500 mi; 50 is what
# the frontend starts at, so it's also the fallback if none is sent.
DEFAULT_RADIUS_MILES = 50
MAX_RADIUS_MILES = 500


# The sidebar's Remote dropdown. 'include' (the default) applies no remote
# filter at all; 'only' keeps just remote jobs; 'exclude' drops them.
REMOTE_MODES = {"only", "include", "exclude"}


def remote_mode_from(value, legacy_remote_only=None):
    """Normalize a remote setting: 'only' | 'include' | 'exclude'.
    Accepts the old boolean remote_only too (older links and bookmarks), so
    remote_only=1 still means 'only'. Anything else is 'include'."""
    mode = (value or "").strip().lower() if isinstance(value, str) else ""
    if mode in REMOTE_MODES:
        return mode
    if isinstance(legacy_remote_only, str):
        legacy_remote_only = legacy_remote_only.strip().lower() in {"1", "true", "yes"}
    return "only" if legacy_remote_only else "include"


def _remote_filter(remote_mode):
    """(sql, params) for the Remote dropdown, or (None, []) for 'include'.
    Word-boundary matched (same \\y helper the title scoring uses):
      'only'    -- title, location, or the full scraped description
                   mentions "remote" (e.g. location "Remote (US)" counts
                   even when the title doesn't say it).
      'exclude' -- ("None") neither the title nor the location says
                   "remote". The description isn't checked: plenty of
                   on-site postings mention remote work in passing, and
                   they shouldn't disappear.
    """
    pattern = _word_boundary_pattern("remote")
    if remote_mode == "only":
        return "(j.title ~* %s OR j.location ~* %s OR j.raw_text ~* %s)", [pattern, pattern, pattern]
    if remote_mode == "exclude":
        return "NOT (j.title ~* %s OR COALESCE(j.location, '') ~* %s)", [pattern, pattern]
    return None, []


def _location_filter(cur, remote_mode="include"):
    """WHERE clause for the Location box + distance slider.

    Returns (sql, params, meta). sql is None when no location was typed or
    it couldn't be recognised -- in that case nothing is filtered and
    meta carries {"location_not_found": true} so the page can say so.

    Job locations are free text, so instead of storing coordinates this
    looks at every distinct location string once (cheap: a few thousand at
    most, and geo.py caches each parse), keeps the ones inside the radius,
    and filters with location = ANY(...). Remote jobs are kept too --
    judged by "remote" in the title or location only, not the description,
    which often mentions remote work for on-site roles -- unless the
    Remote dropdown is 'exclude' ("None"), in which case only jobs placed
    inside the radius count.
    """
    text = request.args.get("location", "").strip()
    if not text:
        return None, [], {}
    try:
        radius = float(request.args.get("radius_miles", DEFAULT_RADIUS_MILES))
    except ValueError:
        radius = DEFAULT_RADIUS_MILES
    radius = max(0.0, min(radius, MAX_RADIUS_MILES))

    place = geo.resolve_query(text)
    if place is None:
        return None, [], {"location_not_found": True, "location_query": text}

    cur.execute("SELECT DISTINCT location FROM jobs WHERE location IS NOT NULL AND location <> ''")
    matching = [row["location"] for row in cur.fetchall()
                if geo.location_matches(row["location"], place, radius)]

    meta = {
        "location_resolved": place.label,
        "location_kind": place.kind,
        "radius_miles": radius,
    }
    if remote_mode == "exclude":
        return "(j.location = ANY(%s))", [matching], meta
    remote_pattern = _word_boundary_pattern("remote")
    sql = "(j.location = ANY(%s) OR j.title ~* %s OR j.location ~* %s)"
    return sql, [matching, remote_pattern, remote_pattern], meta


def _description_boost_expr(terms):
    """0-100 weighted word-overlap score of the search terms against a
    job's description (j.raw_text). Same per-word CASE-sum shape as
    _title_score_expr, just against a different column.

    Called multiple times by list_jobs -- each occurrence in the final SQL
    needs its own copy of the returned params spliced in at the matching
    position, since psycopg2 params are positional.

    Returns (sql_expr, params), or (None, []) when there are no terms (e.g.
    an empty/no-title search). Deliberately NOT a bare literal like "0" when
    unused directly in things like ORDER BY -- see the individual call
    sites below, which each substitute their own literal for the "nothing
    to score" case rather than reusing this return value directly as SQL
    text.

    Perf note: this is a regex scan of raw_text across every j.is_active
    row in scope. Fine at current scale (hundreds of jobs); if the jobs
    table grows into the tens of thousands, revisit with a tsvector + GIN
    index instead of a live regex scan -- same caution the ingestion
    agent's job_sink.py already flagged for this field back when it was
    still a MySQL FULLTEXT-index note.
    """
    if not terms:
        return None, []
    percent_per_term = 100.0 / len(terms)
    score_terms = []
    params = []
    for term in terms:
        score_terms.append(
            f"(CASE WHEN j.raw_text ~* %s THEN {percent_per_term} ELSE 0 END)"
        )
        params.append(_word_boundary_pattern(term))
    return "(" + " + ".join(score_terms) + ")", params


def _title_score_expr(terms):
    """0-100 weighted word-overlap score of the search terms against a
    job's title -- same per-word CASE-sum shape as _description_boost_expr,
    just against j.title instead of j.raw_text. This is the *raw*
    word-overlap score only; it doesn't know about exact phrase/variant
    hits -- see _effective_title_expr, which layers that on top.

    Returns (sql_expr, params), or (None, []) when there are no terms.
    """
    if not terms:
        return None, []
    percent_per_term = 100.0 / len(terms)
    score_terms = []
    params = []
    for term in terms:
        score_terms.append(
            f"(CASE WHEN j.title ~* %s THEN {percent_per_term} ELSE 0 END)"
        )
        params.append(_word_boundary_pattern(term))
    return "(" + " + ".join(score_terms) + ")", params


def _phrase_match_expr(candidates):
    """Boolean SQL expression: true if j.title ILIKE's any of the given
    exact phrases -- the typed title itself plus its up-to-15 cached
    variants, e.g. searching "PM" but a job titled "Senior Product
    Manager" hits the "Product Manager" variant. This is a substring
    check on the literal phrase, independent of the word-overlap scoring
    in _title_score_expr.

    Returns (sql_expr, params), or (None, []) when there are no candidates
    to check.
    """
    if not candidates:
        return None, []
    parts = []
    params = []
    for candidate in candidates:
        parts.append("j.title ILIKE %s")
        params.append(f"%{candidate}%")
    return "(" + " OR ".join(parts) + ")", params


def _effective_title_expr(phrase_expr, phrase_params, title_score_expr, title_score_params):
    """The title-side score used everywhere below: an exact ILIKE hit on
    the typed title OR any of its cached variants counts as a full 100 --
    a literal phrase match is a stronger signal than any partial
    word-overlap total could be. Without this boost, a job pulled in via a
    variant phrase that shares none of the *typed* words (e.g. typing
    "Technical Program Manager" but matching the cached variant "Product
    Owner") would still be scored only against the typed words, showing a
    low, disconnected percentage unrelated to why it actually matched.
    Falls back to the bag-of-words word-overlap score (_title_score_expr)
    when there's no phrase hit.

    Returns (sql_expr, params). Always returns a real numeric expression
    (COALESCEd to 0), never None, so every caller below can embed it
    directly without its own None-handling.
    """
    title_part = title_score_expr if title_score_expr is not None else "0"
    if phrase_expr is None:
        return f"COALESCE(({title_part}), 0)", list(title_score_params)
    return (
        f"(CASE WHEN {phrase_expr} THEN 100 ELSE COALESCE(({title_part}), 0) END)",
        [*phrase_params, *title_score_params],
    )


def _description_phrase_expr(candidates):
    """Boolean SQL expression: true if the job's description (j.raw_text)
    contains the typed title or one of its cached variants as a whole
    phrase, e.g. "Program Manager" or "Delivery Manager". One case-
    insensitive regex alternation instead of N separate ILIKEs: a single
    pass over the text, which matters on 300k+ descriptions.

    Returns (sql_expr, params), or (None, []) when there are no candidates.
    """
    phrases = [c.strip() for c in candidates if c and c.strip()]
    if not phrases:
        return None, []
    pattern = "(" + "|".join(re.escape(p) for p in phrases) + ")"
    return "(COALESCE(j.raw_text, '') ~* %s)", [pattern]


def _inclusion_gate_expr(effective_title_expr, effective_title_params, desc_phrase_expr, desc_phrase_params):
    """Whether a job qualifies for the search results at all. Either:

      * the title is a full match -- it contains the typed title or one of
        its variants (phrase hit, scored 100 by _effective_title_expr), or
        it contains EVERY typed word ("Manager, Clinical Program" for
        "Program Manager"); or
      * the description contains the typed title or one of its variants as
        a whole phrase (_description_phrase_expr).

    Matching only some of the words no longer qualifies: under the old
    rule (score >= 50) a "Program Manager" search pulled in every "Store
    Manager" title and every job whose description merely mentioned
    "manager" -- about 69k of 72k results in production (Nov 2026). The
    description word score still feeds the ranking and match %, it just
    can't add jobs on its own any more.

    ROUND(...) >= 100 because several equal fractional per-word scores
    (e.g. 3 x 33.33) can sum to a hair under 100.
    """
    if desc_phrase_expr is None:
        return f"(ROUND(({effective_title_expr})) >= 100)", list(effective_title_params)
    expr = f"(ROUND(({effective_title_expr})) >= 100 OR {desc_phrase_expr})"
    return expr, [*effective_title_params, *desc_phrase_params]


def _search_match_percent_expr(effective_title_expr, effective_title_params, desc_score_expr, desc_score_params):
    """The 0-100 "match %" shown on each job card: the (phrase-boosted)
    title score when the title is a full match (same ROUND >= 100 check as
    _inclusion_gate_expr), otherwise the description word-overlap score --
    i.e. the job got in through its description, so the card shows how
    well the description matches rather than the title's partial score.

    effective_title_expr appears TWICE in the text below (once in the WHEN
    condition, once in the THEN branch), so its params need to be spliced
    in twice to match; desc_score_expr appears once, in ELSE.
    """
    desc_part = desc_score_expr if desc_score_expr is not None else "0"
    desc_part_params = list(desc_score_params) if desc_score_expr is not None else []
    expr = (
        f"ROUND(CASE WHEN ROUND(({effective_title_expr})) >= 100 "
        f"THEN ({effective_title_expr}) ELSE ({desc_part}) END)::int"
    )
    return expr, [*effective_title_params, *effective_title_params, *desc_part_params]


def _top_tier_expr(effective_title_expr, effective_title_params, desc_score_expr, desc_score_params):
    """True only when EVERY typed word is present in both the title (or an
    exact phrase/variant hit) AND the description -- the "perfect match"
    tier that sorts above everything else, newest first (see the ORDER BY
    in list_jobs). Both sides are ROUNDed before comparing to 100: summing
    several equal fractional term scores (e.g. three terms at 100/3 each)
    can land a hair off 100 due to floating-point rounding, so an exact
    `= 100` check on the raw float could silently miss a job that actually
    matched every word.

    effective_title_expr's params need splicing in once here; desc_score_expr's
    likewise once.
    """
    desc_part = desc_score_expr if desc_score_expr is not None else "0"
    desc_part_params = list(desc_score_params) if desc_score_expr is not None else []
    expr = f"(ROUND(({effective_title_expr})) = 100 AND ROUND(({desc_part})) = 100)"
    return expr, [*effective_title_params, *desc_part_params]


SEARCH_TIMEOUT_MS = 25000


def _search_timed_out(cur):
    cur.connection.rollback()
    log.warning("job search hit the %d ms limit: %s", SEARCH_TIMEOUT_MS, request.query_string[:300])
    return jsonify({"error": "This search took too long. Try a narrower search or an earlier page."}), 503


@bp.get("/jobs")
@optional_auth
def list_jobs():
    title = request.args.get("title", "").strip()
    variant_titles = [v.strip() for v in request.args.getlist("variant_title") if v.strip()]
    posted_days = request.args.get("posted_days", "").strip()
    # Handle multiple company_type parameters - get all of them as a list
    company_types = [ct.strip().lower() for ct in request.args.getlist("company_type") if ct.strip()]
    # If no company types specified, treat as all types
    if not company_types:
        company_types = []
    company_id = request.args.get("company_id", "").strip()
    status_filter = request.args.get("status", "").strip().lower()
    remote_mode = remote_mode_from(request.args.get("remote"), request.args.get("remote_only"))
    limit, offset = _paging_args()

    # A job title is required to search. The only no-title lists are the
    # scoped ones: a single company ("See them all"), the user's own
    # Track Applications history, and a Company Database picked from a
    # landing-page badge (company_type). Never "every job, all titles".
    if not (title or variant_titles or company_id or status_filter or company_types):
        return jsonify({"error": "A job title is required to search."}), 400

    _remember_last_search(title, variant_titles, offset, company_id, status_filter)

    where = []
    params = []

    terms = _tokenize_title(title) if title else []

    # Computed once, up front, so they're available for the WHERE-clause
    # gating below and again for the SELECT-list percent/tier columns.
    desc_score_expr, desc_score_params = _description_boost_expr(terms)
    title_score_expr, title_score_params = _title_score_expr(terms)

    # "Track Applications" (Applied / Rejected / All) is a history view of
    # what the user has marked, not a normal browse -- a job they applied
    # to may have gone inactive since, and they still want it to show up,
    # so is_active is skipped entirely whenever this mode is on.
    if status_filter not in {"applied", "rejected", "tracked"}:
        where.append("j.is_active = true")

    # Title-driven search is active whenever either a typed title or at
    # least one variant pill is present -- same gate the old code used.
    # variant_titles is already pre-filtered to non-empty strings above,
    # so titled_search_active implies there's always at least one real
    # candidate phrase to check (title itself, or a variant).
    titled_search_active = bool(title or variant_titles)

    if titled_search_active:
        candidates = [c for c in [title, *variant_titles] if c]
        phrase_expr, phrase_params = _phrase_match_expr(candidates)
        effective_title_expr, effective_title_params = _effective_title_expr(
            phrase_expr, phrase_params, title_score_expr, title_score_params
        )

        desc_phrase_expr, desc_phrase_params = _description_phrase_expr(candidates)
        gate_expr, gate_params = _inclusion_gate_expr(
            effective_title_expr, effective_title_params, desc_phrase_expr, desc_phrase_params
        )
        where.append(gate_expr)
        params.extend(gate_params)

        search_match_expr, search_match_params = _search_match_percent_expr(
            effective_title_expr, effective_title_params, desc_score_expr, desc_score_params
        )
        top_tier_expr, top_tier_params = _top_tier_expr(
            effective_title_expr, effective_title_params, desc_score_expr, desc_score_params
        )
    else:
        # Pure browse, no title/variant typed -- nothing to score against,
        # so no match % and no "perfect match" tier; sort falls straight
        # through to the AI match score (if any) then plain recency, same
        # as before this feature existed.
        search_match_expr, search_match_params = None, []
        top_tier_expr, top_tier_params = "false", []

    if posted_days:
        where.append("j.date_posted >= CURRENT_DATE - %s::interval")
        params.append(f"{int(posted_days)} days")

    first_seen = _first_seen_arg()
    if first_seen:
        where.append("(j.scraped_at AT TIME ZONE 'UTC')::date = %s")
        params.append(first_seen)

    # Handle multiple company types - filter to only valid ones
    valid_company_types = [ct for ct in company_types if ct in COMPANY_TYPES]
    if valid_company_types:
        # Main company_type, or any of extra_company_types (a company can be
        # in more than one database, e.g. Adobe is Fortune 500 and creative_jobs).
        placeholders = ", ".join(["%s"] * len(valid_company_types))
        where.append(f"(c.company_type IN ({placeholders}) OR c.extra_company_types && %s::text[])")
        params.extend(valid_company_types)
        params.append(valid_company_types)

    # Remote dropdown in the sidebar (see _remote_filter).
    remote_sql, remote_params = _remote_filter(remote_mode)
    if remote_sql:
        where.append(remote_sql)
        params.extend(remote_params)

    cur = get_cursor()
    location_sql, location_params, location_meta = _location_filter(cur, remote_mode)
    if location_sql:
        where.append(location_sql)
        params.extend(location_params)

    # "See them all" on a job card: scope to exactly one company by id
    # (never by name -- company names aren't guaranteed unique, id is).
    # The frontend sends no title/variant/posted_days/company_type filters
    # alongside this, so in practice it's the only clause besides is_active.
    if company_id:
        where.append("c.id = %s")
        params.append(int(company_id))

    # Scopes to the current user's application-tracking history instead of
    # the normal title-driven search. Checked against the fixed set above,
    # never interpolated from raw input, so the f-string below stays safe.
    # For a logged-out user g.user_id is None, the join below never matches
    # anything, s.status comes back NULL for every row, and these clauses
    # naturally filter down to zero results rather than erroring.
    if status_filter == "applied":
        where.append("s.status = 'applied'")
    elif status_filter == "rejected":
        where.append("s.status = 'rejected'")
    elif status_filter == "neither":
        # Unlike the other branches, "IS NULL" is true for every row once the
        # LEFT JOIN can't match anything (logged-out g.user_id is None) --
        # the opposite of what applied/rejected/tracked naturally fall back
        # to. Guard explicitly so a logged-out caller still gets zero rows,
        # matching the Track Applications section being hidden until login.
        where.append("s.status IS NULL" if g.user_id is not None else "false")
    elif status_filter == "tracked":
        where.append("s.status IS NOT NULL")
    # No status filter (the normal "All" list): every job, marked or not.
    # Only "Neither" leaves out the jobs the user has marked.

    where_clause = " AND ".join(where) if where else "true"

    # Sort dropdown above the list. "newest" (default): date posted, newest
    # first. "match": best match first (AI match score, then jobs matching
    # every word in title and description, then match %), newest within ties.
    # Fixed SQL text per option, never built from user input.
    sort = request.args.get("sort", "newest").strip().lower()
    if sort == "match":
        order_by = """
            match DESC NULLS LAST,
            is_perfect_match DESC,
            CASE WHEN is_perfect_match THEN date_posted END DESC NULLS LAST,
            CASE WHEN NOT is_perfect_match THEN search_match_percent END DESC NULLS LAST,
            date_posted DESC, id DESC"""
    else:
        order_by = "date_posted DESC, id DESC"

    count_query = f"""
        SELECT count(*)
        FROM jobs j
        JOIN companies c ON c.id = j.company_id
        LEFT JOIN user_job_status s ON s.job_id = j.id AND s.user_id = %s
        WHERE {where_clause}
    """
    # A search that runs this long is stuck, not slow: give the worker back
    # (there are only a few) instead of holding it for gunicorn's 10 minutes.
    cur.execute("SET LOCAL statement_timeout = %s", (f"{SEARCH_TIMEOUT_MS}ms",))
    try:
        cur.execute(count_query, [g.user_id, *params])
    except psycopg2.errors.QueryCanceled:
        return _search_timed_out(cur)
    total_count = cur.fetchone()["count"]

    # NOTE: the inner SELECT is wrapped in a derived table ("results") on
    # purpose. Postgres only resolves a SELECT-list alias (is_perfect_match,
    # search_match_percent) as a bare top-level ORDER BY item -- e.g. plain
    # `is_perfect_match DESC` works fine. But the moment that alias sits
    # inside a larger expression, like the CASE statements below, Postgres
    # stops treating it as an alias and tries to resolve it as a real input
    # column on jobs/companies/job_matches/user_job_status instead, which
    # doesn't exist -> UndefinedColumn. Wrapping in a subquery makes
    # is_perfect_match/search_match_percent/match/date_posted genuine output
    # columns of "results", so the outer ORDER BY can reference them freely
    # inside CASE expressions. Purely a SQL-text restructure -- doesn't
    # change the params list or their order at all.
    # other_jobs_at_company is counted in the outermost SELECT, i.e. only for
    # the page of rows actually returned. Inside "results" it was counted for
    # every row before the sort and OFFSET, so a deep page of a big search
    # (page 399 of 7,975 jobs) ran ~8,000 per-company counts and never
    # finished. The page is re-sorted by the same order outside, since a
    # derived table's order isn't guaranteed to carry through.
    query = f"""
        SELECT page.*, (
            SELECT count(*) FROM jobs j2
            WHERE j2.company_id = page.company_id AND j2.is_active AND j2.id != page.id
        ) AS other_jobs_at_company
        FROM (
        SELECT * FROM (
            SELECT
                j.id,
                j.title,
                j.department,
                j.location,
                j.date_posted,
                j.source_url,
                (j.source_url IS NOT NULL OR c.website IS NOT NULL) AS has_apply_url,
                c.id AS company_id,
                c.name AS company,
                c.website AS company_website,
                c.company_type AS company_type,
                m.match_percent AS match,
                {search_match_expr if search_match_expr is not None else 'NULL'} AS search_match_percent,
                {top_tier_expr} AS is_perfect_match,
                s.status,
                s.reason_rejected
            FROM jobs j
            JOIN companies c ON c.id = j.company_id
            LEFT JOIN job_matches m ON m.job_id = j.id AND m.user_id = %s
            LEFT JOIN user_job_status s ON s.job_id = j.id AND s.user_id = %s
            WHERE {where_clause}
        ) AS results
        ORDER BY {order_by}
        LIMIT %s OFFSET %s
        ) AS page
        ORDER BY {order_by}
    """
    # Order must match the placeholders left-to-right in the text above:
    # search_match_percent's params, then is_perfect_match's, then the two
    # join conditions, then the WHERE clause's own params (gate + the
    # simple filters appended after it), then LIMIT/OFFSET. Unchanged by
    # the subquery wrap above -- no new placeholders were introduced.
    full_params = [
        *search_match_params,
        *top_tier_params,
        g.user_id,
        g.user_id,
        *params,
        limit,
        offset,
    ]

    try:
        cur.execute(query, full_params)
    except psycopg2.errors.QueryCanceled:
        return _search_timed_out(cur)
    jobs = cur.fetchall()

    # Non-subscribers receive only the title. The frontend renders synthetic
    # blurred placeholders for every other field, so real details and URLs
    # cannot be recovered from the browser or the network response.
    if not _has_premium_access(g.user_id):
        for job in jobs:
            job_id = job["id"]
            title = job["title"]
            job.clear()
            job["id"] = job_id
            job["title"] = title

    return jsonify({"jobs": jobs, "count": len(jobs), "total_count": total_count, **location_meta})


@bp.get("/jobs/variant-counts")
@optional_auth
def variant_counts():
    """How many active jobs match each of the given title variants, one at a
    time -- e.g. {"Product Owner": 4, "Senior Product Manager": 0, ...}.
    Powers the clickable "Also matching" pills: a variant with a count of 0
    isn't worth letting someone click into. Each variant is counted on its
    own (never OR'd with the others or with the main title), since a click
    on a pill should show ONLY that variant's jobs. posted_days/funding,
    remote and location/radius_miles are accepted so the counts match whatever's currently applied everywhere
    else on the page.
    """
    variant_titles = [v.strip() for v in request.args.getlist("variant_title") if v.strip()]
    posted_days = request.args.get("posted_days", "").strip()
    # Handle multiple company_type parameters
    company_types = [ct.strip().lower() for ct in request.args.getlist("company_type") if ct.strip()]
    if not company_types:
        company_types = []

    if not variant_titles:
        return jsonify({"counts": {}})

    # Note the doubled %% -- these are literal wildcard characters sitting
    # in the query text itself (not a bound parameter), and psycopg2 treats
    # a bare % in the query as the start of a %s/%(name)s placeholder once
    # any parameters are being passed, so it must be escaped.
    where = ["j.is_active = true", "j.title ILIKE '%%' || v.title || '%%'"]
    params = []

    if posted_days:
        where.append("j.date_posted >= CURRENT_DATE - %s::interval")
        params.append(f"{int(posted_days)} days")

    first_seen = _first_seen_arg()
    if first_seen:
        where.append("(j.scraped_at AT TIME ZONE 'UTC')::date = %s")
        params.append(first_seen)

    # Handle multiple company types - filter to only valid ones
    valid_company_types = [ct for ct in company_types if ct in COMPANY_TYPES]
    if valid_company_types:
        # Main company_type, or any of extra_company_types (a company can be
        # in more than one database, e.g. Adobe is Fortune 500 and creative_jobs).
        placeholders = ", ".join(["%s"] * len(valid_company_types))
        where.append(f"(c.company_type IN ({placeholders}) OR c.extra_company_types && %s::text[])")
        params.extend(valid_company_types)
        params.append(valid_company_types)

    # Same Remote dropdown as the listing, so a pill's count matches what
    # clicking it shows.
    remote_mode = remote_mode_from(request.args.get("remote"), request.args.get("remote_only"))
    remote_sql, remote_params = _remote_filter(remote_mode)
    if remote_sql:
        where.append(remote_sql)
        params.extend(remote_params)

    cur = get_cursor()
    location_sql, location_params, _ = _location_filter(cur, remote_mode)
    if location_sql:
        where.append(location_sql)
        params.extend(location_params)

    where_clause = " AND ".join(where)

    # A correlated subquery per unnested variant keeps each count
    # independent (no cross-variant double counting) while still costing a
    # single round trip to the DB for all 15 variants.
    query = f"""
        SELECT
            v.title AS variant_title,
            (
                SELECT count(*)
                FROM jobs j
                JOIN companies c ON c.id = j.company_id
                WHERE {where_clause}
            ) AS job_count
        FROM unnest(%s::text[]) WITH ORDINALITY AS v(title, ord)
        ORDER BY v.ord
    """
    full_params = [*params, variant_titles]

    cur.execute(query, full_params)
    rows = cur.fetchall()

    counts = {row["variant_title"]: row["job_count"] for row in rows}
    return jsonify({"counts": counts})


# ---- cached site-wide totals ---------------------------------------------
#
# Counting active jobs reads the whole jobs table (870k+ rows, most of them
# inactive history), which takes 10+ seconds when the table isn't in memory
# -- and the backend has few workers, so one slow count held up every other
# visitor. These totals only change when a scrape batch is promoted, so each
# worker keeps them for TOTALS_TTL seconds. After that it still answers at
# once with the last value and recounts in a background thread, so a visitor
# only ever waits on the very first count after a deploy.

TOTALS_TTL = 600
_totals = {}                  # name -> (monotonic time, value)
_totals_refreshing = set()
_totals_lock = threading.Lock()
log = logging.getLogger(__name__)


def _cached_totals(name, compute):
    now = time.monotonic()
    hit = _totals.get(name)
    if hit and now - hit[0] < TOTALS_TTL:
        return hit[1]
    if hit:
        with _totals_lock:
            start = name not in _totals_refreshing
            _totals_refreshing.add(name)
        if start:
            dsn = current_app.config["DATABASE_URL"]
            threading.Thread(target=_refresh_totals, args=(name, compute, dsn), daemon=True).start()
        return hit[1]
    value = compute(get_cursor())
    _totals[name] = (time.monotonic(), value)
    return value


def _refresh_totals(name, compute, dsn):
    """Recount on a connection of its own (the request pool is not shared
    with threads)."""
    try:
        conn = psycopg2.connect(dsn)
        try:
            value = compute(conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor))
            _totals[name] = (time.monotonic(), value)
        finally:
            conn.close()
    except Exception:
        log.exception("refreshing cached totals %r failed; keeping the old value", name)
    finally:
        with _totals_lock:
            _totals_refreshing.discard(name)


def _site_stats(cur):
    cur.execute(
        """
        SELECT
            (SELECT count(*) FROM companies) AS company_count,
            (SELECT count(*)
               FROM jobs j
              WHERE j.is_active = true) AS job_count
        """
    )
    row = cur.fetchone()
    return {
        "company_count": row["company_count"],
        "job_count": row["job_count"],
    }


@bp.get("/stats")
@optional_auth
def site_stats():
    """Site-wide totals for the landing page counters (cached, see above).

    company_count is every company row the scraping agent tracks -- NOT
    scoped to whether it currently has an active, displayable job (that
    previously undercounted badly, e.g. ~27 instead of ~5,500+, since most
    tracked companies don't have a matching job at any given moment).

    job_count is every active job, including ones with no department or
    location, so it matches what a visitor sees once they click through.
    """
    return jsonify(_cached_totals("site_stats", _site_stats))


def _company_type_counts(cur):
    cur.execute(
        """
        SELECT t.company_type, count(*) AS job_count
        FROM jobs j
        JOIN companies c ON c.id = j.company_id
        CROSS JOIN LATERAL (
            SELECT DISTINCT unnest(array_prepend(c.company_type, c.extra_company_types)) AS company_type
        ) t
        WHERE j.is_active = true
        GROUP BY t.company_type
        """
    )
    rows = cur.fetchall()

    # Keep the response keyed by every real company database, plus "all"
    # for the unfiltered view. "both" is retained as a backwards-compatible
    # alias for clients that still expect the old two-database response.
    counts = {company_type: 0 for company_type in COMPANY_TYPES}
    for row in rows:
        if row["company_type"] in counts:
            counts[row["company_type"]] = row["job_count"]

    # Not sum(counts): a company in two databases (extra_company_types)
    # appears in both rows above, so its jobs would be counted twice.
    cur.execute("SELECT count(*) AS n FROM jobs WHERE is_active = true AND company_id IS NOT NULL")
    counts["all"] = cur.fetchone()["n"]
    counts["both"] = counts["all"]
    return {"counts": counts}


@bp.get("/jobs/company-type-counts")
@optional_auth
def company_type_counts():
    """Total active jobs in each company database (cached, see above), e.g.
    {"funded": 1025, "fortune500": 1500, "both": 2525}. Powers the counts
    shown next to "Funded Startups" / "Fortune 500" / "Both" in the
    sidebar. Not scoped to title, posted_days, or any other search filter --
    just the total size of each database (every active job, including ones
    with no department or location).
    """
    return jsonify(_cached_totals("company_type_counts", _company_type_counts))


@bp.get("/companies/<int:company_id>/jobs")
@optional_auth
def company_jobs(company_id):
    cur = get_cursor()
    cur.execute(
        """
        SELECT
            j.id, j.title, j.department, j.location, j.date_posted,
            m.match_percent AS match
        FROM jobs j
        LEFT JOIN job_matches m ON m.job_id = j.id AND m.user_id = %s
        WHERE j.company_id = %s AND j.is_active = true
        ORDER BY j.date_posted DESC
        LIMIT %s OFFSET %s
        """,
        (g.user_id, company_id, *_paging_args()),
    )
    jobs = cur.fetchall()

    if not _has_premium_access(g.user_id):
        for job in jobs:
            job_id = job["id"]
            title = job["title"]
            job.clear()
            job["id"] = job_id
            job["title"] = title

    return jsonify({"jobs": jobs})

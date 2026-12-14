"""Strip tracking and cache-buster parameters from a job link.

A job is identified by (company_id, source_url). Some sites add a parameter
that changes on every page load -- Apploi (SYNERGY HomeCare) adds
?_=<timestamp> -- so every scrape looked like a brand-new job and the old
rows were never matched again. That produced ~5,500 duplicate active jobs.

Only parameters that never identify a job are removed: utm_*, click ids
(gclid, fbclid, ...) and the cache-buster "_" (any value: run 27 showed
Synergy links still carrying "_=" after the first version, which only
dropped 10+ digit values). Everything else is kept as is: many sites carry
the job id in the query (gh_jid, jobId, id, req, ...).

2026-12-14 (v2): this is plain text substitution, and the SAME three
substitutions run in Postgres as job_url_norm_v1() (backend/routes/staging.py
and run_daily_cycle.py create it). The backend matches live jobs to a scrape
on job_url_norm_v1(source_url) on both sides, so rows stored before this fix
(still carrying "_=...") match too. Keep the patterns here and in
JOB_URL_NORM_SQL identical.
"""
import re

# One query parameter that never identifies a job, with the "?" or "&" in
# front of it (kept, so the next step can tidy the separators).
_DROP = re.compile(
    r"([?&])(?:utm_[^=&#]*|gclid|fbclid|msclkid|dclid|yclid|mc_cid|mc_eid|_)=[^&#]*",
    re.IGNORECASE)
_SEP_RUN = re.compile(r"([?&])&+")          # "?&id=1" -> "?id=1", "a&&b" -> "a&b"
_TRAILING = re.compile(r"[?&]+(#|$)")       # "x?" -> "x", "x?id=1&#f" -> "x?id=1#f"


def normalize_job_url(url: str) -> str:
    """Same link without tracking / cache-buster parameters. A link with
    nothing to remove comes back exactly as it was."""
    if not url or ("?" not in url and "&" not in url):
        return url
    # All three steps always run, exactly like job_url_norm_v1(), so Python
    # and Postgres give the same answer for every link.
    out = _DROP.sub(r"\1", url)
    out = _SEP_RUN.sub(r"\1", out)
    return _TRAILING.sub(r"\1", out)


# Postgres version of normalize_job_url(), created by the backend and the
# daily cycle. Versioned name: created once if missing (CREATE OR REPLACE on
# every request can collide between concurrent transactions). Change the
# patterns -> bump the version everywhere it's used.
JOB_URL_NORM_SQL = r"""
DO $$ BEGIN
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
"""

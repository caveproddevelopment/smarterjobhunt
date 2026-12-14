"""Strip tracking and cache-buster parameters from a job link (2026-12-14).

A job is identified by (company_id, source_url). Some sites add a parameter
that changes on every page load -- Apploi (SYNERGY HomeCare) adds
?_=<timestamp> -- so every scrape looked like a brand-new job and the old
rows were never matched again. That produced ~5,500 duplicate active jobs.

Only parameters that never identify a job are removed. Everything else is
kept as is: many sites carry the job id in the query (gh_jid, jobId, id,
req, ...), and some single-page sites carry it in the #fragment, so neither
is touched.
"""
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Exact names (lower-cased) that are tracking only.
_DROP_EXACT = {"gclid", "fbclid", "msclkid", "dclid", "yclid", "mc_cid", "mc_eid"}
_DROP_PREFIX = ("utm_",)
# jQuery-style cache buster: "_" whose value is a 10+ digit timestamp.
_CACHE_BUSTER = re.compile(r"^\d{10,}$")


def _drop(key: str, value: str) -> bool:
    k = key.lower()
    if k in _DROP_EXACT or k.startswith(_DROP_PREFIX):
        return True
    return k == "_" and bool(_CACHE_BUSTER.match(value or ""))


def normalize_job_url(url: str) -> str:
    """Same link without tracking / cache-buster parameters. Returns the
    input unchanged when there is nothing to remove or it can't be parsed."""
    if not url or "?" not in url:
        return url
    try:
        parts = urlsplit(url)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        return url
    kept = [(k, v) for k, v in pairs if not _drop(k, v)]
    if len(kept) == len(pairs):
        return url                      # nothing removed: keep the exact original
    return urlunsplit(parts._replace(query=urlencode(kept, doseq=True)))

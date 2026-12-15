"""Check one job's own link: is the posting still open?

Used after the scrape (run_daily_cycle.py, step "link_check") for every live
job the scrape didn't find. The backend closes a job when its link says it is
closed, and keeps it when its link shows it open: a website scrape often
misses jobs that are still posted (run 28: SOL Mental Health, 10x Genomics,
Belite Bio and others lost open jobs). When the link can't tell, it is
checked again (3 tries in all, run_daily_cycle.py LINK_CHECK_TRIES); still
unclear after the last try, the job closes (Monte, 2026-12-15: no job is
better than a bad job).

check_link(url, title) -> (result, http_status, detail)
    result: "closed" | "open" | "unclear"

Job boards with an API are asked directly (Greenhouse, Lever, Workday):
their answer is exact. Everything else is a plain GET of the page:
    404 / 410                                   -> closed
    redirected somewhere without the job's id   -> closed (back to the list)
    a "no longer available"-type message        -> closed
    the job's title on the page                 -> open
    anything else (403, 5xx, timeout, a JavaScript shell) -> unclear
"""
import html
import re
from urllib.parse import parse_qs, urlparse

import requests

TIMEOUT = 15
MAX_BYTES = 400_000
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Wording job sites use for a posting that has been taken down. Matched on the
# page's visible text only (scripts and styles removed first, because
# JavaScript bundles often carry these strings as templates).
CLOSED_MARKERS = (
    "no longer available", "no longer accepting applications", "no longer accepting",
    "no longer open", "no longer active", "no longer posted", "no longer exists",
    "position has been filled", "this position is filled", "position is no longer",
    "job has expired", "job posting has expired", "posting has expired", "this job has closed",
    "this job is closed", "job is no longer", "this job is no longer", "job has been closed",
    "requisition is no longer", "has been removed", "job not found", "posting not found",
    "page not found", "page you are looking for", "page you requested could not be found",
    "sorry, this job", "the job you are looking for", "position you are looking for",
    "could not find the job", "doesn't exist", "does not exist",
)

_SCRIPT_STYLE = re.compile(r"<(script|style|noscript|template)\b.*?</\1\s*>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_ID_PARAMS = ("gh_jid", "jobid", "job_id", "jobreqid", "id", "jid", "req", "reqid",
              "requisitionid", "postingid", "pid", "lever-via")


def visible_text(page: str) -> str:
    text = _SCRIPT_STYLE.sub(" ", page)
    text = _TAGS.sub(" ", text)
    return _SPACE.sub(" ", html.unescape(text)).strip().lower()


def _norm(s: str) -> str:
    return _SPACE.sub(" ", re.sub(r"[^\w]+", " ", (s or "").lower())).strip()


def _job_ids(url: str) -> list:
    """The parts of a link that identify the job: id-like query values and
    the last path segment(s) that carry digits or a UUID."""
    p = urlparse(url)
    ids = []
    for k, vals in parse_qs(p.query).items():
        if k.lower() in _ID_PARAMS:
            ids += [v for v in vals if v]
    for seg in [s for s in p.path.split("/") if s][-2:]:
        if re.search(r"\d{3,}|[0-9a-f]{8}-[0-9a-f]{4}", seg, re.I):
            ids.append(seg)
    return ids


def _api(url: str):
    """(api_url, kind) for job boards that answer per job, else None."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    parts = [s for s in p.path.split("/") if s]
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io") and len(parts) >= 3 and parts[1] == "jobs":
        jid = re.match(r"\d+", parts[2])
        if jid:
            return f"https://boards-api.greenhouse.io/v1/boards/{parts[0]}/jobs/{jid.group(0)}", "greenhouse"
    if host == "jobs.lever.co" and len(parts) >= 2:
        return f"https://api.lever.co/v0/postings/{parts[0]}/{parts[1]}", "lever"
    if host.endswith(".myworkdayjobs.com") and "job" in parts:
        tenant = host.split(".")[0]
        i = parts.index("job")
        site = parts[i - 1] if i >= 1 else ""
        if site and i + 1 < len(parts):
            rest = "/".join(parts[i:])
            return f"https://{host}/wday/cxs/{tenant}/{site}/{rest}", "workday"
    return None


def _check_api(api_url: str, kind: str, session):
    r = session.get(api_url, headers={**HEADERS, "Accept": "application/json"}, timeout=TIMEOUT)
    if r.status_code in (404, 410):
        return "closed", r.status_code, f"{kind} api: not found"
    if r.status_code != 200:
        return "unclear", r.status_code, f"{kind} api: http {r.status_code}"
    try:
        data = r.json()
    except ValueError:
        return "unclear", 200, f"{kind} api: not json"
    if kind == "workday":
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if info and info.get("canApply") is False:
            return "closed", 200, "workday api: canApply false"
        return ("open", 200, "workday api: posting found") if info else ("closed", 200, "workday api: no posting")
    return "open", 200, f"{kind} api: posting found"


def check_link(url: str, title: str = "", session=None):
    """Is the posting at `url` still open? See the module docstring."""
    if not url or not url.startswith(("http://", "https://")):
        return "unclear", None, "no usable link"
    session = session or requests.Session()
    try:
        api = _api(url)
        if api:
            return _check_api(api[0], api[1], session)
        r = session.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True, stream=True)
        status = r.status_code
        if status in (404, 410):
            return "closed", status, f"http {status}"
        if status != 200:
            return "unclear", status, f"http {status}"
        if r.history:
            final = r.url or ""
            ids = _job_ids(url)
            if ids and not any(i in final for i in ids):
                return "closed", status, f"redirected away from the job to {final[:150]}"
        raw = r.raw.read(MAX_BYTES, decode_content=True) if hasattr(r, "raw") and r.raw else r.content
        page = raw.decode(r.encoding or "utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    except requests.RequestException as e:
        return "unclear", None, f"{type(e).__name__}"
    text = visible_text(page)
    for m in CLOSED_MARKERS:
        if m in text:
            return "closed", status, f"page says '{m}'"
    t = _norm(title)
    if len(t) >= 4 and t in _norm(text):
        return "open", status, "title on page"
    return "unclear", status, "title not on page" if text else "empty page"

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

Reads a job the way the description backfill does (2026-12-17; before this
the checker only made a plain request, so Workday and Oracle pages, built
with JavaScript, came back "unclear" -- 93% unreadable in run 31):
  1. the platform's own data feed, the same one the scrape and backfill use:
     Greenhouse, Lever, Workday (myworkdayjobs.com and myworkdaysite.com,
     through the scraper's Workday throttle) and Oracle;
  2. a plain GET of the page;
  3. a real browser (render_checks), for links still unclear after 2 --
     run by run_daily_cycle.py, not by check_link.
A plain or rendered page is read like this:
    404 / 410                                   -> closed
    redirected somewhere without the job's id   -> closed (back to the list)
    a "no longer available"-type message        -> closed
    the job's title on the page                 -> open
    anything else (403, 5xx, timeout, a JavaScript shell) -> unclear
"""
import html
import re
import time
from urllib.parse import parse_qs, urlparse

import requests

from agent import ats_api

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


_WD_JOBS = re.compile(r"^https?://(([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?"
                      r"([^/?#]+)(/job/[^?#]+)", re.I)
_WD_SITE = re.compile(r"^https?://(wd\d+\.myworkdaysite\.com)/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/"
                      r"([^/]+)/([^/?#]+)(/job/[^?#]+)", re.I)
_ORACLE = re.compile(r"^https?://([a-z0-9.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[A-Za-z_-]+/"
                     r"sites/([A-Za-z0-9_]+)/job/(\d+)", re.I)


def _api(url: str):
    """(api_url, kind) for job boards that answer per job, else None. Same
    link patterns as ats_api's detail lookups (the backfill)."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    parts = [s for s in p.path.split("/") if s]
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io") and len(parts) >= 3 and parts[1] == "jobs":
        jid = re.match(r"\d+", parts[2])
        if jid:
            return f"https://boards-api.greenhouse.io/v1/boards/{parts[0]}/jobs/{jid.group(0)}", "greenhouse"
    if host == "jobs.lever.co" and len(parts) >= 2:
        return f"https://api.lever.co/v0/postings/{parts[0]}/{parts[1]}", "lever"
    m = _WD_JOBS.match(url) or _WD_SITE.match(url)
    if m:
        h, tenant, site, path = m.group(1).lower(), m.group(2), m.group(3), m.group(4)
        return f"https://{h}/wday/cxs/{tenant.lower() if m.re is _WD_JOBS else tenant}/{site}{path}", "workday"
    m = _ORACLE.match(url)
    if m:
        return (f"https://{m.group(1).lower()}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                f"?onlyData=true&finder=ByIdFinder;Id=%22{m.group(3)}%22,siteNumber={m.group(2)}"), "oracle"
    return None


def _api_get(api_url: str, kind: str, session):
    """GET the feed. Workday goes through the scraper's Workday throttle
    (ats_api: 2 requests at a time across everything, a pause after each,
    and waits on 429), so link checks don't get the whole platform's
    answers turned into "too many requests"."""
    hdrs = {**HEADERS, "Accept": "application/json"}
    if kind != "workday":
        return session.get(api_url, headers=hdrs, timeout=TIMEOUT)
    for wait in (*ats_api.WORKDAY_429_WAITS, None):
        with ats_api._WORKDAY_SLOTS:
            r = session.get(api_url, headers=hdrs, timeout=TIMEOUT)
            time.sleep(ats_api.WORKDAY_PAUSE_SECONDS)
        if r.status_code != 429 or wait is None:
            return r
        try:
            wait = max(wait, min(int(r.headers.get("Retry-After", "")), 60))
        except (ValueError, TypeError, AttributeError):
            pass
        time.sleep(wait)


def _check_api(api_url: str, kind: str, session):
    """(result, status, detail), or None to fall through to the page: the
    feed had no answer either way (Oracle with no matching requisition: a
    stale site number, e.g. Kroger CX_1 -> CX_2001, looks the same)."""
    r = _api_get(api_url, kind, session)
    if r.status_code in (404, 410):
        return "closed", r.status_code, f"{kind} api: not found"
    if r.status_code != 200:
        return "unclear", r.status_code, f"{kind} api: http {r.status_code}"
    try:
        data = r.json()
    except ValueError:
        return None
    if kind == "workday":
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if info and info.get("canApply") is False:
            return "closed", 200, "workday api: canApply false"
        return ("open", 200, "workday api: posting found") if info else ("closed", 200, "workday api: no posting")
    if kind == "oracle":
        items = (data.get("items") or []) if isinstance(data, dict) else []
        return ("open", 200, "oracle api: posting found") if items else None
    return "open", 200, f"{kind} api: posting found"


def read_page(url: str, final_url: str, redirected: bool, status, page: str, title: str):
    """Decide from a fetched or rendered page. Same rules either way."""
    if status in (404, 410):
        return "closed", status, f"http {status}"
    if redirected:
        ids = _job_ids(url)
        if ids and not any(i in (final_url or "") for i in ids):
            return "closed", status, f"redirected away from the job to {(final_url or '')[:150]}"
    text = visible_text(page or "")
    for m in CLOSED_MARKERS:
        if m in text:
            return "closed", status, f"page says '{m}'"
    t = _norm(title)
    if len(t) >= 4 and t in _norm(text):
        return "open", status, "title on page"
    return "unclear", status, "title not on page" if text else "empty page"


def worth_rendering(result: str, detail: str) -> bool:
    """A plain-request "unclear" a browser might settle: a JavaScript shell,
    a blocked or timed-out request. Not a feed's answer (a browser would hit
    the same platform), and not a missing link."""
    return result == "unclear" and not (detail or "").startswith(
        ("greenhouse api", "lever api", "workday api", "oracle api", "no usable link"))


def check_link(url: str, title: str = "", session=None):
    """Is the posting at `url` still open? Steps 1 and 2 of the module
    docstring; the browser step is render_checks."""
    if not url or not url.startswith(("http://", "https://")):
        return "unclear", None, "no usable link"
    session = session or requests.Session()
    try:
        api = _api(url)
        if api:
            got = _check_api(api[0], api[1], session)
            if got is not None:
                return got
        r = session.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True, stream=True)
        status = r.status_code
        if status in (404, 410):
            return "closed", status, f"http {status}"
        if status != 200:
            return "unclear", status, f"http {status}"
        raw = r.raw.read(MAX_BYTES, decode_content=True) if hasattr(r, "raw") and r.raw else r.content
        page = raw.decode(r.encoding or "utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    except requests.RequestException as e:
        return "unclear", None, f"{type(e).__name__}"
    return read_page(url, r.url or "", bool(r.history), status, page, title)


async def render_checks(rows, deadline: float, max_pages: int = 4, timeout_ms: int = 25_000):
    """Step 3: open each (job_id, title, url) in headless Chromium, the way
    the description backfill renders JavaScript job pages, and read the
    built page. Returns {job_id: (result, status, detail)}; jobs not reached
    before `deadline` (time.time()) are left out. If the browser can't start,
    returns {} and the plain answers stand."""
    import asyncio
    import time as _time
    try:
        from playwright.async_api import async_playwright
    except Exception:
        return {}
    out = {}
    sem = asyncio.Semaphore(max_pages)
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage"])
        except Exception as e:
            print(f"[link_check] browser unavailable: {e}", flush=True)
            return {}

        async def one(jid, title, url):
            async with sem:
                if _time.time() > deadline:
                    return
                ctx = await browser.new_context(user_agent=HEADERS["User-Agent"])
                try:
                    page = await ctx.new_page()
                    resp = await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                    try:
                        await page.wait_for_load_state("networkidle", timeout=6_000)
                    except Exception:
                        pass
                    status = resp.status if resp is not None else None
                    html_ = await page.content()
                    final = page.url or ""
                    res = read_page(url, final, final.rstrip("/") != url.rstrip("/"), status, html_, title)
                    if status and status >= 400 and status not in (404, 410) and res[0] != "closed":
                        res = ("unclear", status, f"browser: http {status}")
                    out[jid] = (res[0], res[1], f"browser: {res[2]}")
                except Exception as e:
                    out[jid] = ("unclear", None, f"browser: {type(e).__name__}"[:200])
                finally:
                    await ctx.close()

        await asyncio.gather(*(one(*r) for r in rows))
        await browser.close()
    return out

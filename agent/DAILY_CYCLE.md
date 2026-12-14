# Daily scrape cycle

Two company types a day (India days), each scraped, cleaned, backfilled and
promoted to the live site automatically. The first type starts at 09:30 IST.
The second starts within about 10 minutes of the first being promoted.

## Weekly plan (India days)

| Day | First (09:30 IST) | Second (after first is promoted) |
|---|---|---|
| Mon | healthcare | indianmajor |
| Tue | funded | midmarket |
| Wed | fortune500 | creative_jobs |
| Thu | healthcare | indianmajor |
| Fri | funded | midmarket |
| Sat | fortune500 | creative_jobs |
| Sun | no scraping | |

Change it with variables on the Scraping-Agent service:

- `DAILY_PLAN`: the weekly plan, e.g.
  `mon=healthcare+indianmajor;tue=funded+midmarket;...;sun=`. A day left out
  or left empty means no scraping that day.
- `DAILY_PLAN_DATES`: one-off dates that replace the weekly plan, e.g.
  `2026-12-04=fortune500+creative_jobs`.
- `FIRST_RUN_AT`: earliest start of a day's first type, in IST (default `09:30`).

`midsize` is the same companies as `midmarket`.

## How the runs are started

The Scraping-Agent runs as an always-on worker, `python run_daily_cycle.py --loop`,
with **no cron schedule**. A cron schedule must not be used: Railway starts a
new container on every cron tick and stops the old one, which cuts long scrapes
off. Every 10 minutes (`LOOP_SECONDS`, default 600) the worker checks whether
there is something to start, and a run it starts goes on to the end:

- **Busy:** a run is in progress, or a batch is in `jobs_staging` (waiting
  for approval, or leftovers). Nothing starts. With auto-promotion on, the
  worker first tries to promote a waiting batch (or discard a failed run's
  leftovers), so this only holds when the backend could not be reached.
- **First type of the day:** starts once it is past `FIRST_RUN_AT`.
- **Second type:** starts once the first was approved, discarded or failed.
- **Late approval:** if the first type was approved after midnight, yesterday's
  second type runs first. Today's first then waits for 09:30.

A failed run is not retried automatically. To run a type by hand, use
`python run_daily_cycle.py --company-type X` (a single check, no loop).

**Restarts:** if the worker is restarted mid-run (a deploy, a crash or a
Railway restart), it marks that run **interrupted** when it starts again,
clears its partial rows from `jobs_staging`, and runs the same slot again from
the start. A slot interrupted twice is given up, so it can't loop forever.
Avoid deploying the Scraping-Agent while a scrape is running.

## What a run does (`run_daily_cycle.py`)

0. **Browser check:** start Chromium once. If it can't start (missing executable, broken build), the run fails here and nothing is scraped or promoted.
1. **Scrape 1:** normal scrape of every active company of the day's type (10 workers).
2. **Scrape 2:** rescrape the companies that got 0 jobs (3 workers).
3. **Scrape 3:** rescrape the ones still at 0 jobs (2 workers).
4. **Clean-up:** reject junk titles, rows with no link, duplicates, and jobs already live. This touches staging only.
5. **Backfill 1:** fetch descriptions (up to 240 minutes).
6. **Backfill 2:** retry the failures slowly (1 request per site, up to 120 minutes), then read PDF and Word job ads.
7. **Finalize:** approve rows with a real description, reject the rest, and set the run to **awaiting_approval**.
8. **Promote (automatic):** the worker calls the backend's `POST /api/admin/staging/approve-all`, the same step as the admin panel's **Approve all & promote** button: reactivate returning jobs, deactivate every job of the run's company type that the scrape did not find, promote new jobs, empty `jobs_staging`. The run shows `approved_by = auto`. If an automatic promotion would deactivate more than 40% of the type's active jobs, it stops and waits for a person to approve it (see below). If the call fails (backend down or slow), the run stays **awaiting_approval** and the worker tries again on its next check; the admin button still works too. A failed run's leftover rows are discarded the same way, so the next type can start.

## Auto-promotion settings (Scraping-Agent variables)

- `ADMIN_API_KEY`: the backend's admin key. In Railway set it to the
  reference `${{smarterjobhuntbackend.ADMIN_API_KEY}}`, so the key is not
  copied by hand. Without it, batches wait for the admin panel's button.
- `AUTO_PROMOTE`: `1` (default) promotes automatically; `0` goes back to
  waiting for the admin panel's button.
- `BACKEND_URL`: default `https://smarterjobhunt-production.up.railway.app`.
- `AUTO_PROMOTE_MAX_GONE_SHARE` (a **backend** variable): default `0.4`. See below.
- `AUTO_PROMOTE_MAX_FAILED_SHARE` (a **backend** variable): default `0.2`. See below.

Each run's progress is in the `pipeline_runs` table: its plan date and slot,
step, stats and result.

## Railway setup (once)

- **Start command:** `python run_daily_cycle.py --loop`
- **Cron schedule:** none.
- **Restart policy:** Always (or On failure), so Railway brings the worker back
  if it stops.
- **Variable:** `ADMIN_API_KEY` = `${{smarterjobhuntbackend.ADMIN_API_KEY}}` for auto-promotion.

## Admin panel API

All calls need the `X-Admin-Key` header (the backend's `ADMIN_API_KEY`).

| Call | What it does |
|---|---|
| `GET /api/admin/staging/review` | Today's run and its step. `can_approve`. What approval would change: `promote_new_jobs`, `reactivate_returning_jobs`, `deactivate_gone_jobs`, `sharp_drop_companies` (`protected_companies` is always 0). Rejections by reason. A per-company table (`new_jobs`, `still_listed`, `would_deactivate`, `sharp_drop`, `returned_nothing`), including companies of the type that returned no jobs. |
| `GET /api/admin/staging?review_status=approved&limit=50` | Sample of the new jobs. |
| `GET /api/admin/staging/runs` | History of daily runs. |
| `POST /api/admin/staging/approve-all` `{"run_id": N, "approved_by": "name"}` | **Approve all & promote**, in one transaction: reactivate returning jobs, deactivate every job of the type the scrape did not find (logged in `jobs_gone_log`), promote new jobs, empty `jobs_staging`. Returns the counts plus active-job totals. Refused (409) unless run N is the latest and awaiting approval, so a double click does nothing. |
| `POST /api/admin/staging/discard` `{"run_id": N}` | Throw the batch away without touching live jobs. |

## Which jobs are deactivated (rule since 2026-12-14)

**A job the scrape did not find is deactivated.** No job is better than a bad
job; a job that comes back is reactivated by the next run that finds it.

A run speaks for every company of its company type (`company_type` or
`extra_company_types`, any `listing_status`) plus any company in staging:

- A company that returned 0 jobs has all its active jobs deactivated.
- A company that is not scraped (`needs_review`, `inactive`, ...) has its
  active jobs deactivated, because nothing verifies them.
- There is no per-company exception. The old **protected** rule (a company
  that lost most of its jobs at once was left alone) let jobs that were never
  found again stay active for good; SYNERGY HomeCare piled up ~5,500
  duplicates that way. `sharp_drop` still flags such companies in `/review`.

**Failed fetches keep their jobs.** A company whose fetch failed in *this*
run (rate-limited, timed out, unreachable, blocked, or the browser crashed or
could not start) is left out: we couldn't look, so nothing is closed.
Outcomes are in `scrape_company_status`, one row per (run, company), kept for
90 days as history. A crashed homepage scan counts as a failure
(`scrape_browser_error`), not as `no_careers_url_found`.

**Run-level breakers** (automatic promotion only; a person can still approve):

- More than `AUTO_PROMOTE_MAX_FAILED_SHARE` (a backend variable, default 20%)
  of the run's company fetches failed, or the scraper recorded no per-company
  results at all. Run 26 (14 Dec) had 894 of 964 fail because the browser was
  missing; the closure breaker below couldn't see it, since failed companies
  are left out of it.
- An *automatic* promotion that would deactivate more than
`AUTO_PROMOTE_MAX_GONE_SHARE` (default 40%) of the type's active jobs is
refused (409) and the run stays **awaiting_approval**, because the scrape itself
probably broke. Nothing is kept active by this; the pipeline waits until a person
approves the batch in the admin panel (or discards it).

**Links:** tracking and cache-buster parameters (`utm_*`, `gclid`, `fbclid`,
`msclkid`, and `_=<timestamp>`) are stripped from job links before they are
staged (`agent/url_normalize.py`), so a link that changes on every page load
is still the same job.

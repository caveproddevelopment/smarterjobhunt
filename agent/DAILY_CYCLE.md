# Daily scrape cycle

One company type a day, scraped, cleaned and backfilled automatically, then
held until an admin approves it. Nothing changes on the live site until an
admin approves the batch.

## Daily rotation (IST)

| Day | Company type |
|---|---|
| Mon | fortune500 |
| Tue | healthcare |
| Wed | indianmajor |
| Thu | creative_jobs |
| Fri | funded |
| Sat | midmarket |
| Sun | midsize |

To change the order, set the `DAILY_ROTATION` variable on the Scraping-Agent
service: seven comma-separated types, Monday first.

## What a run does (`run_daily_cycle.py`)

1. **Scrape 1:** normal scrape of every active company of the day's type (10 workers).
2. **Scrape 2:** rescrape the companies that got 0 jobs (3 workers).
3. **Scrape 3:** rescrape the ones still at 0 jobs (2 workers).
4. **Clean-up:** reject junk titles, rows with no link, duplicates, and jobs already live. This touches staging only.
5. **Backfill 1:** fetch descriptions (up to 240 minutes).
6. **Backfill 2:** retry the failures slowly (1 request per site, up to 120 minutes), then read PDF and Word job ads.
7. **Finalize:** approve rows with a real description, reject the rest, and set the run to **awaiting_approval**.

If the previous batch is still waiting for approval, or `jobs_staging` still
has leftovers from a failed run, the day is **skipped** so batches never mix.
Each run's progress is in the `pipeline_runs` table.

## Railway setup (once)

- **Start command:** `python run_daily_cycle.py`
- **Cron schedule:** `0 20 * * *`, which is 01:30 IST every day.

## Admin panel API

All calls need the `X-Admin-Key` header (the backend's `ADMIN_API_KEY`).

| Call | What it does |
|---|---|
| `GET /api/admin/staging/review` | Today's run and its step. `can_approve`. What approval would change: `promote_new_jobs`, `reactivate_returning_jobs`, `deactivate_gone_jobs`, `protected_companies`. Rejections by reason. A per-company table (`new_jobs`, `still_listed`, `would_deactivate`, `protected`). |
| `GET /api/admin/staging?review_status=approved&limit=50` | Sample of the new jobs. |
| `GET /api/admin/staging/runs` | History of daily runs. |
| `POST /api/admin/staging/approve-all` `{"run_id": N, "approved_by": "name"}` | **Approve all & promote**, in one transaction: reactivate returning jobs, deactivate gone jobs (protected companies skipped, logged in `jobs_gone_log`), promote new jobs, empty `jobs_staging`. Returns the counts plus active-job totals. Refused (409) unless run N is the latest and awaiting approval, so a double click does nothing. |
| `POST /api/admin/staging/discard` `{"run_id": N}` | Throw the batch away without touching live jobs. |

A company is **protected** when at least 10 of its active jobs vanished, and
they make up most of its jobs. That is almost always a partial scrape, so its
jobs are left alone.

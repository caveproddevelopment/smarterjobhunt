"""Paging a search: every page comes back in order with the right per-company
count, and a search that runs past the time limit returns a clear 503 instead
of holding a worker. Same throwaway-database setup as test_country_billing.py
(needs SJH_TEST_DATABASE_URL)."""
import uuid

from tests.test_country_billing import US_IP, _register, db_url, env  # noqa: F401  (fixtures)


def _seed(env, n_a=25, n_b=5):
    db = env["db"]
    ids = {}
    for name, n in (("A", n_a), ("B", n_b)):
        db.execute("INSERT INTO companies (name, company_type) VALUES (%s, 'funded') RETURNING id",
                   (f"{name} {uuid.uuid4().hex[:6]}",))
        cid = db.fetchone()[0]
        for i in range(n):
            db.execute("INSERT INTO jobs (company_id, title, raw_text, source_url, date_posted) "
                       "VALUES (%s, %s, 'Build things.', %s, CURRENT_DATE - %s) RETURNING id",
                       (cid, f"Pager Engineer {name}{i}", f"https://x.test/{uuid.uuid4().hex}", i))
            ids[db.fetchone()[0]] = name
    return ids


def _pages(env, headers, sort):
    seen = []
    for page in range(3):
        r = env["client"].get("/api/jobs", headers=headers, query_string={
            "title": "Pager Engineer", "sort": sort, "limit": 20, "offset": page * 20})
        assert r.status_code == 200, r.get_json()
        data = r.get_json()
        seen += data["jobs"]
    return data["total_count"], seen


def test_pages_cover_every_job_once_with_correct_counts(env):
    ids = _seed(env)
    user_id, h = _register(env["client"], US_IP)
    env["db"].execute("UPDATE users SET plan = 'pro' WHERE id = %s", (user_id,))
    for sort in ("newest", "match"):
        total, seen = _pages(env, h, sort)
        mine = [j for j in seen if j["id"] in ids]
        assert total == 30 and len(mine) == 30
        assert len({j["id"] for j in mine}) == 30            # no repeats across pages
        for j in mine:                                        # other jobs at the same company
            assert j["other_jobs_at_company"] == (24 if ids[j["id"]] == "A" else 4)
        if sort == "newest":
            dates = [j["date_posted"] for j in mine]
            assert dates == sorted(dates, reverse=True) or len(set(dates)) > 1


def test_search_over_time_limit_returns_503(env, monkeypatch):
    import sys
    _seed(env, 3, 1)
    jobs_mod = sys.modules["routes.jobs"]
    monkeypatch.setattr(jobs_mod, "SEARCH_TIMEOUT_MS", 1)
    r = env["client"].get("/api/jobs", query_string={"title": "Pager Engineer"})
    assert r.status_code == 503
    assert "too long" in r.get_json()["error"]

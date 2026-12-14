"""Unit tests for the 2026-10-13 scraper fixes (no network, no browser).

Run:  python -m pytest tests -q
Cases come from the 7 Oct findings file and Railway logs.
"""
import json
from unittest import mock

import pytest

from agent import platforms as P
from agent import ats_api, ats_detector
from agent.job_json import harvest_jobs_from_json
from agent.async_career_scraper import (
    filter_job_anchors, choose_title, _pick_careers_link, _slug_title,
)
from agent.async_ingestion_orchestrator import _classify_outcome


# ── ATS URL parsing ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("https://job-boards.eu.greenhouse.io/groww", ("greenhouse_eu", "groww")),
    ("https://boards.greenhouse.io/embed/job_board?for=acme&b=x", ("greenhouse", "acme")),
    ("https://jobs.lever.co/dreamsports", ("lever", "dreamsports")),
    ("https://jobs.eu.lever.co/foo", ("lever_eu", "foo")),
    ("https://jobs.ashbyhq.com/bolna", ("ashby", "bolna")),
    ("https://jobs.ashbyhq.com/Local%20Kitchens/abc", ("ashby", "Local%20Kitchens")),
    ("https://apply.workable.com/bharatx/", ("workable", "bharatx")),
    ("https://careers.smartrecruiters.com/Freshworks", ("smartrecruiters", "Freshworks")),
    ("https://fractal.wd1.myworkdayjobs.com/Careers", ("workday", "fractal.wd1.myworkdayjobs.com|fractal|Careers")),
    ("https://uniphore.wd503.myworkdayjobs.com/en-US/Uniphore/job/x", ("workday", "uniphore.wd503.myworkdayjobs.com|uniphore|Uniphore")),
    ("https://gpi-iacriz.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1", ("oracle", "gpi-iacriz.fa.ocs.oraclecloud.com|CX_1")),
    ("https://iabiiz.fa.ocs.oraclecloud.com", ("oracle", "iabiiz.fa.ocs.oraclecloud.com|")),
    ("https://acme.recruitee.com/o/engineer", ("recruitee", "acme")),
    ("https://agrostar.darwinbox.in/ms/candidate/careers", None),
])
def test_parse_ats_url(text, expected):
    assert P.parse_ats_url(text) == expected


def test_parse_ats_url_from_html_entity_json():
    # The garbage URLs in the 7 Oct logs came from entity-encoded JSON blobs.
    html = ('{&#34;opensInNewTab&#34;:false,&#34;link&#34;:&#34;https://jll.wd1.myworkdayjobs.com/jllcareers&#34;}'
            ' and "x":"https:\\/\\/gilead.wd1.myworkdayjobs.com\\/gileadcareers"')
    assert P.parse_ats_url(html) == ("workday", "jll.wd1.myworkdayjobs.com|jll|jllcareers")


def test_unescape_literal_newline_does_not_glue_host():
    t = P.unescape_for_scan('"\\nmyworkdayjobs.com"')
    assert "nmyworkdayjobs" not in t


def test_platform_for_url():
    assert P.platform_for_url("https://abfrlcareers.peoplestrong.com/home") == "peoplestrong"
    assert P.platform_for_url("https://zingnext.zinghr.com/portal/embed/careers") == "zinghr"
    assert P.platform_for_url("https://www.acme.com/careers") is None


# ── Page validation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("req,final,title,h1,text,company,expected", [
    ("https://aegisindia.com/careers", "https://aegisindia.com/wp-content/uploads/2021/05/Careers.jpg", "", "", "", "aegisindia.com", "not_html"),
    ("https://www.anandrathiwealth.in/careers", "https://www.anandrathiwealth.in/careers", "Page Not Found", "", "careers", "anandrathiwealth.in", "not_found_page"),
    ("https://www.arya.ag/careers", "https://www.arya.ag/404", "Arya", "", "", "arya.ag", "error_page"),
    ("https://www.crisil.com/careers", "https://www.crisil.com/en/errors/404-error.html", "", "", "", "crisil.com", "error_page"),
    ("https://www.canfinhomes.com/careers", "https://www.canfinhomes.com/Errors/PageNotFound", "", "", "", "canfinhomes.com", "error_page"),
    ("https://www.finolex.com/careers", "https://www.finolex.com/Account/Login", "Login", "", "", "finolex.com", "login_page"),
    ("https://www.bewelldigital.com/careers", "https://www.chicagomovingcompany.org/", "Movers", "", "jobs", "bewelldigital.com", "off_site_redirect"),
    ("https://castled.io/careers", "https://castled.io/lander", "", "", "", "castled.io", "parked_domain"),
    ("https://www.aartiindustries.com/careers", "https://www.hugedomains.com/domain_profile.cfm", "", "", "", "aartiindustries.com", "parked_domain"),
    ("https://www.unitedbreweries.com/careers", "https://www.unitedbreweries.com/age-gate/17109", "UB", "", "careers", "unitedbreweries.com", "age_gate"),
    ("https://www.eatclub.in/careers", "https://eatclub.in/", "EatClub", "", "careers", "eatclub.in", "redirected_home"),
    ("https://www.ntpc.co.in/careers", "https://validate.perfdrive.com/x", "", "", "", "ntpc.co.in", "bot_wall"),
    ("https://www.craftsman.com/contact-us.html", "https://www.craftsman.com/contact-us.html", "Contact Us", "Contact", "Call us at", "craftsman.com", "no_career_content"),
    # legitimate: careers on a hiring platform, on a brand domain, or a sister site
    ("https://www.abfrl.com/careers/", "https://abfrlcareers.peoplestrong.com/home", "Careers", "", "", "abfrl.com", None),
    ("https://www.canarabank.com/careers", "https://canarabank.bank.in/pages/career", "Career", "", "recruitment", "canarabank.com", None),
    ("https://careers.unilever.com/india", "https://careers.unilever.com/india", "Jobs in India", "", "jobs", "hul.co.in", None),
    ("https://acme.com/careers", "https://acme.com/careers", "Careers at Acme", "Join us", "Open roles", "acme.com", None),
])
def test_classify_page(req, final, title, h1, text, company, expected):
    assert P.classify_page(req, final, 200, "text/html", title, h1, text, company_host=company) == expected


def test_registrable_domain():
    assert P.registrable_domain("www.kotak.bank.in") == "kotak.bank.in"
    assert P.registrable_domain("www.3m.co.in") == "3m.co.in"
    assert P.registrable_domain("sjvn.nic.in") == "sjvn.nic.in"
    assert P.registrable_domain("careers.acme.com") == "acme.com"


# ── Ashby / Workday / Workable adapters (requests mocked) ────────────────────

class _Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status
        self.text = json.dumps(data)
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            e = requests.HTTPError(f"{self.status_code}")
            e.response = self
            raise e


def test_ashby_reads_public_api_shape():
    data = {"apiVersion": "1", "jobs": [{
        "id": "131e", "title": "AI Solutions Engineer", "department": "Business", "team": "Business",
        "location": "Bengaluru", "publishedAt": "2026-07-03T14:07:26.107+00:00", "isListed": True,
        "isRemote": False, "jobUrl": "https://jobs.ashbyhq.com/bolna/131e",
        "descriptionPlain": "x" * 300}]}
    with mock.patch.object(ats_api.requests, "get", return_value=_Resp(data)) as g:
        jobs = ats_api.fetch_jobs("ashby", "bolna")
    assert g.call_args[0][0] == "https://api.ashbyhq.com/posting-api/job-board/bolna"
    assert jobs == [{
        "title": "AI Solutions Engineer", "department": "Business", "location": "Bengaluru",
        "apply_url": "https://jobs.ashbyhq.com/bolna/131e", "posted_at": "2026-07-03",
        "description_snippet": "x" * 300}]


def test_ashby_probe_matches_jobs_key():
    with mock.patch.object(ats_detector.requests, "get", return_value=_Resp({"jobs": [], "apiVersion": "1"})):
        assert ats_detector._probe_one_api("ashby", "bolna") == ("ashby", "bolna")


def test_ashby_board_name_is_url_quoted():
    with mock.patch.object(ats_api.requests, "get", return_value=_Resp({"jobs": []})) as g:
        ats_api.fetch_jobs("ashby", "Local%20Kitchens")
    assert g.call_args[0][0].endswith("/job-board/Local%20Kitchens")


def test_workday_paginates_and_builds_urls():
    page1 = {"total": 21, "jobPostings": [{"title": f"Job {i}", "externalPath": f"/job/Bangalore/Job-{i}_R{i}",
                                            "locationsText": "Bangalore"} for i in range(20)]}
    page2 = {"total": 0, "jobPostings": [{"title": "Job 20", "externalPath": "/job/Pune/Job-20_R20",
                                          "locationsText": "Pune"}]}
    with mock.patch.object(ats_api.requests, "post", side_effect=[_Resp(page1), _Resp(page2)]) as p:
        jobs = ats_api.fetch_jobs("workday", "fractal.wd1.myworkdayjobs.com|fractal|Careers", fetch_descriptions=False)
    assert p.call_args_list[0][0][0] == "https://fractal.wd1.myworkdayjobs.com/wday/cxs/fractal/Careers/jobs"
    assert len(jobs) == 21
    assert jobs[0]["apply_url"] == "https://fractal.wd1.myworkdayjobs.com/Careers/job/Bangalore/Job-0_R0"


def test_workable_falls_back_to_widget():
    import requests
    def post(*a, **k):
        return _Resp({}, status=404)
    widget = {"name": "X", "jobs": [{"title": "Engineer", "shortcode": "AB12", "url": "https://apply.workable.com/x/j/AB12/",
                                     "city": "Bengaluru", "country": "India", "department": "Tech"}]}
    with mock.patch.object(ats_api.requests, "post", side_effect=post), \
         mock.patch.object(ats_api.requests, "get", return_value=_Resp(widget)):
        jobs = ats_api.fetch_jobs("workable", "x", fetch_descriptions=False)
    assert jobs[0]["title"] == "Engineer" and jobs[0]["location"] == "Bengaluru, India"


def test_oracle_list_shape():
    data = {"items": [{"TotalJobsCount": 2, "requisitionList": [
        {"Id": "101", "Title": "Plant Manager", "PrimaryLocation": "Pune, India", "PostedDate": "2026-09-30",
         "ShortDescriptionStr": "y" * 150},
        {"Id": "102", "Title": "Sales Lead", "PrimaryLocation": "Delhi, India", "PostedDate": "2026-09-29",
         "ShortDescriptionStr": "z" * 150}]}]}
    with mock.patch.object(ats_api.requests, "get", return_value=_Resp(data)):
        jobs = ats_api.fetch_jobs("oracle", "iabiiz.fa.ocs.oraclecloud.com|CX_1")
    assert [j["apply_url"] for j in jobs] == [
        "https://iabiiz.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/101",
        "https://iabiiz.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/102"]


# ── JSON harvesting ──────────────────────────────────────────────────────────

def test_harvest_darwinbox_like_json():
    data = {"status": 1, "message": {"jobs": [
        {"id": "a1b2c3", "title": "Area Sales Manager", "location": "Indore", "department": "Sales", "experience": "3-5 yrs"},
        {"id": "d4e5f6", "title": "Agronomist", "location": "Pune", "department": "Agri", "experience": "1-3 yrs"},
    ]}}
    jobs = harvest_jobs_from_json([("https://agrostar.darwinbox.in/ms/candidateapi/job?page=1", data)],
                                  "https://agrostar.darwinbox.in/ms/candidate/careers", on_platform=True)
    assert [j["title"] for j in jobs] == ["Area Sales Manager", "Agronomist"]
    assert jobs[0]["apply_url"].endswith("#job-a1b2c3")
    assert jobs[0]["location"] == "Indore"


def test_harvest_ignores_location_facets_and_blog_posts():
    facets = {"facets": [{"name": "Bengaluru", "city": "Bengaluru", "count": 4},
                         {"name": "Pune", "city": "Pune", "count": 2}]}
    blog = {"posts": [{"title": "Our culture at Acme", "author": "x", "slug": "culture"},
                      {"title": "Q3 results", "author": "y", "slug": "q3"}]}
    assert harvest_jobs_from_json([("https://acme.com/api/search", facets), ("https://acme.com/api/blog", blog)],
                                  "https://acme.com/careers") == []


# ── Link filter ──────────────────────────────────────────────────────────────

def test_apply_now_links_titled_from_card():
    anchors = [
        {"href": "https://www.olectra.com/openings/senior-design-engineer", "text": "Apply Now", "card": "Senior Design Engineer", "aria": "", "sel": -1},
        {"href": "https://www.olectra.com/openings/quality-inspector", "text": "Apply Now", "card": "Quality Inspector", "aria": "", "sel": -1},
        {"href": "https://www.olectra.com/about", "text": "About", "card": "", "aria": "", "sel": -1},
    ]
    jobs = filter_job_anchors(anchors, "https://www.olectra.com/career")
    assert [j["title"] for j in jobs] == ["Senior Design Engineer", "Quality Inspector"]


def test_generic_text_without_detail_url_rejected():
    anchors = [{"href": "https://acme.com/careers", "text": "Apply Now", "card": "Join our team", "aria": "", "sel": -1},
               {"href": "https://acme.com/careers/life", "text": "Life at Acme", "card": "", "aria": "", "sel": 2}]
    assert filter_job_anchors(anchors, "https://acme.com/jobs") == []


def test_whole_card_link_text_reduced_to_heading():
    t, rescued = choose_title("Senior Software Engineer\nBengaluru · Full time · 3-6 years\nPosted 2 days ago",
                              "Senior Software Engineer", "", "https://www.testmuai.com/career/jobdetails/123")
    assert t == "Senior Software Engineer"


def test_slug_title():
    assert _slug_title("https://careers.shiprocket.in/jobs/senior-data-engineer-12345") == "Senior Data Engineer"
    assert _slug_title("https://x.com/jobs/12345") == ""


def test_best_selector_group_wins():
    nav = [{"href": "https://a.com/jobs", "text": "Jobs", "card": "", "aria": "", "sel": 0}]
    real = [{"href": f"https://a.com/careers/role-{i}", "text": f"Backend Engineer {i}", "card": "", "aria": "", "sel": 2}
            for i in range(5)]
    jobs = filter_job_anchors(nav + real, "https://a.com/careers")
    assert len(jobs) == 5


# ── Careers link discovery ───────────────────────────────────────────────────

def test_pick_careers_link_hindi_and_people_culture():
    anchors = [{"href": "https://www.nhpcindia.com/welcome/job", "text": "कैरियर"},
               {"href": "https://www.nhpcindia.com/about", "text": "About"}]
    assert _pick_careers_link(anchors, "https://www.nhpcindia.com/") == "https://www.nhpcindia.com/welcome/job"
    anchors = [{"href": "https://www.adityabirlarealestate.com/career", "text": "People & Culture"}]
    assert _pick_careers_link(anchors, "https://www.adityabirlarealestate.com/").endswith("/career")


def test_pick_careers_link_skips_images_and_prefers_platform():
    anchors = [{"href": "https://www.mankindpharma.com/wp-content/uploads/2024/11/careers.webp", "text": "Careers"},
               {"href": "https://tvsmsampark.darwinbox.in/ms/candidate/careers", "text": "Explore openings"}]
    assert "darwinbox" in _pick_careers_link(anchors, "https://www.mankindpharma.com/")


# ── Sitemap ──────────────────────────────────────────────────────────────────

def test_pick_careers_from_sitemap():
    urls = ["https://www.sbicard.com/en/personal/credit-cards.page",
            "https://www.sbicard.com/en/who-we-are/careers.page",
            "https://www.sbicard.com/en/who-we-are/careers/job-123.page"]
    assert ats_detector.pick_careers_from_sitemap(urls, "www.sbicard.com") == \
        "https://www.sbicard.com/en/who-we-are/careers.page"


# ── Outcome classification ───────────────────────────────────────────────────

def test_classify_invalid_page_and_bot_wall():
    d = {"scrape": {"outcome": "invalid_page", "page_invalid": "login_page", "final_url": "https://x/login"}, "ats": {}}
    assert _classify_outcome("career_scrape", 0, None, d)[0] == "scrape_invalid_page"
    d = {"scrape": {"outcome": "invalid_page", "page_invalid": "bot_wall"}, "ats": {}}
    assert _classify_outcome("career_scrape", 0, None, d)[0] == "blocked_bot_wall"
    d = {"detect": {"homepage_status": "error: SSLError"}, "discover": {"outcome": "homepage_load_failed: Error: net::ERR_SSL_VERSION_OR_CIPHER_MISMATCH"}, "ats": {}}
    assert _classify_outcome("unknown", 0, None, d)[0] == "website_ssl_error"


def test_vendor_marketing_site_is_not_a_job_board():
    from agent.platforms import platform_for_url
    assert platform_for_url("https://www.darwinbox.com/?utm_source=x") is None
    assert platform_for_url("https://keka.com/") is None
    assert platform_for_url("https://bharatpe.darwinbox.in/ms/candidate/careers") == "darwinbox"
    assert platform_for_url("https://acciojob.keka.com/careers") == "keka"
    assert platform_for_url("https://wellfound.com/company/acme/jobs") == "wellfound"
    assert platform_for_url("https://job-boards.greenhouse.io/able") == "greenhouse"


# ---- url_normalize (2026-12-14) -------------------------------------------
from agent.url_normalize import normalize_job_url


def test_normalize_strips_apploi_cache_buster():
    a = normalize_job_url("https://apploi.com/view/1037164?_=1702500000123")
    b = normalize_job_url("https://apploi.com/view/1037164?_=1702599999999")
    assert a == b == "https://apploi.com/view/1037164"


def test_normalize_strips_tracking_keeps_job_ids():
    assert (normalize_job_url("https://boards.greenhouse.io/x/jobs?gh_jid=123&utm_source=li&gclid=z")
            == "https://boards.greenhouse.io/x/jobs?gh_jid=123")
    # "_" is a cache buster whatever its value (run 27: Synergy links kept "_=")
    assert normalize_job_url("https://x.com/job?jobId=9&_=abc") == "https://x.com/job?jobId=9"
    assert normalize_job_url("https://x.com/job?_=17&jobId=9#top") == "https://x.com/job?jobId=9#top"
    assert normalize_job_url("https://x.com/job?utm_a=1&_=2") == "https://x.com/job"
    # a parameter that merely ends in "_" or starts with it is kept
    assert normalize_job_url("https://x.com/job?id_=4&_x=5") == "https://x.com/job?id_=4&_x=5"


def test_normalize_matches_postgres_function():
    """normalize_job_url() and job_url_norm_v1() must agree on every link,
    or live jobs stop matching their scrape. Needs SJH_TEST_DATABASE_URL."""
    import os
    import pytest
    url = os.environ.get("SJH_TEST_DATABASE_URL")
    if not url:
        pytest.skip("SJH_TEST_DATABASE_URL not set")
    import psycopg2
    from agent.url_normalize import JOB_URL_NORM_SQL
    links = [
        "https://apploi.com/view/1037164?_=1702500000123",
        "https://x.com/job?jobId=9&_=abc", "https://x.com/job?_=17&jobId=9#top",
        "https://x.com/job?utm_a=1&_=2", "https://x.com/job?id_=4&_x=5",
        "https://boards.greenhouse.io/x/jobs?gh_jid=123&utm_source=li&gclid=z",
        "https://x.com/careers/#/job/77?ref=a", "https://x.com/a?b=1&c=2", "https://x.com/a?b=1&&c=2",
        "https://x.com/a?", "https://x.com/job/1/", "https://x.com/a?UTM_Source=X&Q=1",
    ]
    conn = psycopg2.connect(url)
    try:
        cur = conn.cursor()
        cur.execute("CREATE TEMP TABLE jobs (company_id int, source_url text)")
        cur.execute(JOB_URL_NORM_SQL)
        for u in links:
            cur.execute("SELECT job_url_norm_v1(%s)", (u,))
            assert cur.fetchone()[0] == normalize_job_url(u), u
    finally:
        conn.rollback()
        conn.close()


def test_normalize_leaves_untouched_links_exactly_as_they_were():
    for u in ["https://x.com/careers/#/job/77?ref=a", "https://x.com/a?b=1&c=2", "", "https://x.com/job/1/"]:
        assert normalize_job_url(u) == u


# ---- Workday 429 handling (2026-12-14) -------------------------------------
from unittest import mock
from agent import ats_api


class _WdResp:
    def __init__(self, code, payload=None, headers=None):
        self.status_code, self._p, self.headers = code, payload or {}, headers or {}

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}", response=self)


def test_workday_retries_same_page_after_429():
    page = {"total": 1, "jobPostings": [{"title": "Nurse", "externalPath": "/job/x/1"}]}
    calls = [_WdResp(429, headers={"Retry-After": "1"}), _WdResp(200, page)]
    with mock.patch.object(ats_api.requests, "post", side_effect=calls) as post, \
         mock.patch.object(ats_api.time, "sleep"):
        jobs = ats_api.fetch_jobs("workday", "jj.wd5.myworkdayjobs.com|jj|JJ", False)
    assert [j["title"] for j in jobs] == ["Nurse"]
    assert post.call_count == 2
    assert all(c.kwargs["json"]["offset"] == 0 for c in post.call_args_list)


def test_workday_gives_up_as_a_429_failure():
    diag = {}
    with mock.patch.object(ats_api.requests, "post", return_value=_WdResp(429)), \
         mock.patch.object(ats_api.time, "sleep"):
        assert ats_api.fetch_jobs("workday", "a.wd1.myworkdayjobs.com|a|A", False, diag) == []
    assert diag["fetch_status"] == 429


def test_fetch_failure_stages():
    import run_ingestion_db_async as r
    assert r.is_fetch_failure("ats_api_rate_limited") and r.is_fetch_failure("timeout_in_scrape")
    assert not r.is_fetch_failure("ats_api_empty_board") and not r.is_fetch_failure("ok_ats_api")



# ---- a crashed homepage scan is a failed fetch, not "no careers page" ----------

def _no_path(dout, hs="200"):
    return _classify_outcome("unknown", 0, None, {"detect": {"homepage_status": hs},
                                                  "discover": {"outcome": dout}})


def test_browser_that_cannot_start_is_a_failed_fetch():
    import run_ingestion_db_async as r
    stage, detail = _no_path("error: BrowserType.launch: Executable doesn't exist at "
                             "/root/.cache/ms-playwright/chromium_headless_shell-1255/chrome-linux/headless_shell")
    assert stage == "scrape_browser_error" and r.is_fetch_failure(stage)
    assert "Executable doesn't exist" in detail


def test_browser_crash_during_homepage_scan_is_a_failed_fetch():
    import run_ingestion_db_async as r
    stage, _ = _no_path("homepage_load_failed: TargetClosedError: Target page, context or browser has been closed")
    assert stage == "scrape_browser_error" and r.is_fetch_failure(stage)


def test_site_refusing_the_browser_is_unreachable():
    import run_ingestion_db_async as r
    stage, _ = _no_path("homepage_load_failed: Error: Page.goto: net::ERR_EMPTY_RESPONSE at https://x.test/")
    assert stage == "website_unreachable" and r.is_fetch_failure(stage)


def test_homepage_scan_timeout_and_http2_are_failed_fetches():
    import run_ingestion_db_async as r
    for dout, want in (("timeout after 35s", "scrape_page_load_timeout"), ("http2_error", "scrape_http2_error")):
        stage, _ = _no_path(dout)
        assert stage == want and r.is_fetch_failure(stage)


def test_scan_that_ran_and_found_nothing_is_still_no_careers_page():
    import run_ingestion_db_async as r
    for dout in ("no_careers_link_on_homepage", ""):
        stage, _ = _no_path(dout)
        assert stage == "no_careers_url_found" and not r.is_fetch_failure(stage)


# ---- partial lists (run 27, 2026-12-14) -------------------------------------

def test_workday_list_shorter_than_its_total_is_marked_truncated():
    """Run 27: J&J came back with exactly 200 of ~1,474. A shorter list than
    the board's own total is partial, so its company closes nothing."""
    full = {"total": 100, "jobPostings": [{"title": f"J{i}", "externalPath": f"/job/x/{i}"}
                                          for i in range(20)]}
    short = {"total": 0, "jobPostings": [{"title": "Last", "externalPath": "/job/x/last"}]}
    diag = {}
    with mock.patch.object(ats_api.requests, "post", side_effect=[_WdResp(200, full), _WdResp(200, short)]), \
         mock.patch.object(ats_api.time, "sleep"):
        jobs = ats_api.fetch_jobs("workday", "h.wd1.myworkdayjobs.com|t|s", diag=diag)
    assert len(jobs) == 21
    assert diag["truncated"] == "workday returned 21 of 100"
    d = {"fetch": diag, "ats": {"ats": "workday"}}
    assert _classify_outcome("ats_api", 21, None, d)[0] == "ok_ats_api_partial"


def test_complete_workday_list_is_not_truncated():
    page = {"total": 1, "jobPostings": [{"title": "Nurse", "externalPath": "/job/x/1"}]}
    diag = {}
    with mock.patch.object(ats_api.requests, "post", return_value=_WdResp(200, page)), \
         mock.patch.object(ats_api.time, "sleep"):
        ats_api.fetch_jobs("workday", "h.wd1.myworkdayjobs.com|t|s", diag=diag)
    assert "truncated" not in diag
    assert _classify_outcome("ats_api", 1, None, {"fetch": diag, "ats": {}})[0] == "ok_ats_api"


def test_career_scrape_cut_short_is_partial():
    for stopped in ("page_limit_15", "time_budget_40s", "click_failed: TimeoutError"):
        d = {"scrape": {"pagination": {"stopped": stopped}}, "ats": {}}
        assert _classify_outcome("career_scrape", 50, None, d)[0] == "ok_career_scrape_partial", stopped
    d = {"scrape": {"outcome": "hard_timeout", "partial_jobs_kept": 9}, "ats": {}}
    assert _classify_outcome("career_scrape", 9, None, d)[0] == "ok_career_scrape_partial"
    # Paging that ran out of pages on its own is a complete list.
    for stopped in ("no_pager_found", "no_new_jobs_after_2_clicks", ""):
        d = {"scrape": {"pagination": {"stopped": stopped}}, "ats": {}}
        assert _classify_outcome("career_scrape", 50, None, d)[0] == "ok_career_scrape", stopped

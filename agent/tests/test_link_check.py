"""Unit tests for agent/link_check.py: is a job's own link still open?"""
from agent import link_check as lc


class _Resp:
    def __init__(self, status=200, text="", url="", history=(), payload=None):
        self.status_code, self.url, self.history = status, url, list(history)
        self._text, self._payload, self.encoding, self.raw = text, payload, "utf-8", None
        self.content = text.encode()

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def get(self, url, **kw):
        self.calls.append(url)
        return self.resp


def check(url, resp, title="Registered Nurse"):
    s = _Session(resp)
    return lc.check_link(url, title, s), s.calls


def test_gone_status_is_closed():
    (res, status, _), _ = check("https://x.com/jobs/123", _Resp(404))
    assert (res, status) == ("closed", 404)


def test_redirect_away_from_the_job_is_closed():
    r = _Resp(200, "<h1>All jobs</h1>", url="https://x.com/careers", history=[object()])
    assert check("https://x.com/careers/job/98765", r)[0][0] == "closed"
    # a redirect that keeps the job id is just a canonical link
    r = _Resp(200, "<h1>Registered Nurse</h1>", url="https://x.com/en/job/98765-nurse", history=[object()])
    assert check("https://x.com/careers/job/98765", r)[0][0] == "open"


def test_closed_message_on_the_page():
    r = _Resp(200, "<html><body><h2>Sorry, this job is no longer available.</h2></body></html>")
    res, _, detail = check("https://x.com/job/1/", r)[0]
    assert res == "closed" and "no longer available" in detail


def test_closed_words_inside_scripts_dont_count():
    page = ("<html><script>var t='This job is no longer available'</script>"
            "<h1>Registered Nurse</h1><p>Apply now</p></html>")
    assert check("https://x.com/job/1", _Resp(200, page))[0][0] == "open"


def test_unreadable_page_is_unclear():
    assert check("https://x.com/job/1", _Resp(200, "<div id=root></div>"))[0][0] == "unclear"
    assert check("https://x.com/job/1", _Resp(403))[0][0] == "unclear"
    assert check("https://x.com/job/1", _Resp(503))[0][0] == "unclear"
    assert lc.check_link("", "Nurse")[0] == "unclear"


def test_greenhouse_lever_and_workday_ask_the_board():
    (res, _, _), calls = check("https://boards.greenhouse.io/solmentalhealth/jobs/4741048005", _Resp(200, payload={"id": 1}))
    assert res == "open" and calls == ["https://boards-api.greenhouse.io/v1/boards/solmentalhealth/jobs/4741048005"]
    (res, _, _), _ = check("https://job-boards.greenhouse.io/acme/jobs/55?gh_src=x", _Resp(404))
    assert res == "closed"
    (res, _, _), calls = check("https://jobs.lever.co/acme/0c1d2e3f-aaaa-bbbb", _Resp(404))
    assert res == "closed" and calls == ["https://api.lever.co/v0/postings/acme/0c1d2e3f-aaaa-bbbb"]
    url = "https://jj.wd5.myworkdayjobs.com/en-US/JJ/job/Raritan-NJ/Nurse_R-123"
    (res, _, _), calls = check(url, _Resp(200, payload={"jobPostingInfo": {"title": "Nurse"}}))
    assert res == "open" and calls == ["https://jj.wd5.myworkdayjobs.com/wday/cxs/jj/JJ/job/Raritan-NJ/Nurse_R-123"]
    assert check(url, _Resp(404))[0][0] == "closed"
    assert check(url, _Resp(200, payload={"jobPostingInfo": {"canApply": False}}))[0][0] == "closed"
    assert check(url, _Resp(429))[0][0] == "unclear"



class _Seq:
    """Session answering each GET from a list, recording the URLs."""
    def __init__(self, *resps):
        self.resps, self.calls = list(resps), []

    def get(self, url, **kw):
        self.calls.append(url)
        return self.resps.pop(0)


def test_workday_site_host_uses_the_feed(monkeypatch):
    monkeypatch.setattr(lc.ats_api, "WORKDAY_PAUSE_SECONDS", 0)
    s = _Seq(_Resp(200, payload={"jobPostingInfo": {"title": "RN"}}))
    url = "https://wd3.myworkdaysite.com/en-US/recruiting/acme/External/job/Austin/RN_R123"
    assert lc.check_link(url, "RN", s)[0] == "open"
    assert s.calls == ["https://wd3.myworkdaysite.com/wday/cxs/acme/External/job/Austin/RN_R123"]


def test_workday_waits_out_429(monkeypatch):
    monkeypatch.setattr(lc.ats_api, "WORKDAY_PAUSE_SECONDS", 0)
    monkeypatch.setattr(lc.ats_api, "WORKDAY_429_WAITS", (0,))
    monkeypatch.setattr(lc.time, "sleep", lambda *_: None)
    busy = _Resp(429)
    busy.headers = {}
    s = _Seq(busy, _Resp(404))
    url = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Austin/RN_R1"
    assert lc.check_link(url, "RN", s)[0] == "closed"
    assert len(s.calls) == 2


def test_oracle_feed_open_and_fallthrough():
    url = ("https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/555")
    s = _Seq(_Resp(200, payload={"items": [{"Id": 555}]}))
    assert lc.check_link(url, "RN", s)[0] == "open"
    assert "recruitingCEJobRequisitionDetails" in s.calls[0] and "CX_1" in s.calls[0]
    # no requisition under that site number (stale site): read the page instead
    s = _Seq(_Resp(200, payload={"items": []}), _Resp(200, "<div id=root></div>"))
    res = lc.check_link(url, "RN", s)
    assert res[0] == "unclear" and len(s.calls) == 2 and lc.worth_rendering(res[0], res[2])


def test_only_plain_request_unclears_go_to_the_browser():
    assert lc.worth_rendering("unclear", "title not on page")
    assert lc.worth_rendering("unclear", "http 403")
    assert lc.worth_rendering("unclear", "Timeout")
    assert not lc.worth_rendering("unclear", "workday api: http 429")
    assert not lc.worth_rendering("unclear", "no usable link")
    assert not lc.worth_rendering("closed", "http 404")


def test_rendered_page_is_read_like_a_plain_one():
    page = "<html><body><h1>Registered Nurse</h1></body></html>"
    assert lc.read_page("https://x.com/job/1", "https://x.com/job/1", False, 200, page, "Registered Nurse")[0] == "open"
    assert lc.read_page("https://x.com/job/12345", "https://x.com/search", True, 200, page, "RN")[0] == "closed"

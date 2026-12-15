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

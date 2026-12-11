"""Rate limits, gzip, the CORS preflight cache and the blog sitemap.

Skipped unless SJH_TEST_DATABASE_URL points at a disposable database (same
setup as test_promote.py). Never point this at production.
"""
import gzip
import json
import sys

import pytest

from tests.test_promote import BASE_URL, setup  # noqa: F401  (fixture)
from tests.test_country_billing import db_url, env  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(not BASE_URL, reason="SJH_TEST_DATABASE_URL not set")


@pytest.fixture
def client(setup):
    client, conn = setup
    sys.modules["web_guards"]._counts.clear()
    return client


def test_login_is_rate_limited_per_ip(client):
    ip = {"X-Forwarded-For": "1.2.3.4"}
    codes = [client.post("/api/auth/login", json={"email": "x@y.z", "password": "nope"}, headers=ip).status_code
             for _ in range(16)]
    assert 429 not in codes[:15]
    assert codes[15] == 429
    # Another visitor is not affected.
    other = client.post("/api/auth/login", json={"email": "x@y.z", "password": "nope"},
                        headers={"X-Forwarded-For": "5.6.7.8"})
    assert other.status_code != 429


def test_last_forwarded_ip_is_used(client):
    # A client can prepend a fake address; the proxy's (last) entry still counts.
    for i in range(15):
        client.post("/api/auth/login", json={}, headers={"X-Forwarded-For": f"9.9.9.{i}, 1.2.3.4"})
    r = client.post("/api/auth/login", json={}, headers={"X-Forwarded-For": "8.8.8.8, 1.2.3.4"})
    assert r.status_code == 429
    assert r.headers["Retry-After"]


def test_admin_api_is_never_limited(client):
    for _ in range(700):
        r = client.get("/api/admin/staging/runs", headers={"X-Forwarded-For": "1.2.3.4"})
    assert r.status_code != 429


def test_preflight_is_cacheable(client):
    r = client.options("/api/jobs", headers={
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Authorization",
    })
    assert r.headers.get("Access-Control-Max-Age") == "7200"


def test_large_json_is_gzipped(client, monkeypatch):
    import flask
    app = client.application

    @app.get("/api/_big_test")
    def big():
        return flask.jsonify({"x": "a" * 5000})

    r = client.get("/api/_big_test", headers={"Accept-Encoding": "gzip"})
    assert r.headers["Content-Encoding"] == "gzip"
    assert json.loads(gzip.decompress(r.data))["x"] == "a" * 5000
    plain = client.get("/api/_big_test")
    assert "Content-Encoding" not in plain.headers


def test_blog_sitemap_lists_published_posts(env):
    from tests.test_blog import _admin, _post
    headers = _admin(env)
    post = _post(env, headers, title="Hello world sitemap").get_json()
    r = env["client"].get("/api/blog/sitemap.xml")
    assert r.status_code == 200 and r.mimetype == "application/xml"
    text = r.get_data(as_text=True)
    assert "https://www.jobbeggar.com/blog/" in text and "hello-world-sitemap" in text, (post, text)
    assert "<lastmod>" in text

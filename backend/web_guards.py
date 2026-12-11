"""Request guards for the public API: per-IP rate limits and gzip.

Rate limits are a fixed one-minute window per client IP, counted in this
worker's memory (no Redis). With several gunicorn workers each keeps its own
count, so the real ceiling is a little higher than the numbers below -- fine
for stopping a bot or a password-guessing script, which is the point.
Limits are generous on purpose: many Indian mobile users share one IP
behind their carrier's NAT.
"""
import gzip
import threading
import time

from flask import jsonify, request

# (methods, path prefix, requests per minute) -- first match wins.
RULES = (
    ({"POST"}, "/api/auth/login", 15),
    ({"POST"}, "/api/auth/register", 15),
    ({"POST"}, "/api/auth/google", 30),
    ({"POST"}, "/api/auth/forgot-password", 5),
    ({"POST"}, "/api/auth/reset-password", 10),
    ({"POST"}, "/api/auth/resend-verification", 5),
    ({"POST"}, "/api/contact", 5),
    ({"GET"}, "/api/jobs", 120),
    ({"GET"}, "/api/title-variants", 60),
    (None, "/api", 600),
)
# The scraper and admin panel call these with the admin key.
EXEMPT_PREFIXES = ("/api/admin/", "/api/health")

_counts = {}            # (rule index, ip) -> (window, count)
_lock = threading.Lock()
_window_seen = [0]


def client_ip():
    """The visitor's IP. Railway's proxy appends the address it saw to
    X-Forwarded-For, so the last entry is the one a client can't fake."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.remote_addr or "unknown"


def _match_rule():
    path, method = request.path, request.method
    if method == "OPTIONS" or path.startswith(EXEMPT_PREFIXES):
        return None
    for i, (methods, prefix, limit) in enumerate(RULES):
        if (methods is None or method in methods) and path.startswith(prefix):
            return i, limit
    return None


def check_rate_limit():
    rule = _match_rule()
    if rule is None:
        return None
    index, limit = rule
    window = int(time.time() // 60)
    key = (index, client_ip())
    with _lock:
        if window != _window_seen[0]:          # new minute: forget the old counts
            _counts.clear()
            _window_seen[0] = window
        seen_window, count = _counts.get(key, (window, 0))
        count = count + 1 if seen_window == window else 1
        _counts[key] = (window, count)
    if count > limit:
        retry = 60 - int(time.time() % 60)
        resp = jsonify({"error": "Too many requests. Please wait a minute and try again."})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry)
        return resp
    return None


GZIP_MIN_BYTES = 1024
_COMPRESSIBLE = ("application/json", "text/", "application/xml", "application/javascript")


def gzip_response(resp):
    """Compress text responses for browsers that accept gzip."""
    if (
        resp.direct_passthrough
        or resp.status_code < 200
        or resp.status_code in (204, 304)
        or "Content-Encoding" in resp.headers
        or "gzip" not in request.headers.get("Accept-Encoding", "").lower()
        or not (resp.mimetype or "").startswith(_COMPRESSIBLE)
    ):
        return resp
    data = resp.get_data()
    if len(data) < GZIP_MIN_BYTES:
        return resp
    resp.set_data(gzip.compress(data, compresslevel=5))
    resp.headers["Content-Encoding"] = "gzip"
    resp.headers["Content-Length"] = str(len(resp.get_data()))
    vary = resp.headers.get("Vary")
    resp.headers["Vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
    return resp


def init_app(app):
    app.before_request(check_rate_limit)
    app.after_request(gzip_response)

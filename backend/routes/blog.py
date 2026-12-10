"""The JobBeggar Brief (the blog): hiring signals pulled straight from company
career pages. Only admins write and publish posts; anyone can read them;
subscribers (plan == 'pro') can comment and like.

Admins are the accounts whose email is listed in ADMIN_EMAILS (config.py).
They can also delete any comment and ban a user from commenting
(blog_comment_bans); banned users can still read and like.
Moderation-only calls (deleting comments) also accept the shared X-Admin-Key
(same key as routes/staging.py); writing a post needs a logged-in admin so
it has an author.

Posts are plain text: blank lines separate paragraphs and a line starting
with "## " is a heading. The frontend renders them as text nodes, so there's
no HTML to sanitize.
"""
import re
import secrets
import uuid

from flask import Blueprint, Response, current_app, g, jsonify, request

import blog_html
from auth_utils import optional_auth, require_auth
from db.connection import get_cursor

bp = Blueprint("blog", __name__, url_prefix="/api/blog")

PAGE_SIZE = 12
TITLE_MIN, TITLE_MAX = 5, 150
SUBTITLE_MAX = 200
CATEGORY_MAX = 40
AUTHOR_NAME_MAX = 80
COMMENT_MAX = 2000
IMAGE_MAX_BYTES = 5 * 1024 * 1024
EXCERPT_CHARS = 220

# Magic-byte sniffing -- never trust the browser's Content-Type.
_IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def _sniff_image(data):
    for sig, ctype in _IMAGE_SIGNATURES:
        if data.startswith(sig):
            return ctype
    if len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _clean_text(value, keep_newlines=False):
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    allowed = {"\n", "\t"} if keep_newlines else set()
    text = "".join(ch for ch in text if ch.isprintable() or ch in allowed)
    if keep_newlines:
        text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _slugify(title):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80].strip("-")
    return slug or "post"


def _excerpt(body):
    text = " ".join(line[3:] if line.startswith("## ") else line for line in body.split("\n"))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS].rsplit(" ", 1)[0] + "..."


def _initials(name):
    parts = (name or "").split()
    return "".join(p[0] for p in parts[:2]).upper() or "?"


# --- who is asking ---------------------------------------------------------

def _admin_emails():
    raw = current_app.config.get("ADMIN_EMAILS") or ""
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _has_admin_key():
    expected = current_app.config.get("ADMIN_API_KEY")
    provided = request.headers.get("X-Admin-Key", "")
    return bool(expected and provided and secrets.compare_digest(provided, expected))


def _viewer():
    """The logged-in user (id, plan, email, is_admin, can_write) or None."""
    if getattr(g, "_blog_viewer", "unset") != "unset":
        return g._blog_viewer
    viewer = None
    if g.get("user_id"):
        cur = get_cursor()
        cur.execute("SELECT id, email, plan, full_name FROM users WHERE id = %s", (g.user_id,))
        row = cur.fetchone()
        if row:
            viewer = dict(row)
            viewer["is_admin"] = row["email"].lower() in _admin_emails()
            # comment + like: any signed-in user (the site is free now)
            viewer["can_engage"] = True
    g._blog_viewer = viewer
    return viewer


def _is_admin():
    v = _viewer()
    return bool(v and v["is_admin"]) or _has_admin_key()


def _subscriber_or_error():
    """For comments and likes."""
    v = _viewer()
    if v is None:
        return None, (jsonify({"error": "Log in to continue.", "code": "login_required"}), 401)
    if not v["can_engage"]:
        return None, (
            jsonify({"error": "Only subscribers can comment and like. Subscribe to join in.",
                     "code": "subscription_required"}),
            403,
        )
    return v, None


def _writer_or_error():
    """Writing, editing, deleting posts and uploading images: logged-in admins only."""
    v = _viewer()
    if v is None:
        return None, (jsonify({"error": "Log in to continue.", "code": "login_required"}), 401)
    if not v["is_admin"]:
        return None, (jsonify({"error": "Only the JobBeggar team can write posts.",
                               "code": "admin_required"}), 403)
    return v, None


def _is_comment_banned(user_id):
    cur = get_cursor()
    cur.execute("SELECT 1 FROM blog_comment_bans WHERE user_id = %s", (user_id,))
    return cur.fetchone() is not None


# --- serialization -----------------------------------------------------------

_POST_SELECT = """
    SELECT p.id, p.author_id, p.title, p.subtitle, p.category, p.slug, p.body, p.body_html, p.cover_image_id, p.status,
           p.reject_reason, p.created_at, p.updated_at, p.published_at,
           p.author_name AS author_name, p.author_name AS byline,
           (SELECT count(*) FROM blog_likes l WHERE l.post_id = p.id) AS like_count,
           (SELECT count(*) FROM blog_comments c WHERE c.post_id = p.id) AS comment_count,
           EXISTS (SELECT 1 FROM blog_likes l WHERE l.post_id = p.id AND l.user_id = %(viewer_id)s)
               AS liked_by_me
    FROM blog_posts p JOIN users u ON u.id = p.author_id
"""


def _post_json(row, full=False):
    viewer = _viewer()
    out = {
        "id": row["id"],
        "slug": row["slug"],
        "path": f"/blog/{row['id']}-{row['slug']}",
        "title": row["title"],
        "subtitle": row["subtitle"],
        "category": row["category"],
        "excerpt": _excerpt(row["body"]),
        "cover_url": (f"/api/blog/images/{row['cover_image_id']}" if row["cover_image_id"] else None),
        "cover_image_id": str(row["cover_image_id"]) if row["cover_image_id"] else None,
        "status": row["status"],
        # The optional byline typed in the editor; never the account/user name.
        # No byline -> no author shown.
        "author": ({"name": row["author_name"], "initials": _initials(row["author_name"])}
                   if row["author_name"] else None),
        "byline": row["byline"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
        "published_at": row["published_at"].isoformat() if row["published_at"] else None,
        "like_count": row["like_count"],
        "comment_count": row["comment_count"],
        "liked_by_me": bool(row["liked_by_me"]),
        "is_mine": bool(viewer and viewer["id"] == row["author_id"]),
    }
    if full:
        out["body"] = row["body"]
        out["body_html"] = row["body_html"]
    return out


def _fetch_post(post_id):
    cur = get_cursor()
    viewer = _viewer()
    cur.execute(_POST_SELECT + " WHERE p.id = %(id)s",
                {"viewer_id": viewer["id"] if viewer else None, "id": post_id})
    return cur.fetchone()


def _can_see(row):
    if row is None:
        return False
    if row["status"] == "published":
        return True
    viewer = _viewer()
    return bool(viewer and viewer["id"] == row["author_id"]) or _is_admin()


def _validate_post(body):
    title = _clean_text(body.get("title"))
    subtitle = _clean_text(body.get("subtitle")) or None
    category = re.sub(r"\s+", " ", _clean_text(body.get("category"))) or None
    if category and len(category) > CATEGORY_MAX:
        return None, f"Category must be {CATEGORY_MAX} characters or fewer."
    if category:
        # Reuse an existing category's spelling ("healthcare" -> "Healthcare")
        # so the filter doesn't split one topic into several.
        cur = get_cursor()
        cur.execute("SELECT category FROM blog_posts WHERE lower(category) = lower(%s) "
                    "ORDER BY created_at LIMIT 1", (category,))
        existing = cur.fetchone()
        if existing:
            category = existing["category"]
    author_name = re.sub(r"\s+", " ", _clean_text(body.get("author_name"))) or None
    if author_name and len(author_name) > AUTHOR_NAME_MAX:
        return None, f"Author name must be {AUTHOR_NAME_MAX} characters or fewer."
    body_html = None
    if body.get("body_html") is not None:
        # rich text from the editor: keep only safe tags/styles, derive plain text
        try:
            body_html = blog_html.sanitize(body.get("body_html"))
        except ValueError:
            return None, "This post is too large to save. Try splitting it into two posts."
        text = blog_html.to_text(body_html)
    else:
        text = _clean_text(body.get("body"), keep_newlines=True)
    if not TITLE_MIN <= len(title) <= TITLE_MAX:
        return None, f"Title must be {TITLE_MIN}-{TITLE_MAX} characters."
    if subtitle and len(subtitle) > SUBTITLE_MAX:
        return None, f"Subtitle must be {SUBTITLE_MAX} characters or fewer."
    if not text:
        return None, "Write something in the post first."
    cover = body.get("cover_image_id") or None
    if cover is not None:
        try:
            cover = str(uuid.UUID(str(cover)))
        except ValueError:
            return None, "Invalid cover image."
    return {"title": title, "subtitle": subtitle, "category": category, "author_name": author_name,
            "body": text,
            "body_html": body_html or None, "cover_image_id": cover,
            "republish": bool(body.get("republish"))}, None


def _check_cover_owner(cover_id, user_id, current_cover=None):
    """A post may only use a cover the author uploaded (or the one it already has)."""
    if cover_id is None or cover_id == current_cover:
        return True
    cur = get_cursor()
    cur.execute("SELECT owner_id FROM blog_images WHERE id = %s", (cover_id,))
    row = cur.fetchone()
    return bool(row and row["owner_id"] == user_id)


# --- reading -----------------------------------------------------------------

@bp.get("/me")
@optional_auth
def blog_me():
    v = _viewer()
    return jsonify({
        "logged_in": v is not None,
        "can_write": bool(v and v["is_admin"]),
        "can_engage": bool(v and v["can_engage"]),
        "comment_banned": bool(v and _is_comment_banned(v["id"])),
        "is_admin": _is_admin(),
    })


@bp.get("/posts")
@optional_auth
def list_posts():
    """Published posts, newest first. ?category=Healthcare filters (case-insensitive)."""
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    viewer = _viewer()
    params = {"viewer_id": viewer["id"] if viewer else None,
              "limit": PAGE_SIZE + 1, "offset": (page - 1) * PAGE_SIZE}
    where, order = "p.status = 'published'", "p.published_at DESC"
    category = _clean_text(request.args.get("category"))
    if category:
        where += " AND lower(p.category) = lower(%(category)s)"
        params["category"] = category
    cur = get_cursor()
    cur.execute(_POST_SELECT + f" WHERE {where} ORDER BY {order}, p.id DESC"
                " LIMIT %(limit)s OFFSET %(offset)s", params)
    rows = cur.fetchall()
    return jsonify({
        "posts": [_post_json(r) for r in rows[:PAGE_SIZE]],
        "page": page,
        "has_more": len(rows) > PAGE_SIZE,
    })


SITE_URL = "https://www.jobbeggar.com"


@bp.get("/sitemap.xml")
def sitemap():
    """Every published post, for search engines. Listed in the website's
    robots.txt, so new posts are found without a website deploy."""
    from xml.sax.saxutils import escape

    cur = get_cursor()
    cur.execute("SELECT id, slug, GREATEST(updated_at, published_at) AS changed FROM blog_posts "
                "WHERE status = 'published' ORDER BY published_at DESC")
    urls = [(f"{SITE_URL}/blog/{r['id']}-{r['slug']}", r["changed"]) for r in cur.fetchall()]
    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, changed in urls:
        body.append(f"  <url><loc>{escape(loc)}</loc>"
                    + (f"<lastmod>{changed.date().isoformat()}</lastmod>" if changed else "")
                    + "</url>")
    body.append("</urlset>")
    resp = current_app.response_class("\n".join(body) + "\n", mimetype="application/xml")
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@bp.get("/categories")
def list_categories():
    """Categories that have published posts, most used first."""
    cur = get_cursor()
    cur.execute(
        """
        SELECT category AS name, count(*) AS count FROM blog_posts
        WHERE status = 'published' AND category IS NOT NULL
        GROUP BY category ORDER BY count(*) DESC, category
        """
    )
    return jsonify([dict(r) for r in cur.fetchall()])


@bp.get("/posts/<int:post_id>")
@optional_auth
def get_post(post_id):
    row = _fetch_post(post_id)
    if not _can_see(row):
        return jsonify({"error": "Post not found"}), 404
    return jsonify(_post_json(row, full=True))


@bp.get("/posts/<int:post_id>/comments")
@optional_auth
def list_comments(post_id):
    row = _fetch_post(post_id)
    if not _can_see(row):
        return jsonify({"error": "Post not found"}), 404
    viewer = _viewer()
    admin = _is_admin()
    admin_emails = _admin_emails()
    cur = get_cursor()
    cur.execute(
        """
        SELECT c.id, c.author_id, c.body, c.created_at, u.full_name AS author_name,
               u.email AS author_email
        FROM blog_comments c JOIN users u ON u.id = c.author_id
        WHERE c.post_id = %s ORDER BY c.created_at, c.id
        """,
        (post_id,),
    )
    return jsonify([
        {
            "id": c["id"],
            "body": c["body"],
            "created_at": c["created_at"].isoformat(),
            "author": {"name": c["author_name"], "initials": _initials(c["author_name"])},
            "can_delete": admin or bool(viewer and viewer["id"] == c["author_id"]),
            "can_ban": admin and c["author_email"].lower() not in admin_emails,
        }
        for c in cur.fetchall()
    ])


@bp.get("/images/<image_id>")
def get_image(image_id):
    try:
        image_id = str(uuid.UUID(image_id))
    except ValueError:
        return jsonify({"error": "Not found"}), 404
    cur = get_cursor()
    cur.execute("SELECT content_type, data FROM blog_images WHERE id = %s", (image_id,))
    row = cur.fetchone()
    if row is None:
        return jsonify({"error": "Not found"}), 404
    resp = Response(bytes(row["data"]), mimetype=row["content_type"])
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# --- writing (subscribers) ---------------------------------------------------

@bp.post("/images")
@require_auth
def upload_image():
    viewer, err = _writer_or_error()
    if err:
        return err
    file = request.files.get("image")
    if file is None:
        return jsonify({"error": "No image uploaded."}), 400
    data = file.read(IMAGE_MAX_BYTES + 1)
    if len(data) > IMAGE_MAX_BYTES:
        return jsonify({"error": "Image must be 5 MB or smaller."}), 400
    ctype = _sniff_image(data)
    if ctype is None:
        return jsonify({"error": "Use a JPG, PNG, WebP or GIF image."}), 400
    image_id = str(uuid.uuid4())
    cur = get_cursor()
    cur.execute(
        "INSERT INTO blog_images (id, owner_id, content_type, data) VALUES (%s, %s, %s, %s)",
        (image_id, viewer["id"], ctype, data),
    )
    cur.connection.commit()
    return jsonify({"id": image_id, "url": f"/api/blog/images/{image_id}"}), 201


@bp.post("/posts")
@require_auth
def create_post():
    viewer, err = _writer_or_error()
    if err:
        return err
    data, problem = _validate_post(request.get_json(silent=True) or {})
    if problem:
        return jsonify({"error": problem}), 400
    if not _check_cover_owner(data["cover_image_id"], viewer["id"]):
        return jsonify({"error": "Invalid cover image."}), 400
    cur = get_cursor()
    cur.execute(
        """
        INSERT INTO blog_posts (author_id, title, subtitle, category, author_name, slug, body, body_html,
                                cover_image_id, status, published_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'published', now()) RETURNING id
        """,
        (viewer["id"], data["title"], data["subtitle"], data["category"], data["author_name"],
         _slugify(data["title"]), data["body"], data["body_html"], data["cover_image_id"]),
    )
    post_id = cur.fetchone()["id"]
    cur.connection.commit()
    return jsonify(_post_json(_fetch_post(post_id), full=True)), 201


@bp.put("/posts/<int:post_id>")
@require_auth
def update_post(post_id):
    """Any admin can edit any post; it stays published. {"republish": true}
    also moves it to the top of the list with today's date."""
    viewer, err = _writer_or_error()
    if err:
        return err
    row = _fetch_post(post_id)
    if row is None:
        return jsonify({"error": "Post not found"}), 404
    data, problem = _validate_post(request.get_json(silent=True) or {})
    if problem:
        return jsonify({"error": problem}), 400
    current_cover = str(row["cover_image_id"]) if row["cover_image_id"] else None
    if not _check_cover_owner(data["cover_image_id"], viewer["id"], current_cover):
        return jsonify({"error": "Invalid cover image."}), 400
    cur = get_cursor()
    cur.execute(
        """
        UPDATE blog_posts
        SET title = %s, subtitle = %s, category = %s, author_name = %s, slug = %s, body = %s, body_html = %s,
            cover_image_id = %s, status = 'published', reject_reason = NULL, updated_at = now(),
            -- "Republish" moves the post back to the top with today's date
            published_at = CASE WHEN %s THEN now() ELSE COALESCE(published_at, now()) END
        WHERE id = %s
        """,
        (data["title"], data["subtitle"], data["category"], data["author_name"], _slugify(data["title"]),
         data["body"], data["body_html"], data["cover_image_id"], data["republish"], post_id),
    )
    cur.connection.commit()
    return jsonify(_post_json(_fetch_post(post_id), full=True))


@bp.delete("/posts/<int:post_id>")
@optional_auth
def delete_post(post_id):
    if not _is_admin():
        return jsonify({"error": "Post not found"}), 404
    cur = get_cursor()
    cur.execute("DELETE FROM blog_posts WHERE id = %s RETURNING id", (post_id,))
    if cur.fetchone() is None:
        return jsonify({"error": "Post not found"}), 404
    cur.connection.commit()
    return jsonify({"deleted": True})


@bp.post("/posts/<int:post_id>/like")
@require_auth
def toggle_like(post_id):
    viewer, err = _subscriber_or_error()
    if err:
        return err
    row = _fetch_post(post_id)
    if row is None or row["status"] != "published":
        return jsonify({"error": "Post not found"}), 404
    cur = get_cursor()
    cur.execute("DELETE FROM blog_likes WHERE post_id = %s AND user_id = %s RETURNING 1",
                (post_id, viewer["id"]))
    liked = False
    if cur.fetchone() is None:
        cur.execute("INSERT INTO blog_likes (post_id, user_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (post_id, viewer["id"]))
        liked = True
    cur.execute("SELECT count(*) AS n FROM blog_likes WHERE post_id = %s", (post_id,))
    count = cur.fetchone()["n"]
    cur.connection.commit()
    return jsonify({"liked": liked, "like_count": count})


@bp.post("/posts/<int:post_id>/comments")
@require_auth
def add_comment(post_id):
    viewer, err = _subscriber_or_error()
    if err:
        return err
    row = _fetch_post(post_id)
    if row is None or row["status"] != "published":
        return jsonify({"error": "Post not found"}), 404
    if _is_comment_banned(viewer["id"]):
        return jsonify({"error": "You've been blocked from commenting.", "code": "comment_banned"}), 403
    text = _clean_text((request.get_json(silent=True) or {}).get("body"), keep_newlines=True)
    if not 1 <= len(text) <= COMMENT_MAX:
        return jsonify({"error": f"Comment must be 1-{COMMENT_MAX} characters."}), 400
    cur = get_cursor()
    cur.execute(
        "INSERT INTO blog_comments (post_id, author_id, body) VALUES (%s, %s, %s) RETURNING id, created_at",
        (post_id, viewer["id"], text),
    )
    c = cur.fetchone()
    cur.connection.commit()
    return jsonify({
        "id": c["id"],
        "body": text,
        "created_at": c["created_at"].isoformat(),
        "author": {"name": viewer["full_name"], "initials": _initials(viewer["full_name"])},
        "can_delete": True,
    }), 201


@bp.delete("/comments/<int:comment_id>")
@optional_auth
def delete_comment(comment_id):
    viewer = _viewer()
    cur = get_cursor()
    cur.execute("SELECT author_id FROM blog_comments WHERE id = %s", (comment_id,))
    c = cur.fetchone()
    if c is None or not ((viewer and viewer["id"] == c["author_id"]) or _is_admin()):
        return jsonify({"error": "Comment not found"}), 404
    cur.execute("DELETE FROM blog_comments WHERE id = %s", (comment_id,))
    cur.connection.commit()
    return jsonify({"deleted": True})


# --- moderation (admins) -----------------------------------------------------

@bp.post("/admin/comments/<int:comment_id>/ban")
@optional_auth
def ban_commenter(comment_id):
    """Ban this comment's author from commenting and delete the comment.
    {"delete_all": true} also removes every other comment they've written."""
    if not _is_admin():
        return jsonify({"error": "Admins only."}), 403
    body = request.get_json(silent=True) or {}
    cur = get_cursor()
    cur.execute(
        """
        SELECT c.author_id, u.full_name, u.email FROM blog_comments c
        JOIN users u ON u.id = c.author_id WHERE c.id = %s
        """,
        (comment_id,),
    )
    row = cur.fetchone()
    if row is None:
        return jsonify({"error": "Comment not found"}), 404
    if row["email"].lower() in _admin_emails():
        return jsonify({"error": "Admins can't be banned."}), 400
    viewer = _viewer()
    reason = _clean_text(body.get("reason"))[:500] or None
    cur.execute(
        """
        INSERT INTO blog_comment_bans (user_id, banned_by, reason) VALUES (%s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE SET reason = EXCLUDED.reason, banned_by = EXCLUDED.banned_by
        """,
        (row["author_id"], viewer["id"] if viewer else None, reason),
    )
    if body.get("delete_all"):
        cur.execute("DELETE FROM blog_comments WHERE author_id = %s", (row["author_id"],))
    else:
        cur.execute("DELETE FROM blog_comments WHERE id = %s", (comment_id,))
    deleted = cur.rowcount
    cur.connection.commit()
    return jsonify({"banned": row["full_name"], "deleted_comments": deleted})


@bp.get("/admin/bans")
@optional_auth
def list_bans():
    if not _is_admin():
        return jsonify({"error": "Admins only."}), 403
    cur = get_cursor()
    cur.execute(
        """
        SELECT b.user_id, u.full_name, u.email, b.reason, b.created_at
        FROM blog_comment_bans b JOIN users u ON u.id = b.user_id
        ORDER BY b.created_at DESC
        """
    )
    return jsonify([
        {"user_id": r["user_id"], "name": r["full_name"], "email": r["email"],
         "reason": r["reason"], "created_at": r["created_at"].isoformat()}
        for r in cur.fetchall()
    ])


@bp.delete("/admin/bans/<int:user_id>")
@optional_auth
def unban(user_id):
    if not _is_admin():
        return jsonify({"error": "Admins only."}), 403
    cur = get_cursor()
    cur.execute("DELETE FROM blog_comment_bans WHERE user_id = %s RETURNING user_id", (user_id,))
    if cur.fetchone() is None:
        return jsonify({"error": "Not banned"}), 404
    cur.connection.commit()
    return jsonify({"unbanned": True})


# --- traffic tracking ----------------------------------------------------------

# Visit tracking is a public, unauthenticated endpoint, so it is locked down:
# it only ever increments a counter (no other reads or writes), works only on
# published posts, accepts a tiny JSON body, normalizes the source to a short
# safe label, caps how many distinct sources a post can collect per day, and
# rate-limits each IP. A crafted link can't do more than add one visit.
KNOWN_SOURCES = {
    "linkedin", "x", "twitter", "facebook", "instagram", "threads", "whatsapp", "telegram",
    "reddit", "youtube", "email", "newsletter", "google", "bing", "duckduckgo", "direct",
    "jobbeggar",
}
MAX_SOURCES_PER_POST_PER_DAY = 25
VISITS_PER_IP_PER_MINUTE = 20
_DOMAIN_RE = re.compile(r"^[a-z0-9-]{1,30}(\.[a-z0-9-]{1,30}){1,3}$")
_visit_hits = {}  # ip -> [timestamps]; per process, good enough to stop floods


def _source_label(raw):
    src = str(raw or "").strip().lower()[:100]
    src = re.sub(r"^https?://", "", src).split("/")[0]
    if src.startswith("www."):
        src = src[4:]
    if not src:
        return "direct"
    # referrer domains -> their site name (linkedin.com, lnkd.in -> linkedin)
    aliases = {"lnkd.in": "linkedin", "t.co": "x", "x.com": "x", "m.facebook.com": "facebook",
               "l.facebook.com": "facebook", "lm.facebook.com": "facebook", "wa.me": "whatsapp",
               "out.reddit.com": "reddit", "old.reddit.com": "reddit"}
    if src in aliases:
        return aliases[src]
    base = src.split(".")[-2] if "." in src else src
    if base in KNOWN_SOURCES:
        return base
    if src in KNOWN_SOURCES or re.fullmatch(r"[a-z0-9_-]{1,30}", src):
        return src
    if _DOMAIN_RE.match(src):
        return src
    return "other"


def _rate_limited(ip):
    import time
    now = time.monotonic()
    hits = [t for t in _visit_hits.get(ip, []) if now - t < 60]
    if len(hits) >= VISITS_PER_IP_PER_MINUTE:
        _visit_hits[ip] = hits
        return True
    hits.append(now)
    _visit_hits[ip] = hits
    if len(_visit_hits) > 10000:  # keep memory bounded
        _visit_hits.clear()
    return False


@bp.post("/posts/<int:post_id>/visit")
def record_visit(post_id):
    """Called once per browser session when someone opens an article. The
    source is the link's utm_source (share links from the admin panel), else
    the referring site, else "direct"."""
    from ip_country import client_ip
    if request.content_length and request.content_length > 1024:
        return jsonify({"error": "Too large"}), 413
    if _rate_limited(client_ip() or "unknown"):
        return jsonify({"recorded": False}), 429
    body = request.get_json(silent=True)
    source = _source_label(body.get("source") if isinstance(body, dict) else None)
    cur = get_cursor()
    if source not in KNOWN_SOURCES:
        cur.execute("SELECT count(*) AS n FROM blog_post_visits WHERE post_id = %s AND day = CURRENT_DATE",
                    (post_id,))
        if cur.fetchone()["n"] >= MAX_SOURCES_PER_POST_PER_DAY:
            source = "other"
    cur.execute(
        """
        INSERT INTO blog_post_visits (post_id, source, visits)
        SELECT id, %s, 1 FROM blog_posts WHERE id = %s AND status = 'published'
        ON CONFLICT (post_id, source, day) DO UPDATE SET visits = blog_post_visits.visits + 1
        RETURNING post_id
        """,
        (source, post_id),
    )
    recorded = cur.fetchone() is not None
    cur.connection.commit()
    return jsonify({"recorded": recorded}), (200 if recorded else 404)


def article_utm_content(post_id):
    """utm_content value used on an article's share links; sign-ups store it
    (first touch, routes/auth.py) so they can be credited to the article."""
    return f"brief-{post_id}"


@bp.get("/admin/posts/<int:post_id>/stats")
@optional_auth
def post_stats(post_id):
    """Visits by source, plus sign-ups (and how many are subscribers now) whose
    first tagged visit was a share link for this article, by source."""
    if not _is_admin():
        return jsonify({"error": "Admins only."}), 403
    cur = get_cursor()
    cur.execute("SELECT 1 FROM blog_posts WHERE id = %s", (post_id,))
    if cur.fetchone() is None:
        return jsonify({"error": "Post not found"}), 404
    cur.execute(
        """
        SELECT source, sum(visits) AS visits,
               sum(visits) FILTER (WHERE day > CURRENT_DATE - 7) AS last_7_days
        FROM blog_post_visits WHERE post_id = %s GROUP BY source ORDER BY sum(visits) DESC
        """,
        (post_id,),
    )
    visits = [{"source": r["source"], "visits": int(r["visits"]), "last_7_days": int(r["last_7_days"] or 0)}
              for r in cur.fetchall()]
    cur.execute(
        """
        SELECT COALESCE(lower(utm_source), 'unknown') AS source, count(*) AS signups,
               count(*) FILTER (WHERE plan = 'pro') AS subscribers
        FROM users WHERE utm_content = %s GROUP BY 1 ORDER BY count(*) DESC
        """,
        (article_utm_content(post_id),),
    )
    signups = [{"source": r["source"], "signups": r["signups"], "subscribers": r["subscribers"]}
               for r in cur.fetchall()]
    return jsonify({
        "utm_content": article_utm_content(post_id),
        "total_visits": sum(v["visits"] for v in visits),
        "visits_by_source": visits,
        "total_signups": sum(s["signups"] for s in signups),
        "total_subscribers": sum(s["subscribers"] for s in signups),
        "signups_by_source": signups,
    })

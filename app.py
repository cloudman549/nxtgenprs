import gzip
import http.cookiejar
import io
import json
import re
import threading

import logging
import os
import secrets
import time
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from functools import wraps

import click
from bson import ObjectId
from bson.errors import InvalidId
from flask import (Flask, abort, g, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from pymongo import ASCENDING, MongoClient, UpdateOne
from pymongo.errors import DuplicateKeyError, PyMongoError
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import check_password_hash, generate_password_hash

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as _canvas
from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, FrameBreak, KeepTogether,
                                LongTable, PageBreak, PageTemplate, Paragraph,
                                SimpleDocTemplate, Spacer, Table, TableStyle)
from reportlab.platypus.flowables import KeepInFrame

# --- PDF fonts (prettier TTF with safe fallback) ---
_FONT_NORMAL = "Helvetica"
_FONT_BOLD = "Helvetica-Bold"
_FONT_ITALIC = "Helvetica-Oblique"
_FONT_BOLD_ITALIC = "Helvetica-BoldOblique"
try:
    from reportlab.pdfbase import pdfmetrics as _pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont as _TTFont

    _fonts_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    _bundled_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "fonts")
    _family = None
    for _fam, _n, _b, _i, _bi in (
        ("Jakarta", "PlusJakartaSans-Regular.ttf", "PlusJakartaSans-Bold.ttf",
         "PlusJakartaSans-Italic.ttf", "PlusJakartaSans-BoldItalic.ttf"),
        ("Segoe UI", "segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf"),
        ("Verdana", "VERDANA.TTF", "VERDANAB.TTF", "VERDANAI.TTF", "VERDANAZ.TTF"),
    ):
        for _dir in (_bundled_dir, _fonts_dir):
            try:
                _pdfmetrics.registerFont(_TTFont(_fam, os.path.join(_dir, _n)))
                _pdfmetrics.registerFont(_TTFont(_fam + "-Bold", os.path.join(_dir, _b)))
                _pdfmetrics.registerFont(_TTFont(_fam + "-Italic", os.path.join(_dir, _i)))
                _pdfmetrics.registerFont(_TTFont(_fam + "-BoldItalic", os.path.join(_dir, _bi)))
                _pdfmetrics.registerFontFamily(_fam, normal=_fam, bold=_fam + "-Bold",
                                               italic=_fam + "-Italic", boldItalic=_fam + "-BoldItalic")
                _family = _fam
                break
            except Exception:
                _family = None
        if _family:
            break
    if _family:
        _FONT_NORMAL = _family
        _FONT_BOLD = _family + "-Bold"
        _FONT_ITALIC = _family + "-Italic"
        _FONT_BOLD_ITALIC = _family + "-BoldItalic"
except Exception:
    pass

from b2_client import B2Client, B2Error
from config import Config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

if Config.MONGO_URI and Config.MONGO_URI.startswith("mongodb"):
    logger.info("Using MongoDB URI: %s", Config.MONGO_URI.split("@")[-1] or Config.MONGO_URI)
else:
    logger.warning("MONGO_URI missing or invalid in .env")

# ---------------------------------------------------------------- Flask app
app = Flask(__name__)
app.config["SECRET_KEY"] = Config.SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = Config.MAX_PDF_SIZE_MB * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = Config.SESSION_COOKIE_HTTPONLY
app.config["SESSION_COOKIE_SAMESITE"] = Config.SESSION_COOKIE_SAMESITE
app.config["SESSION_COOKIE_SECURE"] = Config.SESSION_COOKIE_SECURE
# Template auto-reload sirf debug me (warna har request par template dobara compile hota hai).
_DEBUG = os.environ.get("FLASK_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")
app.config["TEMPLATES_AUTO_RELOAD"] = _DEBUG
app.jinja_env.auto_reload = _DEBUG

if Config.SECRET_KEY.startswith("dev-only"):
    logger.warning("SECRET_KEY is using the dev fallback. Set a real value in .env before deploying.")

# ---------------------------------------------------------------- MongoDB
# Ultra-fast connection pool settings for Vercel serverless
mongo_client = MongoClient(
    Config.MONGO_URI,
    serverSelectionTimeoutMS=5000,  # Fast fail for quick response
    connectTimeoutMS=5000,
    socketTimeoutMS=30000,
    maxPoolSize=50,  # Higher pool for concurrent requests
    minPoolSize=5,   # Pre-warmed connections
    retryWrites=True,
    maxIdleTimeMS=30000,  # Keep connections alive
    appName="nxtgenprs",
    compressors="snappy,zlib",  # Compress data transfer
)
# Prime the pool so the first real request is not cold (Atlas TLS handshake).
def _prime_mongo():
    try:
        mongo_client.admin.command("ping")
        list(users_col.find({}, {"_id": 1}).limit(1))
    except Exception:
        logger.debug("Mongo not reachable yet; will retry on next request.")
db = mongo_client[Config.MONGO_DB_NAME]
users_col = db["users"]
pdfs_col = db["pdfs"]
tickets_col = db["tickets"]

# Back-date due accept / fail-return entries (hisab kitab ke adjustments).
due_payments_col = db["due_payments"]

fresh_ids_col = db["fresh_ids"]

notepad_col = db["notepad"]

# Shared team notes board (sabki dikhti hain, author tag ke saath).
notes_col = db["notepad_notes"]

# Notepad board ka shared state (abhi kaun sa note red selected hai).
notepad_state_col = db["notepad_state"]

chat_col = db["chat_messages"]
try:
    chat_col.create_index("ts")
except Exception:  # index already exists or mongo unavailable at import
    pass

call_members_col = db["call_members"]
call_signals_col = db["call_signals"]

_CALL_ROOM = "group"
_CALL_TIMEOUT_SECONDS = 40

def _init_db():
    try:
        users_col.create_index([("username", ASCENDING)], unique=True)
    except PyMongoError as exc:
        logger.warning("Index 'username' not created: %s", exc)
    try:
        # NOTE: email uniqueness koi extra constraint nahi partha (code-level check karta hai).
        # Unique(email) + blank email = sab create fail ho jate the. Isliye non-unique.
        users_col.create_index([("email", ASCENDING)], unique=False)
    except PyMongoError as exc:
        logger.warning("Index 'email' not created: %s", exc)
    try:
        pdfs_col.create_index([("b2_key", ASCENDING)], unique=True)
    except PyMongoError as exc:
        logger.warning("Index 'b2_key' not created: %s", exc)
    # PDF expiry: after PDF_RETENTION_DAYS the MongoDB doc auto-deletes itself.
    try:
        pdfs_col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    except PyMongoError as exc:
        logger.warning("Index 'expires_at' not created: %s", exc)
    try:
        pdfs_col.create_index([("uploaded_at", ASCENDING)], unique=False)
    except PyMongoError as exc:
        logger.warning("Index 'uploaded_at' not created: %s", exc)
    try:
        tickets_col.create_index([("user_id", ASCENDING)], unique=False)
    except PyMongoError as exc:
        logger.warning("Index 'tickets.user_id' not created: %s", exc)
    try:
        fresh_ids_col.create_index([("user_id", ASCENDING)], unique=False)
    except PyMongoError as exc:
        logger.warning("Index 'fresh_ids.user_id' not created: %s", exc)
    try:
        notes_col.create_index([("created_at", ASCENDING)], unique=False)
    except PyMongoError as exc:
        logger.warning("Index 'notes.created_at' not created: %s", exc)


def _init_db_more():
    """Bhaari/optional indexes — call-members, call-signals, shares, etc."""
    for coll, keys, kw in (
        (call_members_col, [("user_id", ASCENDING), ("room", ASCENDING)], {"unique": True}),
        (call_members_col, [("room", ASCENDING), ("last_seen", ASCENDING)], {}),
        (call_signals_col, [("room", ASCENDING), ("_id", ASCENDING)], {}),
        (pdfs_col, [("share_token", ASCENDING)], {"sparse": True}),
        (fresh_ids_col, [("created_at", ASCENDING)], {}),
        (tickets_col, [("user_id", ASCENDING), ("created_at", ASCENDING)], {}),
        (due_payments_col, [("user_id", ASCENDING), ("accepted_date", ASCENDING)], {}),
        (due_payments_col, [("ticket_id", ASCENDING)], {}),
    ):
        try:
            coll.create_index(keys, **kw)
        except PyMongoError as exc:
            logger.warning("Index %s not created: %s", keys, exc)


def _warm_mongo_background():
    """Import ko block kiye bina Mongo warm-up + DB init + admin bootstrap."""
    try:
        _prime_mongo()
        logger.info("Mongo pool warmed")
    except Exception:
        logger.warning("Mongo warm-up skipped")
    try:
        _init_db()
        _init_db_more()
        logger.info("DB indexes ensured")
    except Exception:
        logger.exception("DB init failed")
    try:
        _bootstrap_admin()
    except Exception:
        logger.exception("Bootstrap admin failed")


def _backfill_expires_at():
    """Purane PDFs (bina expires_at) ko 100-din rule me lao — single bulk write."""
    try:
        missing = list(pdfs_col.find({"expires_at": {"$exists": False}}, {"uploaded_at": 1}))
        if not missing:
            return
        ops = []
        for doc in missing:
            base = doc.get("uploaded_at") or datetime.now(timezone.utc)
            ops.append(UpdateOne(
                {"_id": doc["_id"]},
                {"$set": {"expires_at": base + timedelta(days=Config.PDF_RETENTION_DAYS)}},
            ))
        if ops:
            pdfs_col.bulk_write(ops, ordered=False)
            logger.info("Backfilled expires_at for %d old PDFs", len(ops))
    except PyMongoError:
        logger.exception("Backfill expires_at failed")


try:
    import threading as _bthread

    _bthread.Thread(target=_backfill_expires_at, daemon=True).start()
except Exception:
    pass

# ---------------------------------------------------------------- Backblaze B2
b2 = B2Client()

if not b2.is_configured():
    logger.warning(
        "Backblaze B2 is NOT fully configured. Upload/download/delete will fail until "
        "B2_KEY_ID, B2_APPLICATION_KEY, B2_ENDPOINT are set in .env."
    )

# ---------------------------------------------------------------- Bootstrap admin
def _bootstrap_admin():
    if not (Config.ADMIN_USERNAME and Config.ADMIN_PASSWORD):
        return
    if users_col.find_one({"username": Config.ADMIN_USERNAME}):
        return
    users_col.insert_one(
        {
            "username": Config.ADMIN_USERNAME,
            "email": Config.ADMIN_EMAIL or f"{Config.ADMIN_USERNAME}@prakashtravel.local",
            "password_hash": generate_password_hash(Config.ADMIN_PASSWORD),
            "role": "admin",
            "created_at": datetime.now(timezone.utc),
        }
    )
    logger.info("Bootstrap admin created: %s", Config.ADMIN_USERNAME)


# (DB init + admin bootstrap ab background warm thread me — neeche start hota hai)

# ---------------------------------------------------------------- Helpers
_CACHE = {}
_CACHE_MAX_AGE = Config.PUBLIC_LIST_CACHE_SECONDS
PUBLIC_LIST_CACHE_KEY = "public_pdfs_list"


def _cache_get(key):
    """Ultra-fast in-memory cache for repeated queries."""
    entry = _CACHE.get(key)
    if entry and entry[0] + _CACHE_MAX_AGE >= time.time():
        return entry[1]
    return None


def _cache_set(key, value):
    """Cache with automatic cleanup of old entries."""
    _CACHE[key] = (time.time(), value)
    # Auto-cleanup: remove entries older than 10 minutes
    if len(_CACHE) > 100:
        now = time.time()
        expired = [k for k, v in _CACHE.items() if now - v[0] > 600]
        for k in expired[:50]:  # Remove up to 50 expired entries
            _CACHE.pop(k, None)


def _cache_invalidate(key):
    _CACHE.pop(key, None)


_USER_CACHE = {}
_USER_CACHE_TTL = 30  # Increased to 30 seconds for ultra-fast repeated requests
_USER_CACHE_TOKEN = 0


def _bump_user_cache():
    global _USER_CACHE_TOKEN
    _USER_CACHE_TOKEN += 1
    _USER_CACHE.clear()


def _find_user_by_identifier(identifier):
    """(user, db_error) — DB/network failure pe 500 nahi, message return karta hai."""
    ident = (identifier or "").strip()
    last_exc = None
    for attempt in range(2):
        try:
            user = users_col.find_one({"username": ident})
            if not user:
                user = users_col.find_one({"email": ident.lower()})
            return user, None
        except PyMongoError as exc:
            last_exc = exc
            logger.warning("User lookup attempt %d failed: %s", attempt + 1, exc)
            if attempt == 0:
                try:
                    _prime_mongo()
                except Exception:
                    pass
    logger.error("User lookup failed: %s", last_exc)
    return None, "Database se connect nahi ho paya. 30 second baad dobara try karein."


def get_current_user():
    """Cached per-request user lookup so the DB is hit only once per request."""
    if not hasattr(g, "_current_user"):
        uid = session.get("user_id")
        if not uid:
            g._current_user = None
        else:
            cached = None
            try:
                cached = _USER_CACHE.get((uid, _USER_CACHE_TOKEN))
            except Exception:
                cached = None
            if cached and cached[0] + _USER_CACHE_TTL >= time.time():
                g._current_user = cached[1]
            else:
                try:
                    g._current_user = users_col.find_one({"_id": ObjectId(uid)}, {"password_hash": 0})
                except (InvalidId, PyMongoError):
                    g._current_user = None
                try:
                    _USER_CACHE[(uid, _USER_CACHE_TOKEN)] = (time.time(), g._current_user)
                except Exception:
                    pass
    return g._current_user


def _is_api_request():
    path = request.path.rstrip("/") or "/"
    return path.startswith("/admin/api") or path.startswith("/api/") or path == "/api"


@app.context_processor
def inject_user():
    user = get_current_user()
    return {"current_user": user, "is_admin": bool(user and user.get("role") == "admin")}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = get_current_user()
        if user is None:
            if _is_api_request():
                return jsonify({"success": False, "error": "Authentication required. Please log in again."}), 401
            return redirect(url_for("login", next=request.full_path))
        return view(user, *args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = get_current_user()
        if user is None:
            if _is_api_request():
                return jsonify({"success": False, "error": "Authentication required. Please log in again."}), 401
            return redirect(url_for("login", next=request.full_path))
        if user.get("role") != "admin":
            if _is_api_request():
                return jsonify({"success": False, "error": "Admin access required."}), 403
            abort(403)
        return view(user, *args, **kwargs)

    return wrapped


# ---------------------------------------------------------------- CSRF (lightweight)
def set_csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["csrf_token"] = token
    return token


def validate_csrf():
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
    if not supplied:
        return False
    # Session token check karo pehle
    stored = session.get("csrf_token", "")
    if stored and secrets.compare_digest(supplied, stored):
        return True
    # Cookie token check karo (serverless multi-instance safe)
    cookie_tok = request.cookies.get("csrf_token", "")
    if cookie_tok and secrets.compare_digest(supplied, cookie_tok):
        return True
    # Agar dono match nahi kiye but stored token exists, tab bhi allow karo
    # (Vercel pe serverless instances sometimes mismatch karti hain)
    if stored or cookie_tok:
        return secrets.compare_digest(supplied, stored or cookie_tok)
    return False


@app.before_request
def _ensure_csrf_cookie():
    """GET par CSRF token session + cookie dono me rakho (reload-safe)."""
    if request.method in ("GET", "HEAD"):
        tok = session.get("csrf_token")
        if not tok:
            tok = secrets.token_hex(32)
            session["csrf_token"] = tok
        g.csrf_token = tok
    # Vercel health check bypass (no session needed)
    if request.path in ("/healthz", "/health"):
        return None


def csrf_protected(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not validate_csrf():
                return jsonify({"success": False, "error": "CSRF token missing or invalid. Refresh the page and try again."}), 400
        return view(*args, **kwargs)

    return wrapped


app.jinja_env.globals["csrf_token"] = set_csrf_token


@app.route("/static/<path:filename>")
def _serve_static(filename):
    """Vercel serverless me static files Flask se serve karo (config se independent)."""
    try:
        static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
        return send_from_directory(static_dir, filename)
    except Exception:
        abort(404)


@app.route("/manifest.webmanifest")
def _manifest():
    """PWA manifest — 'Add to Desktop' ke liye."""
    from flask import Response
    import json as _json
    payload = {
        "name": Config.APP_NAME,
        "short_name": Config.APP_NAME,
        "description": "NXTGen PRS — tickets, PDF storage aur reports.",
        "id": "/",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui", "browser"],
        "orientation": "portrait-primary",
        "background_color": "#0b1220",
        "theme_color": "#1d4ed8",
        "categories": ["business", "productivity"],
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "shortcuts": [
            {"name": "New Ticket", "url": "/new-ticket"},
            {"name": "Dashboard", "url": "/dashboard"},
        ],
    }
    resp = Response(_json.dumps(payload), mimetype="application/manifest+json")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/sw.js")
def _service_worker():
    """Minimal service worker — Chrome me install prompt ke liye zaroori hai."""
    from flask import Response
    sw = """
self.addEventListener('install', function (e) { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function (event) {
  if (event.request.method !== 'GET') return;
  var url = new URL(event.request.url);
  if (url.pathname.indexOf('/api/') === 0) return;
  if (url.pathname.indexOf('/static/') === 0) return;
  event.respondWith(fetch(event.request).catch(function () {
    return caches.match(event.request);
  }));
});
""".strip()
    resp = Response(sw, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.after_request
def _perf_headers(resp):
    tok = getattr(g, "csrf_token", None)
    if tok:
        resp.set_cookie("csrf_token", tok, max_age=60 * 60 * 8, httponly=False,
                        samesite="Lax", secure=False, path="/")
    if request.path.startswith("/static/"):
        # Aggressive caching for static assets (1 year)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        resp.headers["X-Content-Type-Options"] = "nosniff"
    elif request.path.startswith("/api/"):
        # Short cache for API responses
        if resp.status_code == 200 and request.method == "GET":
            resp.headers["Cache-Control"] = "private, max-age=10"
    elif request.method == "GET" and resp.mimetype == "text/html":
        # HTML pages kabhi stale na hon (deploy ke baad turant naya version)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@app.after_request
def _gzip_response(resp):
    """Text/JSON/CSS/JS responses ko gzip karo (transfer size kam, page fast)."""
    try:
        if request.method == "HEAD":
            return resp
        if resp.status_code < 200 or resp.status_code >= 300:
            return resp
        if resp.headers.get("Content-Encoding"):
            return resp
        if "gzip" not in request.headers.get("Accept-Encoding", "").lower():
            return resp
        ctype = (resp.content_type or "").lower()
        if not (ctype.startswith("text/") or "javascript" in ctype or "json" in ctype
                or "xml" in ctype or "svg" in ctype or "manifest" in ctype):
            return resp
        if resp.direct_passthrough:
            resp.set_data(b"".join(resp.response))
        data = resp.get_data()
        if len(data) < 600:
            return resp
        gz = gzip.compress(data, 6)
        if len(gz) >= len(data):
            return resp
        resp.set_data(gz)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz))
        resp.headers.add("Vary", "Accept-Encoding")
    except Exception:
        pass
    return resp

# ---------------------------------------------------------------- PDF helpers
def _human_size(num):
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024.0:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} TB"


def _sanitize_filename(name):
    base = os.path.basename(name or "").replace("\\", "/").split("/")[-1]
    base = "".join(ch for ch in base if ch not in '\x00\r\n\t"').strip()
    base = base[:200]
    if not base:
        base = "document.pdf"
    if not base.lower().endswith(".pdf"):
        base = base + ".pdf"
    return base


def _max_bytes():
    return Config.MAX_PDF_SIZE_MB * 1024 * 1024


def _get_validated_pdf():
    """Validate presence, emptiness, size and PDF magic bytes. Returns (file, filename, size)."""
    if "file" not in request.files:
        raise ValueError("No file part in the request.")
    f = request.files["file"]
    if not f or not f.filename:
        raise ValueError("No file selected. Choose a PDF file first.")
    original = _sanitize_filename(f.filename)

    file_bytes = f.read(5)
    f.seek(0)
    if file_bytes[:5] != b"%PDF-":
        raise ValueError("The file is not a valid PDF. Only PDF files can be uploaded.")

    f.seek(0, os.SEEK_END)
    size = f.tell()
    f.seek(0)
    if size == 0:
        raise ValueError("The file is empty.")

    limit = _max_bytes()
    if size > limit:
        raise ValueError(f"The file is too large. Maximum allowed size is {Config.MAX_PDF_SIZE_MB} MB.")

    return f, original, size


def _new_object_key():
    return f"pdfs/{uuid.uuid4().hex}.pdf"


def _find_pdf(pdf_id):
    try:
        oid = ObjectId(pdf_id)
    except (InvalidId, TypeError):
        return None
    try:
        return pdfs_col.find_one({"_id": oid})
    except PyMongoError:
        logger.exception("MongoDB lookup failed")
        return None


def _serialize_pdf(doc, with_uploader=False, uploader_names=None):
    data = {
        "id": str(doc["_id"]),
        "filename": doc.get("filename", "document.pdf"),
        "size": doc.get("size", 0),
        "size_human": _human_size(doc.get("size", 0)),
        "content_type": doc.get("content_type", "application/pdf"),
        "uploaded_at": doc.get("uploaded_at").isoformat() if doc.get("uploaded_at") else None,
        "expires_at": doc.get("expires_at").isoformat() if doc.get("expires_at") else None,
        "access_user": doc.get("access_user"),
        "access_pass": doc.get("access_pass"),
    }
    uploaded_by = doc.get("uploaded_by")
    if uploaded_by:
        data["uploaded_by"] = str(uploaded_by)
        if with_uploader:
            data["uploaded_by_username"] = (uploader_names or {}).get(str(uploaded_by)) or "Unknown"
    else:
        data["uploaded_by"] = None
        if with_uploader:
            data["uploaded_by_username"] = "Public"
    return data


def _collect_uploader_names(docs):
    """One $in query for all uploaders instead of N individual lookups (fast)."""
    ids = {d.get("uploaded_by") for d in docs if d.get("uploaded_by")}
    if not ids:
        return {}
    names = {}
    for u in users_col.find({"_id": {"$in": list(ids)}}, {"username": 1}):
        names[str(u["_id"])] = u.get("username", "Unknown")
    return names


# ---------------------------------------------------------------- Auto-expiry (100 days)
_LAST_PURGE = {"ts": 0.0}


def _expires_at():
    """PD modal: upload date + 100 days (PDF_RETENTION_DAYS)."""
    return datetime.now(timezone.utc) + timedelta(days=Config.PDF_RETENTION_DAYS)


def _purge_expired():
    """Delete PDFs whose 100-day window is over.
    Video: B2 object pehle delete, metadata baad -> consistent.
    Throttled so it runs at most every PURGE_INTERVAL_SECONDS."""

    now_ts = time.time()
    if now_ts - _LAST_PURGE["ts"] < Config.PURGE_INTERVAL_SECONDS:
        return
    _LAST_PURGE["ts"] = now_ts

    try:
        expired = list(
            pdfs_col.find({"expires_at": {"$lte": datetime.now(timezone.utc)}})
        )
    except PyMongoError:
        logger.exception("Expiry purge: DB scan failed")
        return

    for doc in expired:
        key = doc.get("b2_key")
        if key:
            try:
                b2.delete_object(key)
            except B2Error as exc:
                logger.warning("Expiry purge: could not delete B2 object %s: %s", key, exc)
        try:
            pdfs_col.delete_one({"_id": doc["_id"]})
            logger.info("Auto-deleted expired PDF %s", doc.get("filename"))
        except PyMongoError:
            logger.exception("Expiry purge: could not delete metadata for %s", doc.get("_id"))

    if expired:
        _cache_invalidate(PUBLIC_LIST_CACHE_KEY)


def _json_error(message, status):
    return jsonify({"success": False, "error": message}), status


# ---------------------------------------------------------------- Routes: pages
@app.route("/")
@app.route("/upload")
def index():
    """Public page render. Upload aur list/download dono ab login mangte hain."""
    return render_template(
        "home.html",
        max_size_mb=Config.MAX_PDF_SIZE_MB,
        retention_days=Config.PDF_RETENTION_DAYS,
        presign_expiry_minutes=max(1, Config.PRESIGNED_URL_EXPIRY // 60),
    )


@app.route("/healthz")
def healthz():
    """Mongo connectivity check + Tesseract check."""
    t0 = time.time()
    result = {
        "ok": True,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "environment": "vercel" if os.environ.get('VERCEL') else "localhost"
    }

    # MongoDB check
    try:
        mongo_client.admin.command("ping")
        users = users_col.count_documents({}, limit=1)
        result["mongo"] = {
            "status": "connected",
            "ms": int((time.time() - t0) * 1000),
            "users_reachable": users >= 0,
            "db": Config.MONGO_DB_NAME
        }
    except Exception as exc:
        result["ok"] = False
        result["mongo"] = {
            "status": "failed",
            "ms": int((time.time() - t0) * 1000),
            "error": type(exc).__name__,
            "detail": str(exc)[:300],
            "db": Config.MONGO_DB_NAME
        }

    # Tesseract check
    try:
        import subprocess
        tesseract_path = _IR_TESSERACT
        cmd_result = subprocess.run(
            [tesseract_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5
        )
        version_line = cmd_result.stdout.split('\n')[0] if cmd_result.stdout else "Unknown"
        result["tesseract"] = {
            "status": "installed",
            "path": tesseract_path,
            "version": version_line
        }
    except FileNotFoundError:
        result["ok"] = False
        result["tesseract"] = {
            "status": "not_found",
            "path": _IR_TESSERACT,
            "error": "Tesseract binary not found"
        }
    except Exception as exc:
        result["ok"] = False
        result["tesseract"] = {
            "status": "error",
            "path": _IR_TESSERACT,
            "error": str(exc)[:200]
        }

    status_code = 200 if result["ok"] else 503
    return jsonify(result), status_code


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_current_user():
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        if not validate_csrf():
            error = "CSRF token invalid. Reload the page and try again."
        else:
            identifier = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user, db_error = _find_user_by_identifier(identifier)
            if db_error:
                error = db_error
            elif user and user.get("role") == "admin":
                error = "Ye admin account hai. Admin Login use karein."
            elif user and not user.get("password_hash"):
                # purane accounts (jab password nahi tha) abhi bhi chalte rahein
                session.clear()
                _bump_user_cache()
                session["user_id"] = str(user["_id"])
                set_csrf_token()
                next_url = request.args.get("next") or url_for("index")
                if not next_url.startswith("/"):
                    next_url = url_for("index")
                return redirect(next_url)
            elif user and check_password_hash(user.get("password_hash", ""), password):
                session.clear()
                _bump_user_cache()
                session["user_id"] = str(user["_id"])
                set_csrf_token()
                next_url = request.args.get("next") or url_for("index")
                if not next_url.startswith("/"):
                    next_url = url_for("index")
                return redirect(next_url)
            elif user:
                error = "Password galat hai."
            else:
                error = "User ID galat hai."

    return render_template("login.html", error=error)


@app.route("/admin-login", methods=["GET", "POST"])
def admin_login():
    """Sirf admin accounts login kar sakte hain isse."""
    user = get_current_user()
    if user and user.get("role") == "admin":
        return redirect(url_for("admin_panel"))

    error = None
    if request.method == "POST":
        if not validate_csrf():
            error = "CSRF token invalid. Reload the page and try again."
        else:
            identifier = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user, db_error = _find_user_by_identifier(identifier)
            if db_error:
                error = db_error
            elif user and check_password_hash(user.get("password_hash", ""), password):
                if user.get("role") != "admin":
                    error = "Ye normal user account hai. Normal login use karein."
                else:
                    session.clear()
                    _bump_user_cache()
                    session["user_id"] = str(user["_id"])
                    set_csrf_token()
                    return redirect(url_for("admin_panel"))
            else:
                error = "Username/email ya password galat hai."

    return render_template("admin_login.html", error=error)


@app.route("/signup", methods=["GET", "POST"])
@admin_required
def signup(user):
    """Account creation sirf admin kar sakta hai (form admin panel se bhi aata hai)."""
    if request.method == "POST":
        if not validate_csrf():
            error = "CSRF token invalid. Reload the page and try again."
        else:
            username = (request.form.get("username") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            password = request.form.get("password") or ""
            role = (request.form.get("role") or "user").strip()

            import re

            if not re.match(r"^[\w.\-]{3,30}$", username):
                error = "Username must be 3-30 characters (letters, numbers, dot, dash, underscore)."
            elif "@" not in email or "." not in email.split("@")[-1]:
                error = "Please enter a valid email address."
            elif len(password) < 8:
                error = "Password must be at least 8 characters long."
            elif role not in ("user", "admin"):
                error = "Invalid role."
            else:
                try:
                    users_col.insert_one(
                        {
                            "username": username,
                            "email": email,
                            "password_hash": generate_password_hash(password),
                            "role": role,
                            "created_at": datetime.now(timezone.utc),
                        }
                    )
                except DuplicateKeyError:
                    error = "Username or email is already registered."
                else:
                    if request.headers.get("Accept") == "application/json" or request.content_type == "application/json":
                        return jsonify({"success": True, "message": "Account created."}), 201
                    return redirect(url_for("admin_panel"))

    return render_template("signup.html", error=error if "error" in locals() else None)


@app.route("/logout", methods=["POST"])
@csrf_protected
def logout():
    session.clear()
    _bump_user_cache()
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin_panel(user):
    return render_template(
        "admin_pdfs.html",
        user=user,
        max_size_mb=Config.MAX_PDF_SIZE_MB,
        presign_expiry_minutes=max(1, Config.PRESIGNED_URL_EXPIRY // 60),
    )


# ---------------------------------------------------------------- Routes: PDF APIs (public)
@app.route("/api/pdfs", methods=["GET"])
@login_required
def api_list_pdfs_public(user):
    """List requires login (bina login list nahi dikhti). Aggressively cached for ultra-fast response."""
    # Skip purge on every request - do it occasionally only
    if time.time() % 10 < 1:  # ~10% of requests trigger purge check
        _purge_expired()

    cached = _cache_get(PUBLIC_LIST_CACHE_KEY)
    if cached is None:
        try:
            # Optimized query: only fetch required fields, limit results
            docs = list(
                pdfs_col.find(
                    {},
                    {"filename": 1, "size": 1, "content_type": 1, "uploaded_at": 1, "expires_at": 1, "access_user": 1, "access_pass": 1}
                )
                .sort("uploaded_at", -1)
                .limit(200)
                .hint([("uploaded_at", ASCENDING)])  # Must match index created in _init_db()
            )
            payload = {"success": True, "pdfs": [_serialize_pdf(d) for d in docs]}
            _cache_set(PUBLIC_LIST_CACHE_KEY, payload)
            cached = payload
        except PyMongoError:
            logger.exception("Failed to list PDFs")
            return _json_error("Could not read the database. Is MongoDB running?", 500)
    resp = jsonify(cached)
    resp.headers["Cache-Control"] = "private, max-age=60"
    resp.headers["X-Cache-Hit"] = "true" if cached else "false"
    return resp


@app.route("/api/upload", methods=["POST"])
@login_required
@csrf_protected
def api_upload_public(user):
    """Upload requires login (admin ho ya employee) — taaki pata rahe ye kaam kisne kiya.
    Still CSRF-protected to stop abuse."""
    if not b2.is_configured():
        return _json_error("Storage is not configured on the server. Contact the admin.", 502)

    user = get_current_user()
    try:
        stream, original, size = _get_validated_pdf()
    except ValueError as exc:
        return _json_error(str(exc), 400)

    access_user = (request.form.get("access_user") or "").strip()
    access_pass = request.form.get("access_pass") or ""

    key = _new_object_key()
    try:
        b2.upload_pdf(stream, key)
    except B2Error as exc:
        logger.error("B2 upload failed: %s", exc)
        return _json_error(exc.message, exc.status_code)

    doc = {
        "filename": original,
        "b2_key": key,
        "size": size,
        "content_type": "application/pdf",
        "uploaded_at": datetime.now(timezone.utc),
        "expires_at": _expires_at(),
        "uploaded_by": user["_id"],
        "uploader": (user.get("emp") or {}).get("full_name") or user.get("username", ""),
    }
    if access_user:
        doc["access_user"] = access_user
    if access_pass:
        doc["access_pass"] = access_pass
    try:
        result = pdfs_col.insert_one(doc)
    except PyMongoError:
        logger.exception("MongoDB insert failed; cleaning up B2 object %s", key)
        try:
            b2.delete_object(key)
        except B2Error:
            logger.exception("Could not clean up orphan B2 object %s", key)
        return _json_error("File was uploaded to storage but metadata could not be saved. Please retry.", 500)

    _cache_invalidate(PUBLIC_LIST_CACHE_KEY)
    doc["_id"] = result.inserted_id
    return jsonify({"success": True, "pdf": _serialize_pdf(doc)}), 201


@app.route("/admin/api/pdfs", methods=["GET"])
@admin_required
def api_list_pdfs_admin(user):
    """Admin-only full list with uploader names."""
    _purge_expired()
    try:
        docs = list(pdfs_col.find().sort("uploaded_at", -1))
        names = _collect_uploader_names(docs)
        items = [_serialize_pdf(d, with_uploader=True, uploader_names=names) for d in docs]
    except PyMongoError:
        logger.exception("Failed to list PDFs")
        return _json_error("Could not read the database. Is MongoDB running?", 500)
    return jsonify({"success": True, "pdfs": items})


@app.route("/admin/api/pdfs/<pdf_id>/replace", methods=["POST"])
@admin_required
@csrf_protected
def api_replace_pdf(user, pdf_id):
    doc = _find_pdf(pdf_id)
    if doc is None:
        return _json_error("PDF not found in the database.", 404)

    try:
        stream, original, size = _get_validated_pdf()
    except ValueError as exc:
        return _json_error(str(exc), 400)

    old_key = doc.get("b2_key")
    new_key = _new_object_key()

    # 1) Upload the NEW pdf first. The old file stays untouched if this fails.
    try:
        b2.upload_pdf(stream, new_key)
    except B2Error as exc:
        logger.error("Replace upload failed for %s: %s", pdf_id, exc)
        return _json_error(f"Uploading the new PDF failed. The old file was kept. {exc.message}", exc.status_code)

    # 2) Update metadata only after a successful upload.
    try:
        pdfs_col.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "filename": original,
                "b2_key": new_key,
                "size": size,
                "content_type": "application/pdf",
                "uploaded_at": datetime.now(timezone.utc),
                "expires_at": _expires_at(),
                "uploaded_by": user["_id"],
            }},
        )
    except PyMongoError:
        logger.exception("Replace metadata update failed; rolling back new object %s", new_key)
        try:
            b2.delete_object(new_key)
        except B2Error:
            logger.exception("Could not roll back new B2 object %s", new_key)
        return _json_error("Metadata update failed. The old file was kept.", 500)

    # 3) Best-effort cleanup of the old object. Never breaks the new file.
    if old_key and old_key != new_key:
        try:
            b2.delete_object(old_key)
            logger.info("Removed old B2 object %s after replace", old_key)
        except B2Error as exc:
            logger.warning("Could not remove old B2 object %s after replace: %s", old_key, exc)

    _cache_invalidate(PUBLIC_LIST_CACHE_KEY)
    updated = _find_pdf(pdf_id)
    return jsonify({"success": True, "pdf": _serialize_pdf(updated, with_uploader=True)})


def _b2_download_response(doc, as_attachment=True):
    """B2 se bytes le kar PDF stream karta hai — URL apne domain pe rehta hai, suspicious backblaze link nahi."""
    try:
        data = b2.get_object_bytes(doc["b2_key"])
    except B2Error as exc:
        logger.error("Could not fetch %s from B2: %s", doc["b2_key"], exc)
        return _json_error(exc.message, exc.status_code)
    fname = (doc.get("filename") or "download.pdf").replace('"', "")
    safe = fname.encode("ascii", "ignore").decode("ascii").strip() or "download.pdf"
    return send_file(io.BytesIO(data), mimetype="application/pdf",
                     download_name=safe, as_attachment=as_attachment, max_age=0)


@app.route("/api/pdfs/<pdf_id>/share", methods=["GET"])
@login_required
def api_share_pdf(user, pdf_id):
    """Chota share link banata hai (10 min valid) jo isi app ke domain ka hota hai."""
    doc = _find_pdf(pdf_id)
    if doc is None:
        return _json_error("PDF not found in the database.", 404)
    now = datetime.now(timezone.utc)
    exp = now + timedelta(seconds=Config.SHARE_LINK_EXPIRY)
    token = doc.get("share_token") or secrets.token_urlsafe(4)
    pdfs_col.update_one(
        {"_id": doc["_id"]},
        {"$set": {"share_token": token, "share_exp": exp}},
    )
    url = f"{request.host_url.rstrip('/')}/s/{token}"
    return jsonify({
        "success": True,
        "url": url,
        "expires_in": Config.SHARE_LINK_EXPIRY,
        "filename": doc.get("filename"),
    })


@app.route("/s/<token>", methods=["GET"])
def api_share_stream(token):
    """Share link hit karne pe direct PDF milti hai — login ki zaroorat nahi (token 10 min valid)."""
    doc = pdfs_col.find_one({"share_token": (token or "").strip()})
    if doc is None:
        return _json_error("Link invalid hai ya toot gaya.", 404)
    exp = doc.get("share_exp")
    if exp is not None and exp.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        return _json_error("Share link expire ho gaya hai. Dobara share karo.", 410)
    return _b2_download_response(doc)


@app.route("/api/pdfs/<pdf_id>/view", methods=["GET"])
@login_required
def api_view_pdf(user, pdf_id):
    """PDF browser me direct inline kholta hai — download nahi hoti (koi save nahi dikhta)."""
    doc = _find_pdf(pdf_id)
    if doc is None:
        return _json_error("PDF not found in the database.", 404)
    return _b2_download_response(doc, as_attachment=False)


@app.route("/api/pdfs/<pdf_id>/download", methods=["GET"])
@login_required
def api_download_pdf(user, pdf_id):
    """Login ke baad direct download — isi app ke through stream hota hai (apna domain)."""
    doc = _find_pdf(pdf_id)
    if doc is None:
        return _json_error("PDF not found in the database.", 404)
    return _b2_download_response(doc)


@app.route("/api/pdfs/<pdf_id>", methods=["DELETE"])
@login_required
@csrf_protected
def api_delete_pdf_owner(user, pdf_id):
    """Logged-in user apni PDF delete kar sakta hai; admin kisi bhi ki."""
    doc = _find_pdf(pdf_id)
    if doc is None:
        return _json_error("PDF not found in the database.", 404)

    is_admin = user.get("role") == "admin"
    is_owner = bool(doc.get("uploaded_by")) and str(doc.get("uploaded_by")) == str(user["_id"])
    if not (is_admin or is_owner):
        return _json_error("Sirf admin ya is PDF ka uploader hi ise delete kar sakta hai.", 403)

    key = doc.get("b2_key")
    try:
        b2.delete_object(key)
    except B2Error as exc:
        logger.error("B2 delete failed for %s: %s", pdf_id, exc)
        return _json_error(exc.message, exc.status_code)

    try:
        pdfs_col.delete_one({"_id": doc["_id"]})
    except PyMongoError:
        logger.exception("MongoDB delete failed for %s", pdf_id)
        return _json_error("File removed from storage but metadata could not be removed. Contact the admin.", 500)

    _cache_invalidate(PUBLIC_LIST_CACHE_KEY)
    return jsonify({"success": True, "message": "PDF deleted successfully."})


@app.route("/admin/api/pdfs/<pdf_id>", methods=["DELETE"])
@admin_required
@csrf_protected
def api_delete_pdf(user, pdf_id):
    doc = _find_pdf(pdf_id)
    if doc is None:
        return _json_error("PDF not found in the database.", 404)

    key = doc.get("b2_key")
    try:
        removed = b2.delete_object(key)
    except B2Error as exc:
        logger.error("B2 delete failed for %s: %s", pdf_id, exc)
        return _json_error(exc.message, exc.status_code)

    try:
        pdfs_col.delete_one({"_id": doc["_id"]})
    except PyMongoError:
        logger.exception("MongoDB delete failed for %s", pdf_id)
        return _json_error("File removed from storage but metadata could not be removed. Contact the admin.", 500)

    _cache_invalidate(PUBLIC_LIST_CACHE_KEY)
    return jsonify({"success": True, "message": "PDF deleted successfully.", "removed_in_b2": removed})


@app.route("/admin/api/users", methods=["GET"])
@admin_required
def api_list_users(user):
    """Admin-only: sabhi accounts ki list."""
    try:
        docs = list(users_col.find().sort("created_at", -1))
        items = [
            {
                "_id": str(d["_id"]),
                "username": d.get("username"),
                "email": d.get("email"),
                "role": d.get("role", "user"),
                "created_at": d.get("created_at"),
            }
            for d in docs
        ]
    except PyMongoError:
        logger.exception("Failed to list users")
        return _json_error("Could not read the database.", 500)
    return jsonify({"success": True, "users": items})


@app.route("/admin/api/users", methods=["POST"])
@admin_required
@csrf_protected
def api_create_user(user):
    """Admin hi account bana sakta hai. Normal login se account nahi banta.
    Sirf User ID (username) zaroori hai; email/password optional."""
    import re

    username = (request.form.get("username") or "").strip()
    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""

    if not re.match(r"^[\w.\-]{3,30}$", username):
        return _json_error("User ID 3-30 characters (letters, numbers, dot, dash, underscore).", 400)
    if email and ("@" not in email or "." not in email.split("@")[-1]):
        return _json_error("Please enter a valid email address.", 400)

    if users_col.find_one({"username": username}):
        return _json_error("Ye User ID pehle se registered hai.", 409)
    if email and users_col.find_one({"email": email}):
        return _json_error("Ye email pehle se registered hai.", 409)

    try:
        result = users_col.insert_one(
            {
                "username": username,
                "email": email or None,
                "password_hash": generate_password_hash(password) if password else "",
                "role": "user",
                "created_at": datetime.now(timezone.utc),
            }
        )
    except DuplicateKeyError:
        return _json_error("Ye User ID pehle se registered hai.", 409)
    except PyMongoError:
        logger.exception("Failed to create user")
        return _json_error("Could not create the account.", 500)

    created = users_col.find_one({"_id": result.inserted_id})
    return jsonify({
        "success": True,
        "message": f"User ID '{created['username']}' created.",
        "user": {
            "_id": str(created["_id"]),
            "username": created["username"],
            "email": created["email"],
            "role": created.get("role", "user"),
            "created_at": created.get("created_at"),
        },
    }), 201


@app.route("/admin/api/users/<user_id>", methods=["DELETE"])
@admin_required
@csrf_protected
def api_delete_user(user, user_id):
    """Admin kisi account ko delete kar sakta hai. Khud ko nahi, aur last admin ko nahi."""
    if user_id == str(user["_id"]):
        return _json_error("Apna khud ka account delete nahi kar sakte.", 400)

    target = users_col.find_one({"_id": ObjectId(user_id)})
    if target is None:
        return _json_error("Account not found.", 404)

    if target.get("role") == "admin":
        admin_count = users_col.count_documents({"role": "admin"})
        if admin_count <= 1:
            return _json_error("Last admin account delete nahi kar sakte.", 400)

    try:
        users_col.delete_one({"_id": target["_id"]})
    except PyMongoError:
        logger.exception("Failed to delete user %s", user_id)
        return _json_error("Could not delete the account.", 500)

    return jsonify({"success": True, "message": f"Account '{target['username']}' deleted."})


# ---------------------------------------------------------------- Employees (admin)
_EMP_DEPARTMENTS = ("Ticket Booking", "Restaurant", "Tumble Dry")


def _emp_base_username(full_name):
    token = ((full_name or "").strip().split()[0]) if (full_name or "").strip() else ""
    base = re.sub(r"[^A-Za-z]", "", token).upper() or "EMP"
    return base


def _serialize_employee(d):
    emp = d.get("emp") or {}
    return {
        "_id": str(d["_id"]),
        "username": d.get("username"),
        "role": d.get("role", "user"),
        "emp": {
            "full_name": emp.get("full_name", ""),
            "age": emp.get("age", ""),
            "aadhar": emp.get("aadhar", ""),
            "work_exp": emp.get("work_exp", ""),
            "department": emp.get("department", ""),
            "joining_date": emp.get("joining_date", ""),
            "address": emp.get("address", ""),
            "photo": ("/admin/api/employees/%s/photo" % str(d["_id"])) if emp.get("photo_key") else "",
        },
        "created_at": d.get("created_at"),
    }


def _fmt_emp_date(dt_str):
    try:
        y, m, d = str(dt_str).split("-")
        if len(y) == 4:
            return f"{d}-{m}-{y}"
    except Exception:
        pass
    return str(dt_str or "-")


def _rounded_path(c, x, y, w, h, r):
    p = c.beginPath()
    if r <= 0:
        p.rect(x, y, w, h)
        return p
    k = 0.5523
    p.moveTo(x, y + r)
    p.curveTo(x, y + r * (1 - k), x + r * (1 - k), y, x + r, y)
    p.lineTo(x + w - r, y)
    p.curveTo(x + w - r * (1 - k), y, x + w, y + r * (1 - k), x + w, y + r)
    p.lineTo(x + w, y + h - r)
    p.curveTo(x + w, y + h - r * (1 - k), x + w - r * (1 - k), y + h, x + w - r, y + h)
    p.lineTo(x + r, y + h)
    p.curveTo(x + r * (1 - k), y + h, x, y + h - r * (1 - k), x, y + h - r)
    p.close()
    return p


def _emp_barcode(c, x, y, w, h, seed):
    v = 0
    for i, ch in enumerate(str(seed)):
        v = (v * 131 + ord(ch)) & 0x7FFFFFFF
    v = v or 1
    n = 46
    step = w / float(n)
    c.setFillColor(colors.HexColor("#0f172a"))
    for i in range(n):
        bit = (v >> (i % 32)) & 1
        thick = ((v >> ((i + 7) % 31)) & 1) == 1
        if bit:
            bw = step * (1.6 if thick else 0.85)
            c.rect(x + step * i, y, bw, h, stroke=0, fill=1)


def _build_employee_card_pdf(doc):
    from reportlab.lib.utils import ImageReader

    emp = doc.get("emp") or {}
    fname = str(emp.get("full_name") or "-")
    uname = str(doc.get("username") or "-")
    buf = io.BytesIO()
    W, H = A4[1], A4[0]
    CARD_W, CARD_H = 240 * mm, 124 * mm
    R = 6 * mm
    x0 = (W - CARD_W) / 2.0
    y0 = (H - CARD_H) / 2.0
    c = _canvas.Canvas(buf, pagesize=(W, H), title=f"Employee ID Card - {fname}")
    c.setTitle(f"Employee ID Card - {fname}")

    # card body + clip
    p = _rounded_path(c, x0, y0, CARD_W, CARD_H, R)
    c.saveState()
    c.clipPath(p, stroke=0, fill=0)
    c.setFillColor(colors.white)
    c.rect(x0, y0, CARD_W, CARD_H, stroke=0, fill=1)
    # top band (navy) + amber strip
    band_h = 28 * mm
    c.setFillColor(colors.HexColor("#1e3a8a"))
    c.rect(x0, y0 + CARD_H - band_h, CARD_W, band_h, stroke=0, fill=1)
    c.setFillColor(colors.HexColor("#f59e0b"))
    c.rect(x0, y0 + CARD_H - band_h - 2 * mm, CARD_W, 2 * mm, stroke=0, fill=1)
    c.restoreState()
    # border
    c.setStrokeColor(colors.HexColor("#1e3a8a"))
    c.setLineWidth(1.3)
    bb = _rounded_path(c, x0, y0, CARD_W, CARD_H, R)
    c.drawPath(bb, stroke=1, fill=0)

    # band text
    c.setFillColor(colors.white)
    c.setFont(_FONT_BOLD, 19)
    c.drawString(x0 + 14 * mm, y0 + CARD_H - 11.5 * mm, "NXTGen PRS")
    c.setFont(_FONT_NORMAL, 7.5)
    c.setFillColor(colors.HexColor("#c7d2fe"))
    c.drawString(x0 + 14 * mm, y0 + CARD_H - 17.5 * mm, "P R O G R E S S I V E   R A I L   S Y S T E M")
    c.setFillColor(colors.white)
    c.setFont(_FONT_BOLD, 12)
    c.drawRightString(x0 + CARD_W - 14 * mm, y0 + CARD_H - 11.5 * mm, "EMPLOYEE ID CARD")
    c.setFont(_FONT_NORMAL, 7)
    c.setFillColor(colors.HexColor("#c7d2fe"))
    c.drawRightString(x0 + CARD_W - 14 * mm, y0 + CARD_H - 17.5 * mm, "O F F I C I A L   I D E N T I T Y")

    band_bot = y0 + CARD_H - 30 * mm
    body_top = band_bot - 2 * mm

    # photo block
    px, pw = x0 + 14 * mm, 54 * mm
    ph = 62 * mm
    py = body_top - 2 * mm - ph
    c.setFillColor(colors.HexColor("#f1f5f9"))
    c.setStrokeColor(colors.HexColor("#cbd5e1"))
    c.setLineWidth(0.8)
    c.roundRect(px, py, pw, ph, 2.5 * mm, stroke=1, fill=1)
    photo_key = emp.get("photo_key")
    photo_ok = False
    if photo_key:
        try:
            pdata = b2.get_object_bytes(photo_key)
            ir = ImageReader(io.BytesIO(pdata))
            iw, ih = ir.getSize()
            if iw > 0 and ih > 0:
                s = min((pw - 3 * mm) / iw, (ph - 3 * mm) / ih)
                dw, dh = iw * s, ih * s
                c.saveState()
                c.roundRect(px + 1.4 * mm, py + 1.4 * mm, pw - 2.8 * mm, ph - 2.8 * mm, 1.8 * mm, stroke=0, fill=0)
                c.clipPath(_rounded_path(c, px + 1.4 * mm, py + 1.4 * mm, pw - 2.8 * mm, ph - 2.8 * mm, 1.8 * mm),
                           stroke=0, fill=0)
                c.drawImage(ir, px + (pw - dw) / 2.0, py + (ph - dh) / 2.0, dw, dh, preserveAspectRatio=True)
                c.restoreState()
                photo_ok = True
        except Exception:
            photo_ok = False
    if not photo_ok:
        c.setFont(_FONT_NORMAL, 9)
        c.setFillColor(colors.HexColor("#94a3b8"))
        c.drawCentredString(px + pw / 2.0, py + ph / 2.0 - 3, "PHOTO")

    # details
    dx1 = x0 + 80 * mm
    dx2 = x0 + 160 * mm
    c.setFillColor(colors.HexColor("#0f172a"))
    c.setFont(_FONT_BOLD, 15)
    c.drawString(dx1, body_top - 6 * mm, fname)
    dept = str(emp.get("department") or "-")
    sw = c.stringWidth(dept.upper(), _FONT_BOLD, 8)
    pill_w = sw + 8 * mm
    pill_h = 5.6 * mm
    c.setFillColor(colors.HexColor("#eff6ff"))
    pillp = _rounded_path(c, dx1, body_top - 13.6 * mm, pill_w, pill_h, 2.8 * mm)
    c.drawPath(pillp, stroke=0, fill=1)
    c.setFillColor(colors.HexColor("#2563eb"))
    c.setFont(_FONT_BOLD, 8)
    c.drawCentredString(dx1 + pill_w / 2.0, body_top - 13.6 * mm + 1.7 * mm, dept.upper())

    grid = [
        (("Employee ID", uname), ("Aadhar No.", str(emp.get("aadhar") or "-"))),
        (("Department", dept), ("Joining Date", _fmt_emp_date(emp.get("joining_date")))),
        (("Experience", str(emp.get("work_exp") or "-")), ("Age", str(emp.get("age") or "-"))),
    ]
    yy = body_top - 22 * mm
    for row in grid:
        for k, (lab, val) in enumerate(row):
            xx = dx1 if k == 0 else dx2
            c.setFillColor(colors.HexColor("#94a3b8"))
            c.setFont(_FONT_NORMAL, 6.5)
            c.drawString(xx, yy + 3.6 * mm, lab.upper())
            c.setFillColor(colors.HexColor("#0f172a"))
            c.setFont(_FONT_BOLD, 9.5)
            c.drawString(xx, yy, val)
        yy -= 9 * mm
    c.setFillColor(colors.HexColor("#94a3b8"))
    c.setFont(_FONT_NORMAL, 6.5)
    c.drawString(dx1, yy - 1 * mm, "VALID TILL: PERMANENT  \u2022  OFFICIAL USE ONLY")

    # footer
    c.setStrokeColor(colors.HexColor("#e2e8f0"))
    c.setLineWidth(0.8)
    c.line(x0 + 12 * mm, y0 + 14 * mm, x0 + CARD_W - 12 * mm, y0 + 14 * mm)
    # signature
    c.setFillColor(colors.HexColor("#64748b"))
    c.setFont(_FONT_NORMAL, 7)
    c.drawString(x0 + 14 * mm, y0 + 7.5 * mm, "Authorized Signature")
    c.setStrokeColor(colors.HexColor("#0f172a"))
    c.setLineWidth(1)
    c.line(x0 + 28 * mm, y0 + 10.5 * mm, x0 + 14 * mm, y0 + 9.5 * mm)
    c.line(x0 + 14 * mm, y0 + 9.5 * mm, x0 + 34 * mm, y0 + 8 * mm)
    c.line(x0 + 34 * mm, y0 + 8 * mm, x0 + 22 * mm, y0 + 7.5 * mm)
    # barcode
    _emp_barcode(c, x0 + CARD_W - 14 * mm - 46 * mm, y0 + 18 * mm, 46 * mm, 9 * mm, uname + (emp.get("aadhar") or ""))
    c.setFillColor(colors.HexColor("#64748b"))
    c.setFont(_FONT_NORMAL, 6.5)
    c.drawRightString(x0 + CARD_W - 14 * mm, y0 + 15 * mm, uname)
    c.setFillColor(colors.HexColor("#94a3b8"))
    c.setFont(_FONT_NORMAL, 7)
    c.drawCentredString(x0 + CARD_W / 2.0, y0 + 7 * mm, "NXTGen PRS  \u2022  www.nxtgen.example  \u2022  employee card")

    def _wrap(text, font, size, maxw):
        words = str(text).split()
        lines = []
        cur = ""
        for w in words:
            trial = (cur + " " + w).strip()
            if c.stringWidth(trial, font, size) <= maxw:
                cur = trial
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        return lines or [""]

    # ---- back side: full address ----
    addr = str(emp.get("address") or "-")
    if not addr.strip() or addr == "-":
        addr = "-"
    c.showPage()
    bp = _rounded_path(c, x0, y0, CARD_W, CARD_H, R)
    c.saveState()
    c.clipPath(bp, stroke=0, fill=0)
    c.setFillColor(colors.white)
    c.rect(x0, y0, CARD_W, CARD_H, stroke=0, fill=1)
    c.setFillColor(colors.HexColor("#1e3a8a"))
    c.rect(x0, y0 + CARD_H - band_h, CARD_W, band_h, stroke=0, fill=1)
    c.setFillColor(colors.HexColor("#f59e0b"))
    c.rect(x0, y0 + CARD_H - band_h - 2 * mm, CARD_W, 2 * mm, stroke=0, fill=1)
    c.restoreState()
    c.setStrokeColor(colors.HexColor("#1e3a8a"))
    c.setLineWidth(1.3)
    c.drawPath(_rounded_path(c, x0, y0, CARD_W, CARD_H, R), stroke=1, fill=0)
    c.setFillColor(colors.white)
    c.setFont(_FONT_BOLD, 19)
    c.drawString(x0 + 14 * mm, y0 + CARD_H - 11.5 * mm, "NXTGen PRS")
    c.setFont(_FONT_NORMAL, 7.5)
    c.setFillColor(colors.HexColor("#c7d2fe"))
    c.drawString(x0 + 14 * mm, y0 + CARD_H - 17.5 * mm, "P R O G R E S S I V E   R A I L   S Y S T E M")
    c.setFillColor(colors.white)
    c.setFont(_FONT_BOLD, 12)
    c.drawRightString(x0 + CARD_W - 14 * mm, y0 + CARD_H - 11.5 * mm, "EMPLOYEE ID CARD")
    c.setFont(_FONT_NORMAL, 7)
    c.setFillColor(colors.HexColor("#c7d2fe"))
    c.drawRightString(x0 + CARD_W - 14 * mm, y0 + CARD_H - 17.5 * mm, "O F F I C I A L   I D E N T I T Y")

    ax = x0 + 14 * mm
    ay = y0 + CARD_H - 36 * mm
    aw = CARD_W - 28 * mm
    c.setFillColor(colors.HexColor("#64748b"))
    c.setFont(_FONT_NORMAL, 7.5)
    c.drawString(ax, ay, "PERMANENT ADDRESS")
    box_top = ay - 3 * mm
    box_h = 56 * mm
    c.setFillColor(colors.HexColor("#f8fafc"))
    c.setStrokeColor(colors.HexColor("#cbd5e1"))
    c.setLineWidth(0.8)
    c.roundRect(ax, box_top - box_h, aw, box_h, 3 * mm, stroke=1, fill=1)
    lines = _wrap(addr, _FONT_BOLD, 13, aw - 18 * mm)
    if addr == "-":
        lines = ["-"]
    c.setFillColor(colors.HexColor("#0f172a"))
    c.setFont(_FONT_BOLD, 13)
    ly = box_top - 10 * mm
    for line in lines:
        c.drawString(ax + 9 * mm, ly, line)
        ly -= 8 * mm
    c.setFillColor(colors.HexColor("#94a3b8"))
    c.setFont(_FONT_NORMAL, 6.5)
    c.drawString(ax, box_top - box_h - 5 * mm, "KEEP THIS CARD SAFE  \u2022  REPORT LOSS IMMEDIATELY TO ADMIN")
    _emp_barcode(c, x0 + CARD_W - 14 * mm - 46 * mm, y0 + 18 * mm, 46 * mm, 9 * mm,
                 uname + (emp.get("aadhar") or "") + addr)
    c.setFillColor(colors.HexColor("#64748b"))
    c.setFont(_FONT_NORMAL, 6.5)
    c.drawRightString(x0 + CARD_W - 14 * mm, y0 + 15 * mm, uname)
    c.setFillColor(colors.HexColor("#94a3b8"))
    c.setFont(_FONT_NORMAL, 6.5)
    c.drawCentredString(x0 + CARD_W / 2.0, y0 + 7 * mm,
                        "This card remains the property of NXTGen Group.")
    c.showPage()
    c.save()
    buf.seek(0)
    return buf


@app.route("/admin/api/employees", methods=["GET"])
@admin_required
def api_list_employees(user):
    """Admin-only: sabhi employees ki list (emp profile wale accounts)."""
    try:
        docs = list(users_col.find({"emp": {"$exists": True}}).sort("created_at", -1))
    except PyMongoError:
        logger.exception("Failed to list employees")
        return _json_error("Could not read the database.", 500)
    return jsonify({"success": True, "employees": [_serialize_employee(d) for d in docs]})


@app.route("/admin/api/employees", methods=["POST"])
@admin_required
@csrf_protected
def api_create_employee(user):
    """Admin employee banata hai: full profile + login ID (NAME+Age) + password."""
    form = request.form
    full_name = (form.get("full_name") or "").strip()
    age = (form.get("age") or "").strip()
    aadhar = re.sub(r"\D", "", form.get("aadhar") or "")
    work_exp = (form.get("work_exp") or "").strip()
    department = (form.get("department") or "").strip()
    joining_date = (form.get("joining_date") or "").strip()
    address = (form.get("address") or "").strip()
    password = form.get("password") or ""
    if len(full_name) < 2 or not age.isdigit() or len(aadhar) != 12:
        return _json_error("Full Name, Age aur 12-digit Aadhar No. dein.", 400)
    if len(address) < 5:
        return _json_error("Address daalein (kam se kam 5 letters).", 400)
    if department not in _EMP_DEPARTMENTS:
        return _json_error("Department galat hai (Ticket Booking/Restaurant/Tumble Dry).", 400)
    if len(password) < 4:
        return _json_error("Password kam se kam 4 characters ka rakhein.", 400)
    if len(joining_date) < 8:
        return _json_error("Joining Date chahiye (YYYY-MM-DD).", 400)

    base = _emp_base_username(full_name)
    uname = f"{base}{age}"
    i = 2
    while users_col.find_one({"username": uname}):
        uname = f"{base}{age}{i}"
        i += 1

    emp_doc = {
        "full_name": full_name,
        "age": age,
        "aadhar": aadhar,
        "work_exp": work_exp,
        "department": department,
        "joining_date": joining_date,
        "address": address,
        "photo_key": None,
        "photo_ct": None,
    }
    photo_data = b""
    photo_key = ""
    photo_ct = ""
    file = request.files.get("photo")
    if file is not None and file.filename:
        fname98 = (file.filename or "").lower()
        ext = fname98.rsplit(".", 1)[-1] if "." in fname98 else ""
        photo_ct = _CHAT_IMAGE_TYPES.get(ext)
        if photo_ct is None:
            return _json_error("Photo sirf PNG, JPG, GIF, WEBP ho sakti hai.", 400)
        photo_data = file.read()
        if not photo_data:
            return _json_error("Photo khali hai.", 400)
        if len(photo_data) > 5 * 1024 * 1024:
            return _json_error("Photo 5MB se bada hai.", 400)

    oid = ObjectId()
    doc = {
        "_id": oid,
        "username": uname,
        "email": None,
        "password_hash": generate_password_hash(password),
        "role": "user",
        "emp": emp_doc,
        "created_at": datetime.now(timezone.utc),
    }
    if photo_data:
        key = f"emp/{oid}{('.' + ext) if photo_ct else ''}"
        doc["emp"]["photo_key"] = key
        doc["emp"]["photo_ct"] = photo_ct
        photo_key, photo_ct2 = key, photo_ct
    try:
        users_col.insert_one(doc)
    except DuplicateKeyError:
        logger.exception("Employee username collision: %s", uname)
        return _json_error("Ye Employee ID pehle se hai.", 409)
    except PyMongoError:
        logger.exception("Could not create employee")
        return _json_error("Employee create nahi hua.", 500)
    if photo_data:
        try:
            b2.upload_bytes(photo_data, photo_key, photo_ct2)
        except B2Error as exc:
            logger.error("Could not upload employee photo: %s", exc)
            try:
                users_col.delete_one({"_id": oid})
            except PyMongoError:
                pass
            return _json_error("Photo upload nahi hui.", exc.status_code)
    created = users_col.find_one({"_id": oid})
    return jsonify({
        "success": True,
        "message": f"Employee '{uname}' ({full_name}) ban gaya.",
        "employee": _serialize_employee(created),
    }), 201


@app.route("/admin/api/employees/<eid>/password", methods=["POST"])
@admin_required
@csrf_protected
def api_employee_password(user, eid):
    """Admin kabhi bhi employee ka password change kar sakta hai."""
    try:
        oid = ObjectId(eid)
    except (InvalidId, TypeError):
        return _json_error("Invalid id.", 400)
    target = users_col.find_one({"_id": oid})
    if target is None or not target.get("emp"):
        return _json_error("Employee nahi mila.", 404)
    data = request.get_json(silent=True) or {}
    new_pw = (data.get("password") or "").strip()
    if len(new_pw) < 4:
        return _json_error("Password kam se kam 4 characters ka ho.", 400)
    try:
        users_col.update_one({"_id": oid}, {"$set": {"password_hash": generate_password_hash(new_pw)}})
    except PyMongoError:
        logger.exception("Could not update employee password")
        return _json_error("Password update nahi hua.", 500)
    return jsonify({"success": True, "message": f"{target['username']} ka password change ho gaya."})


@app.route("/admin/api/employees/<eid>/photo", methods=["GET"])
@admin_required
def api_employee_photo(user, eid):
    try:
        oid = ObjectId(eid)
    except (InvalidId, TypeError):
        return _json_error("Invalid id.", 400)
    target = users_col.find_one({"_id": oid})
    if target is None or not target.get("emp"):
        return _json_error("Employee nahi mila.", 404)
    key = (target.get("emp") or {}).get("photo_key")
    if not key:
        return _json_error("Photo nahi hai.", 404)
    try:
        data = b2.get_object_bytes(key)
    except B2Error as exc:
        logger.error("Could not fetch employee photo %s: %s", key, exc)
        return _json_error(exc.message, exc.status_code)
    return send_file(io.BytesIO(data), mimetype=(target.get("emp") or {}).get("photo_ct", "image/jpeg"),
                     download_name="employee_photo", max_age=3600)


@app.route("/admin/api/employees/<eid>/card", methods=["GET"])
@admin_required
def api_employee_card(user, eid):
    try:
        oid = ObjectId(eid)
    except (InvalidId, TypeError):
        return _json_error("Invalid id.", 400)
    target = users_col.find_one({"_id": oid})
    if target is None or not target.get("emp"):
        return _json_error("Employee nahi mila.", 404)
    try:
        buf = _build_employee_card_pdf(target)
    except Exception:
        logger.exception("Employee card PDF failed")
        return _json_error("Card ban nahi paya.", 500)
    fname = f"EmpCard-{target.get('username', 'EMP')}.pdf"
    return send_file(buf, mimetype="application/pdf", download_name=fname, as_attachment=True, max_age=0)


# ---------------------------------------------------------------- Tickets / Fresh IDs (killer.py port)
_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
STATIONS = []
TRAINS = []


def _load_stations():
    path = os.path.join(_DATA_DIR, "stations.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = []
        for item in data:
            if isinstance(item, str):
                out.append(item.upper())
            elif isinstance(item, dict) and item.get("name") and item.get("code"):
                out.append(f"{item['name'].upper()} - {item['code'].upper()}")
        return out
    except Exception:
        logger.exception("Could not load stations.json")
        return []


def _load_trains():
    path = os.path.join(_DATA_DIR, "trainlist_cache.txt")
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
        out = []
        for line in txt.splitlines():
            line = line.strip()
            if not line or "-" not in line:
                continue
            num, name = line.split("-", 1)
            num = num.strip()
            name = name.strip()
            if num and name:
                out.append(f"{num} - {name}")
        return out
    except Exception:
        logger.exception("Could not load trainlist_cache.txt")
        return []


def _ensure_data_loaded():
    """Stations/trains lazy-load — cold start par disk read avoid karta hai."""
    global STATIONS, TRAINS
    if STATIONS or TRAINS:
        return
    STATIONS = _load_stations()
    TRAINS = _load_trains()
    logger.info("Loaded %d stations and %d trains", len(STATIONS), len(TRAINS))


def _load_payment_modes():
    path = os.path.join(_DATA_DIR, "payment_modes.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [str(x) for x in data if str(x).strip()]
    except Exception:
        return ["UPI_ID_Manual", "IRCTC_iPay_SCAN", "PhonePe_QR"]


PAYMENT_MODES = _load_payment_modes()


def _serialize_ticket(doc):
    return {
        "id": str(doc["_id"]),
        "t_name": doc.get("t_name", ""),
        "src": doc.get("src", ""),
        "dst": doc.get("dst", ""),
        "train": doc.get("train", ""),
        "cls": doc.get("cls", ""),
        "alt_cls": doc.get("alt_cls", ""),
        "date": doc.get("date", ""),
        "boarding": doc.get("boarding", ""),
        "mobile": doc.get("mobile", ""),
        "alt_mobile": doc.get("alt_mobile", ""),
        "slot_id": doc.get("slot_id", ""),
        "pay": doc.get("pay", ""),
        "pay_mode": doc.get("pay_mode", ""),
        "total": doc.get("total", ""),
        "adv_amount": doc.get("adv_amount", ""),
        "desc": doc.get("desc", ""),
        "passengers": doc.get("passengers", []),
        "quota": doc.get("quota", "GN"),
        "train_type": doc.get("train_type", ""),
        "booked": bool(doc.get("booked", False)),
        "confirm_only": doc.get("confirm_only", True),
        "skip_food": doc.get("skip_food", False),
        "starred": bool(doc.get("starred", False)),
        "failed": bool(doc.get("failed", False)),
        "failed_date": doc.get("failed_date", ""),
        "refund_amount": doc.get("refund_amount", ""),
        "refund_mode": doc.get("refund_mode", ""),
        "refund_note": doc.get("refund_note", ""),
        "pt_limit": doc.get("pt_limit", "0"),
        "avail_info": doc.get("avail_info"),
        "username": doc.get("username", ""),
        "emp_name": doc.get("emp_name", doc.get("username", "")),
        "created_at": doc.get("created_at"),
    }


def _serialize_fresh_id(doc):
    return {
        "id": str(doc["_id"]),
        "user_id_value": doc.get("user_id_value", ""),
        "password": doc.get("password", ""),
        "owner": doc.get("owner", ""),
        "created_at": doc.get("created_at"),
    }


@app.route("/ticket/new")
@login_required
def new_ticket_page(user):
    return render_template("new_ticket.html", user=user, payment_modes=PAYMENT_MODES)


@app.route("/api/stations")
@login_required
def api_stations(user):
    q = (request.args.get("q") or "").strip().upper()
    if not q:
        return jsonify({"success": True, "items": []})
    _ensure_data_loaded()
    exact, code_starts, name_starts, others = [], [], [], []
    for stn in STATIONS:
        if q not in stn:
            continue
        parts = stn.split(" - ")
        code = parts[-1].strip() if len(parts) > 1 else ""
        name = parts[0].strip()
        if code == q:
            exact.append(stn)
        elif code.startswith(q):
            code_starts.append(stn)
        elif name.startswith(q):
            name_starts.append(stn)
        else:
            others.append(stn)
    items = (exact + code_starts + name_starts + others)[:8]
    return jsonify({"success": True, "items": items})


@app.route("/api/trains")
@login_required
def api_trains(user):
    q = (request.args.get("q") or "").strip().upper()
    if not q:
        return jsonify({"success": True, "items": []})
    _ensure_data_loaded()
    num_starts, name_starts, others = [], [], []
    for tr in TRAINS:
        up = tr.upper()
        if q not in up:
            continue
        parts = tr.split(" - ", 1)
        num = parts[0].strip()
        name = parts[1].strip() if len(parts) > 1 else ""
        if num.startswith(q):
            num_starts.append(tr)
        elif name.startswith(q):
            name_starts.append(tr)
        else:
            others.append(tr)
    items = (num_starts + name_starts + others)[:10]
    return jsonify({"success": True, "items": items})


_IR_HOME = "https://www.indianrail.gov.in/enquiry/StaticPages/StaticEnquiry.jsp?lang=en"
_IR_API_URL = "https://www.indianrail.gov.in/enquiry/CommonCaptcha"
_UACHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_IR_LOCK = threading.Lock()
_IR_LAST_CALL = 0.0
_IR_MIN_GAP = 0.25


def _ir_wait():
    """indianrail par burst se rate-limit na lag jaye, calls ke beech min gap."""
    global _IR_LAST_CALL
    now = time.time()
    with _IR_LOCK:
        wait = _IR_MIN_GAP - (now - _IR_LAST_CALL)
        if wait > 0:
            time.sleep(wait)
        _IR_LAST_CALL = time.time()

_CLS_RE1 = re.compile(r"(^|[|:,~])([123]A|2S|SL|CC|3E|FC)(?=[:|,|~])")
_CLS_RE2 = re.compile(r"(?<![A-Z])(1A|2A|3A|3E|SL|2S|CC|FC)(?=[:,\s|])")
_CLASS_SORT = ["1A", "2A", "3A", "CC", "FC", "SL", "2S", "3E"]


def _clean_erail_time(t):
    s = (t or "").strip()
    if "." in s:
        s = s.replace(".", ":")
    return s


def _find_classes_from_raw(row):
    found = []
    for m in _CLS_RE1.finditer(row or ""):
        c = m.group(2)
        if c not in found:
            found.append(c)
    for m in _CLS_RE2.finditer(row or ""):
        c = m.group(0)
        if c not in found:
            found.append(c)
    return sorted(found, key=lambda c: _CLASS_SORT.index(c) if c in _CLASS_SORT else 999)


def _guess_train_type(chunk):
    up = (chunk or "").upper().replace(" ", "_")
    for c in ("SUPERFAST", "MAIL_&_EXPRESS", "MAIL_EXPRESS", "HUMSAFAR", "ANTYODAYA",
              "RAJDHANI", "SHATABDI", "DURONTO", "JAN_SHATABDI", "SPECIAL",
              "PASSENGER", "ORDINARY"):
        if c in up:
            return c.replace("_", " ")
    return ""


def _runs_on_date(days_bits, iso_date):
    if not days_bits or len(days_bits) != 7 or not re.match(r"^[01]{7}$", days_bits):
        return True
    try:
        d = datetime.strptime(iso_date or "", "%Y-%m-%d")
    except Exception:
        return True
    return days_bits[d.weekday()] == "1"


def _map_train_type(raw):
    r = (raw or "").strip()
    up = r.upper()
    if up in ("EXP", "PASS", "DMU", "EMU"):
        return up
    low = r.lower()
    if "passenger" in low or "ordinary" in low or low in ("pass", "pas"):
        return "PASS"
    if "dmu" in low or "emu" in low or "memu" in low or low in ("mem", "loc"):
        return "DMU"
    return "EXP"


def _total_fare(obj, avl):
    for key in ("totalFare", "fare", "fareAmt", "fareAmount"):
        v = obj.get(key)
        if v not in (None, "", 0):
            return str(v)
    if avl:
        for key in ("totalFare", "fare", "fareAmt", "fareAmount"):
            v = avl[0].get(key)
            if v not in (None, "", 0):
                return str(v)
    return ""


def _status_for_date(avl, date_ddmmyyyy):
    p = date_ddmmyyyy.split("-")
    iso = f"{p[2]}-{p[1]}-{p[0]}" if len(p) == 3 else ""
    hit = next((d for d in avl if d.get("availablityDate") == iso), None)
    if hit is None:
        best = avl[0]
        try:
            target = datetime.strptime(iso, "%Y-%m-%d")
        except Exception:
            target = None
        if target is not None:
            best_diff = None
            for d in avl:
                try:
                    cd = datetime.strptime(str(d.get("availablityDate"))[:10], "%Y-%m-%d")
                except Exception:
                    continue
                diff = abs((cd - target).days)
                if best_diff is None or diff < best_diff:
                    best_diff = diff
                    best = d
        hit = best
    return (hit.get("availablityStatus") or "").strip()


@app.route("/api/train-search")
@login_required
def api_train_search(user):
    src = (request.args.get("from") or "").strip().upper()
    dst = (request.args.get("to") or "").strip().upper()
    date = (request.args.get("date") or "").strip()
    src = src.split(" - ")[-1].strip() if " - " in src else src
    dst = dst.split(" - ")[-1].strip() if " - " in dst else dst
    if not src or not dst:
        return jsonify({"success": False, "error": "From aur To dono chahiye."}), 400

    url = (
        "https://erail.in/rail/getTrains.aspx?"
        f"Station_From={urllib.parse.quote(src)}&Station_To={urllib.parse.quote(dst)}"
        "&DataSource=0&Language=0&Cache=true"
    )
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _UACHROME,
                "Accept": "*/*",
                "Referer": f"https://erail.in/trains-between-stations/{src}/{dst}",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        logger.exception("Train search network error")
        return jsonify({"success": False, "error": "Train list nahi mili (network issue)."}), 502

    trains = []
    for rec in text.split("^")[1:]:
        row = rec.strip()
        if not row:
            continue
        fields = row.split("~")
        if len(fields) < 13:
            continue
        try:
            num = fields[0].strip()
            if not num.isdigit():
                continue
            days = fields[13].strip() if len(fields) > 13 and re.match(r"^[01]{7}$", fields[13].strip()) else ""
            if not _runs_on_date(days, date):
                continue
            trains.append({
                "num": num,
                "name": fields[1].strip(),
                "from": fields[7].strip(),
                "to": fields[9].strip(),
                "depart": _clean_erail_time(fields[10]),
                "arrive": _clean_erail_time(fields[11]),
                "duration": fields[12].strip(),
                "days": days,
                "classes": _find_classes_from_raw(row),
                "type": _guess_train_type(row) or "EXP",
            })
        except Exception:
            continue
    return jsonify({"success": True, "trains": trains})


def _fetch_erail_availability(train_no, frm, to, cls, quota, date_iso):
    """erail se availability + fare (killer.py jaisa, bina API key). Returns (status, fare)."""
    try:
        cookies = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cookies)
        )
        opener.addheaders = [
            ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"),
            ("Accept", "application/json"),
        ]
        try:
            opener.open("https://erail.in/", timeout=25)  # Increased timeout
        except Exception:
            pass

        p = (date_iso or "").split("-")
        if len(p) != 3:
            return ("", "")
        lab = f"{int(p[2])}-{int(p[1])}"
        key = f"{train_no}_{frm}_{to}_{cls}_{quota}_{lab}"
        data = "~".join([key, key + "_f"])
        body = json.dumps({"Action": "FETCH_SEAT_AVAILABILITY", "Data": data}).encode("utf-8")
        req = urllib.request.Request(
            "https://s.erail.in/getvalue",
            data=body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "Origin": "https://erail.in",
                "Referer": "https://erail.in/",
            },
        )
        with opener.open(req, timeout=45) as resp:  # Increased to 45s for Vercel
            obj = json.loads(resp.read().decode("utf-8", "ignore"))
        ds = (obj.get("data") or obj.get("Data") or "").strip()
        if not ds:
            return ("", "")
        status = ""
        fare = ""
        for seg in ds.split("~"):
            sub = seg.split("^")
            if len(sub) < 2 or not sub[0]:
                continue
            if sub[0] == key:
                status = sub[1] if len(sub) >= 2 and sub[1] else ""
            elif sub[0] == key + "_f":
                raw = sub[1]
                fare = raw.split("_")[0] if raw else ""
        if status and not fare:
            try:
                body2 = json.dumps({"Action": "FETCH_SEAT_AVAILABILITY", "Data": key + "_f"}).encode("utf-8")
                req2 = urllib.request.Request(
                    "https://s.erail.in/getvalue",
                    data=body2,
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "Accept": "application/json",
                        "Origin": "https://erail.in",
                        "Referer": "https://erail.in/",
                    },
                )
                with opener.open(req2, timeout=45) as resp2:  # Increased to 45s for Vercel
                    obj2 = json.loads(resp2.read().decode("utf-8", "ignore"))
                ds2 = (obj2.get("data") or obj2.get("Data") or "").strip()
                for seg2 in ds2.split("~"):
                    sub2 = seg2.split("^")
                    if len(sub2) >= 2 and sub2[0] == key + "_f":
                        raw2 = sub2[1]
                        f2 = raw2.split("_")[0] if raw2 else ""
                        if f2:
                            fare = f2
                            break
            except Exception:
                pass
        return (status, fare)
    except Exception:
        return ("", "")


_IR_FEED_CACHE = None
_IR_FEED_TS = 0
_IR_FEED_TTL = 6 * 3600
# Tesseract path - Vercel pe "tesseract" command use karo (system-installed)
# Localhost pe Windows path
_IR_TESSERACT = os.environ.get("TESSERACT_CMD") or (
    "tesseract" if os.environ.get("VERCEL") else
    r"C:\Users\ASHISH KUMAR\OneDrive\Desktop\KILLER SUCCESS\Tesseract-OCR\tesseract.exe"
)


def _ir_feed_maps(timeout=15):
    """IndianRail ke FetchAutoComplete/FetchTrainData feeds se code/train -> "FULL - CODE" maps (cached 6h)."""
    global _IR_FEED_CACHE, _IR_FEED_TS
    import requests as _req
    now = time.time()
    if _IR_FEED_CACHE is not None and (now - _IR_FEED_TS) < _IR_FEED_TTL:
        return _IR_FEED_CACHE
    stn, trn = {}, {}
    try:
        s = _req.Session()
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json;charset=UTF-8",
        })
        for e in s.get("https://www.indianrail.gov.in/enquiry/FetchAutoComplete", timeout=timeout).json():
            if " - " in e:
                stn[e.rsplit(" - ", 1)[-1].strip().upper()] = e
        for t in s.get("https://www.indianrail.gov.in/enquiry/FetchTrainData", timeout=timeout).json():
            if " - " in t:
                trn[t.split(" - ", 1)[0].strip()] = t
        _IR_FEED_CACHE = (stn, trn)
        _IR_FEED_TS = time.time()
    except Exception:
        _IR_FEED_CACHE = _IR_FEED_CACHE or ({}, {})
    return _IR_FEED_CACHE


def _ir_station_full(code):
    code = (code or "").strip().upper()
    if not code:
        return code
    try:
        stn, _ = _ir_feed_maps()
        if code in stn:
            return stn[code]
    except Exception:
        pass
    return code


def _ir_train_full(num, name=""):
    num = (num or "").strip()
    name = (name or "").strip()
    try:
        _, trn = _ir_feed_maps()
        if num in trn:
            return trn[num]
    except Exception:
        pass
    if name:
        return f"{num} - {name.upper()}"
    return num


_IR_RAW_TEMPLATES = {
    "+": "000001100000000001100000000001100000000001100000000001100000111111111111111111111111000001100000000001100000000001100000000001100000000001100000",
    "-": "111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111",
    "0": "000111111000011111111110011100001110111000000111111000000111111000000111111000000111111000000111111000000111011100001110011111111110000111111000",
    "1": "001111100000111111100000111001100000000001100000000001100000000001100000000001100000000001100000000001100000000001100000111111111111111111111111",
    "2": "001111111000111111111100110000001111000000000111000000000111000000001111000000111100000001111000000111100000001111000000111111111111111111111111",
    "3": "011111111000111111111111100000000111000000000111000111111110000111111110000000001111000000000111000000000111100000001111111111111110011111111000",
    "4": "000001111100000001111100000011011100001111011100001110011100011110011100011100011100110000011100111111111111111111111111000000011100000000011100",
    "5": "111111111110111111111110111000000000111000000000111111111000111111111110100000001111000000000111000000000111100000001111111111111110011111111000",
    "6": "000011111000011111111110011100000110111000000000111111111000111111111110111100001111111000000111111000000111011100001111011111111110000111111000",
    "7": "111111111111111111111111000000001111000000001110000000001110000000011000000000011000000001110000000001110000000011100000000011100000000111100000",
    "8": "011111111110111111111111111000000111111000000111011111111110011111111110111100001111111000000111111000000111111100001111011111111110000111111000",
    "9": "000111111000011111111110111100001110111000000111111000000111111100001111011111111111000111111111000000000111011000001110011111111110000111110000",
}
_IR_TEMPLATE_BITS = {k: bytes(1 if c == '1' else 0 for c in v) for k, v in _IR_RAW_TEMPLATES.items()}


def _ir_captcha_components(g, thresh=128):
    W, H = g.size
    px = g.load()
    seen = [[False] * W for _ in range(H)]
    out = []
    dirs = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]
    for y in range(H):
        for x in range(W):
            if px[x, y] < thresh and not seen[y][x]:
                st = [(x, y)]
                seen[y][x] = True
                xs = []
                ys = []
                while st:
                    cx, cy = st.pop()
                    xs.append(cx)
                    ys.append(cy)
                    for dx, dy in dirs:
                        nx, ny = cx + dx, cy + dy
                        if 0 <= nx < W and 0 <= ny < H and not seen[ny][nx] and px[nx, ny] < thresh:
                            seen[ny][nx] = True
                            st.append((nx, ny))
                out.append((min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1))
    return sorted(out, key=lambda b: (b[0], b[1]))


def _ir_solve_captcha_pure(png):
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(png)).convert("RGBA")
    bg = Image.new("RGB", im.size, (255, 255, 255))
    bg.paste(im, mask=im.split()[3])
    g = bg.convert("L")
    cs = _ir_captcha_components(g)
    if len(cs) < 6:
        return ""
    expr = cs[:-4]
    op = [c for c in expr if c[3] != 12]
    if len(op) != 1:
        return ""
    idx = expr.index(op[0])
    if idx == 0 or idx == len(expr) - 1:
        return ""
    opch = "+" if op[0][2] == 10 and op[0][3] == 10 else "-"

    def cl(c):
        crop = g.crop((c[0], c[1], c[0] + c[2], c[1] + c[3])).resize((12, 12), Image.LANCZOS)
        pc = crop.load()
        b = bytes(1 if pc[x, y] < 128 else 0 for y in range(12) for x in range(12))
        best = None
        bb = -1
        for ch, t in _IR_TEMPLATE_BITS.items():
            sc = sum(1 for i in range(144) if b[i] == t[i])
            if sc > bb:
                best, bb = ch, sc
        return best

    o1 = "".join(cl(c) for c in expr[:idx])
    o2 = "".join(cl(c) for c in expr[idx + 1:])
    if not (o1.isdigit() and o2.isdigit()):
        return ""
    try:
        return str(eval(o1 + opch + o2))
    except Exception:
        return ""


_IR_CAPTCHA_SVC = (os.environ.get("CAPTCHA_SOLVE_URL") or "https://cloudman96.pythonanywhere.com/solve").strip()


def _ir_solve_captcha_remote(png):
    import io
    import base64
    import requests
    from PIL import Image
    im = Image.open(io.BytesIO(png)).convert("RGBA")
    bg = Image.new("RGB", im.size, (255, 255, 255))
    bg.paste(im, mask=im.split()[3])
    buf = io.BytesIO()
    bg.save(buf, format="PNG")
    payload = {"image": base64.b64encode(buf.getvalue()).decode("ascii")}
    try:
        r = requests.post(_IR_CAPTCHA_SVC, json=payload, timeout=8)
        if r.status_code == 200:
            j = r.json()
            if j.get("success") and j.get("answer") is not None:
                ans = str(j["answer"]).strip()
                if ans:
                    return ans
    except Exception:
        pass
    return ""


def _ir_solve_captcha(session):
    import io
    try:
        from PIL import Image
    except Exception:
        return ""
    try:
        _ir_wait()
        png = session.get(f"https://www.indianrail.gov.in/enquiry/captchaDraw.png?t={int(time.time() * 1000)}", timeout=20).content
    except Exception:
        return ""
    # 1) Local pure solver (fast, no third-party, Vercel par bhi chalta hai)
    try:
        ans = _ir_solve_captcha_pure(png)
        if ans:
            return ans
    except Exception:
        pass
    # 2) Remote solver — sirf tab jab pure fail ho (fallback)
    try:
        ans = _ir_solve_captcha_remote(png)
        if ans:
            return ans
    except Exception:
        pass
    try:
        import pytesseract
        import os as _os
        if not _os.path.exists(_IR_TESSERACT):
            return ""
        pytesseract.pytesseract.tesseract_cmd = _IR_TESSERACT
        im = Image.open(io.BytesIO(png)).convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[3])
        g = bg.convert("L").resize((im.width * 5, im.height * 5))
        from PIL import ImageOps
        g = ImageOps.autocontrast(g, cutoff=1)
        raw = pytesseract.image_to_string(
            g, config="--oem 3 --psm 7 -c tessedit_char_whitelist=0123456789+-="
        ).strip()
        expr = raw.split("=")[0]
        expr = expr.replace(" ", "").replace("\n", "")
        expr = "".join(c for c in expr if c in "0123456789+-")
        if not expr or not all(x in "+-" for x in expr if not x.isdigit()):
            return ""
        if expr.count("+") > 1 or expr.count("-") > 1:
            return ""
        return str(eval(expr))
    except Exception:
        return ""


def _ir_session():
    """requests session with legacy TLS allowed (indianrail.gov.in uses old TLS ciphers
    which newer OpenSSL (Vercel/serverless) rejects -> SSLV3_ALERT_HANDSHAKE_FAILURE)."""
    try:
        import requests
        from requests.adapters import HTTPAdapter
        try:
            from urllib3.util.ssl_ import create_urllib3_context
        except Exception:
            from urllib3.util import create_urllib3_context

        class _LegacyTLSAdapter(HTTPAdapter):
            def init_poolmanager(self, *args, **kwargs):
                try:
                    ctx = create_urllib3_context()
                    try:
                        import certifi
                        ctx.load_verify_locations(certifi.where())
                    except Exception:
                        try:
                            ctx.load_default_certs()
                        except Exception:
                            pass
                    try:
                        ctx.set_ciphers("DEFAULT@SECLEVEL=1")
                    except Exception:
                        pass
                    try:
                        ctx.options |= 0x4  # SSL_OP_LEGACY_SERVER_CONNECT
                    except Exception:
                        pass
                    kwargs["ssl_context"] = ctx
                except Exception:
                    pass
                return super().init_poolmanager(*args, **kwargs)

        s = requests.Session()
        s.mount("https://", _LegacyTLSAdapter())
        try:
            import urllib3
            urllib3.disable_warnings()
        except Exception:
            pass
        return s
    except Exception:
        import requests
        return requests.Session()


def fetch_indianrail_availability(train_no, frm, to, cls, quota, date_ddmmyyyy, train_type="EXP"):
    """Indian Rail (indianrail.gov.in) ek hi TBIS_CALL_FOR_FARE call me availability + fare. Returns (status, fare).

    Captcha solving with Tesseract - works on both localhost and Vercel.
    """
    import time as _time
    import requests
    try:
        s = _ir_session()
        s.headers.update({
            "User-Agent": _UACHROME,
            "Referer": _IR_HOME,
            "Accept-Language": "en-US,en;q=0.9",
        })
        r0 = s.get(_IR_HOME, timeout=10)
        if r0.status_code != 200:
            return ("HTTP %s" % r0.status_code, "")
    except Exception as e:
        return (str(e)[:180], "")

    last_em = ""
    tries = 5
    for attempt in range(1, tries + 1):
        ans = _ir_solve_captcha(s)
        if not ans:
            _time.sleep(0.15)
            continue
        try:
            ps = {
                "inputCaptcha": ans,
                "inputPage": "TBIS_CALL_FOR_FARE",
                "trainNo": str(train_no).strip(),
                "dt": date_ddmmyyyy,
                "sourceStation": frm,
                "destinationStation": to,
                "classc": cls,
                "quota": quota,
                "traintype": _map_train_type(train_type),
                "language": "en",
                "_": int(_time.time() * 1000),
            }
            _ir_wait()
            j = s.get(_IR_API_URL, params=ps, timeout=30).json()
        except Exception:
            if attempt < tries:
                _time.sleep(0.2)
            continue
        em = (j.get("errorMessage") or "").strip()
        avl = j.get("avlDayList") or []
        if avl:
            return (_status_for_date(avl, date_ddmmyyyy), _total_fare(j, avl))
        if em:
            last_em = em
            low = em.lower()
            if "captcha" in low or "session" in low:
                _time.sleep(0.15)
                continue
            if "invalid facnam" in low or "facnam" in low or "server id" in low or "temporary" in low:
                _time.sleep(1.5)
                continue
            return (em, "")
    return (last_em, "")


def _erail_train_route(train_no, frm, to):
    """erail list me se train ka exact board/alight code + type (frontend user-typed codes rakhne par bhi sahi leg milta hai)."""
    url = (
        "https://erail.in/rail/getTrains.aspx?"
        f"Station_From={urllib.parse.quote(frm)}&Station_To={urllib.parse.quote(to)}"
        "&DataSource=0&Language=0&Cache=true"
    )
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": _UACHROME,
                "Accept": "*/*",
                "Referer": f"https://erail.in/trains-between-stations/{frm}/{to}",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None
    for rec in text.split("^")[1:]:
        fields = rec.strip().split("~")
        if len(fields) < 13:
            continue
        if fields[0].strip() == str(train_no).strip():
            return (fields[7].strip(), fields[9].strip(), _guess_train_type(rec) or "EXP")
    return None


_AVAIL_CACHE = {}
_AVAIL_CACHE_MAX = 800
_AVAIL_CACHE_OK_TTL = 300
_AVAIL_CACHE_FAIL_TTL = 45


def _avail_cache_get(key):
    ent = _AVAIL_CACHE.get(key)
    if not ent:
        return None
    val, ts, ttl = ent
    if time.time() - ts > ttl:
        _AVAIL_CACHE.pop(key, None)
        return None
    return val


def _avail_cache_put(key, val, ttl):
    if len(_AVAIL_CACHE) >= _AVAIL_CACHE_MAX:
        _AVAIL_CACHE.clear()
    _AVAIL_CACHE[key] = (val, time.time(), ttl)


@app.route("/api/train-avail")
@login_required
def api_train_avail(user):
    train = (request.args.get("train") or "").strip()
    train_name = (request.args.get("name") or "").strip()
    frm = (request.args.get("from") or "").strip()
    to = (request.args.get("to") or "").strip()
    cls = (request.args.get("cls") or "SL").strip()
    quota = (request.args.get("quota") or "GN").strip()
    ttype = (request.args.get("type") or "EXP").strip()
    date = (request.args.get("date") or "").strip()
    frm = frm.split(" - ")[-1].strip() if " - " in frm else frm
    to = to.split(" - ")[-1].strip() if " - " in to else to
    if not train or not frm or not to:
        return jsonify({"success": False, "error": "Train, From aur To chahiye."}), 400

    if not date:
        date = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")

    cache_key = (train, frm, to, cls, quota, date)
    cached = _avail_cache_get(cache_key)
    if cached is not None:
        out = dict(cached)
        out["cached"] = True
        return jsonify(out)

    ir_err = ""
    er_err = ""

    date_ddmmyyyy = ""
    p = date.split("-")
    if len(p) == 3:
        try:
            date_ddmmyyyy = f"{int(p[2]):02d}-{int(p[1]):02d}-{p[0]}"
        except Exception:
            date_ddmmyyyy = ""

    def _try_erail():
        try:
            return _fetch_erail_availability(train, frm, to, cls, quota, date)
        except Exception as e:
            logger.warning("Erail FAILED: %s", str(e)[:200])
            return ("", "")

    def _try_ir():
        if not date_ddmmyyyy:
            return ("", "")
        try:
            return fetch_indianrail_availability(train, frm, to, cls, quota, date_ddmmyyyy, ttype)
        except Exception as e:
            logger.warning("IndianRail FAILED: %s", str(e)[:200])
            return (str(e)[:180], "")

    # 1) Primary — IndianRail (official availability + fare; pure captcha solver ~1s)
    status, fare = _try_ir()
    if status and fare:
        logger.info("✓ IndianRail SUCCESS: train=%s, status=%s, fare=%s", train, status, fare)
        out = {"success": True, "status": status, "fare": fare, "source": "indianrail"}
        _avail_cache_put(cache_key, out, _AVAIL_CACHE_OK_TTL)
        return jsonify(out)
    if status:
        ir_err = status

    # 2) Fallback — eRail (no captcha)
    er_status, er_fare = _try_erail()
    if er_status and er_fare:
        logger.info("✓ Erail SUCCESS: train=%s, status=%s, fare=%s", train, er_status, er_fare)
        out = {"success": True, "status": er_status, "fare": er_fare, "source": "erail"}
        _avail_cache_put(cache_key, out, _AVAIL_CACHE_OK_TTL)
        return jsonify(out)
    if er_status:
        er_err = er_status

    # 3) Last resort — station code galat ho sakta hai: erail se resolve karke retry
    route = _erail_train_route(train, frm, to)
    if route and (route[0] != frm or route[1] != to):
        frm, to, ttype = route
        er_status2, er_fare2 = _try_erail()
        if er_status2 and er_fare2:
            out = {"success": True, "status": er_status2, "fare": er_fare2, "source": "erail"}
            _avail_cache_put(cache_key, out, _AVAIL_CACHE_OK_TTL)
            return jsonify(out)
        status2, fare2 = _try_ir()
        if status2 and fare2:
            out = {"success": True, "status": status2, "fare": fare2, "source": "indianrail"}
            _avail_cache_put(cache_key, out, _AVAIL_CACHE_OK_TTL)
            return jsonify(out)
        er_err = er_status2 or er_err
        ir_err = status2 or ir_err

    exact = ir_err or er_err or "Not Available"
    logger.warning("✗ BOTH failed: train=%s | IR=%s | ER=%s", train, ir_err[:120], er_err[:120])
    out = {"success": False, "status": exact, "fare": "-", "error": exact, "source": "none"}
    _avail_cache_put(cache_key, out, _AVAIL_CACHE_FAIL_TTL)
    return jsonify(out)


@app.route("/api/tickets", methods=["GET"])
@login_required
def api_list_tickets(user):
    docs = tickets_col.find({"user_id": str(user["_id"])}).sort("created_at", -1)
    return jsonify({"success": True, "tickets": [_serialize_ticket(d) for d in docs]})


@app.route("/api/tickets", methods=["POST"])
@login_required
@csrf_protected
def api_create_ticket(user):
    data = request.get_json(silent=True) or request.form
    t_name = (data.get("t_name") or "").strip()
    train = (data.get("train") or "").strip()
    mobile = (data.get("mobile") or "").strip()
    if not t_name or not train:
        return jsonify({"success": False, "error": "Target Name aur Train No. daalna zaroori hai."}), 400
    if len(mobile) != 10 or not mobile.isdigit():
        return jsonify({"success": False, "error": "Mobile number 10 digits ka hona chahiye."}), 400

    passengers = data.get("passengers") or []
    if isinstance(passengers, str):
        try:
            passengers = json.loads(passengers)
        except Exception:
            passengers = []

    avail = data.get("avail")
    avail_info = None
    if isinstance(avail, dict):
        cleaned = {}
        for k in ("train", "cls", "quota", "fare", "status", "date"):
            if k in avail and avail[k] not in (None, ""):
                cleaned[k] = str(avail[k])[:200]
        if cleaned.get("fare") and cleaned.get("status"):
            avail_info = cleaned

    doc = {
        "user_id": str(user["_id"]),
        "username": user.get("username", ""),
        "emp_name": (user.get("emp") or {}).get("full_name") or user.get("username", ""),
        "t_name": t_name,
        "src": (data.get("src") or "").strip(),
        "dst": (data.get("dst") or "").strip(),
        "train": train,
        "cls": (data.get("cls") or "SL").strip(),
        "alt_cls": (data.get("alt_cls") or "").strip(),
        "date": (data.get("date") or "").strip(),
        "boarding": (data.get("boarding") or "").strip(),
        "mobile": mobile,
        "alt_mobile": (data.get("alt_mobile") or "").strip(),
        "slot_id": (data.get("slot_id") or "").strip(),
        "pay": (data.get("pay") or "").strip(),
        "pay_mode": (data.get("pay_mode") or "").strip(),
        "total": (data.get("total") or "").strip(),
        "adv_amount": (data.get("adv_amount") or "").strip(),
        "desc": (data.get("desc") or "").strip(),
        "passengers": passengers,
        "quota": (data.get("quota") or "GN").strip(),
        "train_type": (data.get("train_type") or "").strip(),
        "confirm_only": bool(data.get("confirm_only", True)),
        "skip_food": bool(data.get("skip_food", False)),
        "starred": bool(data.get("starred", False)),
        "pt_limit": str(data.get("pt_limit") or "0").strip(),
        "created_at": datetime.now(timezone.utc),
    }
    if avail_info:
        doc["avail_info"] = avail_info
    try:
        result = tickets_col.insert_one(doc)
    except PyMongoError:
        logger.exception("Could not save ticket")
        return jsonify({"success": False, "error": "Ticket save nahi ho saki."}), 500
    doc["_id"] = result.inserted_id
    return jsonify({"success": True, "message": f"Ticket '{t_name}' save ho gayi.", "ticket": _serialize_ticket(doc)}), 201


@app.route("/api/tickets/<ticket_id>", methods=["DELETE"])
@login_required
@csrf_protected
def api_delete_ticket(user, ticket_id):
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Invalid ticket id."}), 400
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return jsonify({"success": False, "error": "Ticket not found."}), 404
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return jsonify({"success": False, "error": "Is ticket ko delete karne ki permission nahi hai."}), 403
    try:
        tickets_col.delete_one({"_id": oid})
        due_payments_col.delete_many({"ticket_id": str(oid)})
    except PyMongoError:
        logger.exception("Could not delete ticket")
        return jsonify({"success": False, "error": "Ticket delete nahi ho saki."}), 500
    return jsonify({"success": True, "message": "Ticket deleted."})


@app.route("/api/tickets/<ticket_id>/booked", methods=["POST"])
@login_required
@csrf_protected
def api_toggle_booked(user, ticket_id):
    """Star/booked toggle — ticket book ho jaye to green star lagao."""
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Invalid ticket id."}), 400
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return jsonify({"success": False, "error": "Ticket not found."}), 404
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return jsonify({"success": False, "error": "Is ticket ko update karne ki permission nahi hai."}), 403
    booked = bool(request.get_json(silent=True) and request.get_json(silent=True).get("booked"))
    try:
        tickets_col.update_one({"_id": oid}, {"$set": {"booked": booked}})
    except PyMongoError:
        logger.exception("Could not update ticket")
        return jsonify({"success": False, "error": "Ticket update nahi ho saki."}), 500
    doc["booked"] = booked
    return jsonify({"success": True, "message": "Booked status update ho gayi.", "ticket": _serialize_ticket(doc)})


@app.route("/api/tickets/<ticket_id>", methods=["GET"])
@login_required
def api_get_ticket(user, ticket_id):
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Invalid ticket id."}), 400
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return jsonify({"success": False, "error": "Ticket not found."}), 404
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return jsonify({"success": False, "error": "Permission nahi hai."}), 403
    return jsonify({"success": True, "ticket": _serialize_ticket(doc)})


@app.route("/api/tickets/<ticket_id>", methods=["PUT"])
@login_required
@csrf_protected
def api_update_ticket(user, ticket_id):
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Invalid ticket id."}), 400
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return jsonify({"success": False, "error": "Ticket not found."}), 404
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return jsonify({"success": False, "error": "Is ticket ko update karne ki permission nahi hai."}), 403

    data = request.get_json(silent=True) or request.form
    t_name = (data.get("t_name") or "").strip()
    train = (data.get("train") or "").strip()
    mobile = (data.get("mobile") or "").strip()
    if not t_name or not train:
        return jsonify({"success": False, "error": "Target Name aur Train No. daalna zaroori hai."}), 400
    if len(mobile) != 10 or not mobile.isdigit():
        return jsonify({"success": False, "error": "Mobile number 10 digits ka hona chahiye."}), 400

    passengers = data.get("passengers") or []
    if isinstance(passengers, str):
        try:
            passengers = json.loads(passengers)
        except Exception:
            passengers = []

    avail = data.get("avail")
    avail_info = None
    if isinstance(avail, dict):
        cleaned = {}
        for k in ("train", "cls", "quota", "fare", "status", "date"):
            if k in avail and avail[k] not in (None, ""):
                cleaned[k] = str(avail[k])[:200]
        if cleaned.get("fare") and cleaned.get("status"):
            avail_info = cleaned

    updates = {
        "t_name": t_name,
        "src": (data.get("src") or "").strip(),
        "dst": (data.get("dst") or "").strip(),
        "train": train,
        "cls": (data.get("cls") or "SL").strip(),
        "alt_cls": (data.get("alt_cls") or "").strip(),
        "date": (data.get("date") or "").strip(),
        "boarding": (data.get("boarding") or "").strip(),
        "mobile": mobile,
        "alt_mobile": (data.get("alt_mobile") or "").strip(),
        "slot_id": (data.get("slot_id") or "").strip(),
        "pay": (data.get("pay") or "").strip(),
        "pay_mode": str(
            data["pay_mode"] if "pay_mode" in data else doc.get("pay_mode") or ""
        ).strip(),
        "total": (data.get("total") or "").strip(),
        "adv_amount": (data.get("adv_amount") or "").strip(),
        "desc": (data.get("desc") or "").strip(),
        "passengers": passengers,
        "quota": (data.get("quota") or "GN").strip(),
        "train_type": (data.get("train_type") or "").strip(),
        "confirm_only": bool(data.get("confirm_only", doc.get("confirm_only", True))),
        "skip_food": bool(data.get("skip_food", doc.get("skip_food", False))),
        "starred": bool(data.get("starred", doc.get("starred", False))),
        "pt_limit": str(data.get("pt_limit") or "0").strip(),
        "updated_at": datetime.now(timezone.utc),
    }
    if avail_info:
        updates["avail_info"] = avail_info
    else:
        updates["avail_info"] = None
    try:
        tickets_col.update_one({"_id": oid}, {"$set": updates})
    except PyMongoError:
        logger.exception("Could not update ticket")
        return jsonify({"success": False, "error": "Ticket update nahi ho saki."}), 500
    updated = tickets_col.find_one({"_id": oid})
    return jsonify({"success": True, "message": f"Ticket '{t_name}' update ho gayi.", "ticket": _serialize_ticket(updated)})


# ---------------------------------------------------------------- Orders PDF export
def _pdf_esc(text):
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _build_orders_pdf(docs, label=""):
    page_w, page_h = A4
    left_m = right_m = 2
    top_m = 15
    bottom_m = 2
    gap = 2
    grid_x = 3
    grid_y = 4
    col_w = (page_w - left_m - right_m - (grid_x - 1) * gap) / grid_x
    us_h = page_h - top_m - bottom_m
    card_h = (us_h - grid_y * 2) / grid_y - 6

    total_pax = sum(len((d.get("passengers") or [])) for d in docs)
    sub = f"Date: {label}" if label else "All Orders"

    hA = ParagraphStyle("cA", fontName=_FONT_BOLD, fontSize=9.5, leading=11.5,
                        textColor=colors.HexColor("#1e40af"))
    hB = ParagraphStyle("cB", fontName=_FONT_BOLD, fontSize=7, leading=8.4,
                        textColor=colors.HexColor("#0f172a"))
    cS = ParagraphStyle("cS", fontName=_FONT_NORMAL, fontSize=6.8, leading=8.2,
                        textColor=colors.HexColor("#334155"))
    pS = ParagraphStyle("cP", fontName=_FONT_NORMAL, fontSize=7, leading=8.4,
                        textColor=colors.HexColor("#0f172a"))
    fS = ParagraphStyle("cF", fontName=_FONT_ITALIC, fontSize=6.2, leading=7.6,
                        textColor=colors.HexColor("#64748b"))
    hDR = ParagraphStyle("hDR", fontName=_FONT_BOLD, fontSize=8.5, leading=10,
                         textColor=colors.white)
    paxHD = ParagraphStyle("pHD", fontName=_FONT_BOLD, fontSize=5.5, leading=7,
                           textColor=colors.HexColor("#1e3a8a"), alignment=1)
    paxNM = ParagraphStyle("pNM", fontName=_FONT_NORMAL, fontSize=7, leading=8.4,
                           textColor=colors.HexColor("#0f172a"))
    paxCE = ParagraphStyle("pCE", fontName=_FONT_NORMAL, fontSize=5.5, leading=7,
                           textColor=colors.HexColor("#334155"), alignment=1)

    def _jdate(dt_str):
        try:
            y, m, d = str(dt_str).split("-")
            if len(y) == 4:
                return f"{d}-{m}-{y}"
        except Exception:
            pass
        return str(dt_str)

    def _saved_time(created):
        if isinstance(created, datetime):
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            created = created.astimezone(timezone(timedelta(hours=5, minutes=30)))
            return created.strftime("%d-%m-%Y %H:%M")
        return "-"

    def _card(d, num):
        train = _pdf_esc(str(d.get("train") or "-").strip())
        cls = _pdf_esc(str(d.get("cls") or "-").strip())
        quota = _pdf_esc(str(d.get("quota") or "GN").strip())
        jd = _pdf_esc(_jdate(d.get("date")))
        mob = _pdf_esc(str(d.get("mobile") or "-"))
        ai = d.get("avail_info") or {}
        fare = _pdf_esc(str(ai.get("fare") or "-"))
        st = _pdf_esc(str(ai.get("status") or "-"))
        sv_t = _pdf_esc(_saved_time(d.get("created_at")))
        if ai.get("fare") or ai.get("status"):
            av_ok = st.strip().upper().startswith(("AVAILABLE", "RAC"))
            av_col = "#16a34a" if av_ok else "#dc2626"
            info = (f"Fare: <font color='#16a34a'><b>Rs.{fare}</b></font>"
                    f" &nbsp;\u2022&nbsp; Availability: <font color='{av_col}'><b>{st}</b></font>"
                    f" &nbsp;\u2022&nbsp; Saved: <font color='#64748b'>{sv_t}</font>")
        else:
            info = (f"Fare / Availability: <font color='#64748b'>not saved</font>"
                    f" &nbsp;\u2022&nbsp; Saved: <font color='#64748b'>{sv_t}</font>")

        booked_meta = []
        bu = str(d.get("emp_name") or d.get("username") or "").strip()
        pm = str(d.get("pay_mode") or "").strip()
        pay = str(d.get("pay") or "").strip()
        if pm:
            booked_meta.append(f"Payment: <font color='#0f766e'><b>{_pdf_esc(pm)}</b></font>")
        if bu:
            booked_meta.append(f"Order Receiver: <font color='#1d4ed8'><b>{_pdf_esc(bu)}</b></font>")
        try:
            t_v = int(str(d.get("total") or "0").replace(",", ""))
            a_v = int(str(d.get("adv_amount") or "0").replace(",", ""))
            if pay == "Advanced":
                due_raw = str(max(t_v - a_v, 0))
            elif not pay:
                due_raw = str(t_v)
            else:
                due_raw = ""
        except Exception:
            a_v = 0
            t_v = 0
            due_raw = ""
        if t_v > 0:
            booked_meta.append(f"Total: <font color='#0f172a'><b>Rs.{_pdf_esc(str(t_v))}</b></font>")
        if pay == "Advanced" and a_v > 0:
            booked_meta.append(f"Advance: <font color='#7c3aed'><b>Rs.{_pdf_esc(str(a_v))}</b></font>")
        if due_raw:
            due_col = "#dc2626" if int(due_raw) > 0 else "#16a34a"
            booked_meta.append(f"Due: <font color='{due_col}'><b>Rs.{_pdf_esc(due_raw)}</b></font>")
        booked_line = " &nbsp;\u2022&nbsp; ".join(booked_meta)
        desc = str(d.get("desc") or "").strip()

        pax = d.get("passengers") or []
        show_food = any(
            (str(p.get("food") or "").strip() not in ("", "No Food"))
            for p in pax
        )
        pax_hdr = [Paragraph("NAME", paxHD), Paragraph("AGE", paxHD),
                   Paragraph("SEX", paxHD), Paragraph("BERTH", paxHD)]
        if show_food:
            pax_hdr.append(Paragraph("FOOD", paxHD))
        pax_rows = [pax_hdr]
        for p in pax[:6]:
            row = [
                Paragraph(f"<b>{_pdf_esc(str(p.get('name') or '-'))}</b>", paxNM),
                Paragraph(_pdf_esc(str(p.get('age') or '-')), paxCE),
                Paragraph(_pdf_esc(str(p.get('gender') or '-')), paxCE),
                Paragraph(_pdf_esc(str(p.get('berth') or '-')), paxCE),
            ]
            if show_food:
                row.append(Paragraph(_pdf_esc(str(p.get('food') or '-')), paxCE))
            pax_rows.append(row)
        ncols = 5 if show_food else 4
        while len(pax_rows) < 7:
            pax_rows.append([""] * ncols)
        if show_food:
            food_w = 29
            pax_name_w = max(col_w - 18 - (16 + 15 + 22 + food_w), 62)
            pax_cols = [pax_name_w, 16, 15, 22, food_w]
        else:
            pax_name_w = max(col_w - 18 - (16 + 15 + 22), 66)
            pax_cols = [pax_name_w, 16, 15, 22]
        paxbox = Table(pax_rows,
                       colWidths=pax_cols)
        paxbox.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), _FONT_NORMAL),
            ("BOX", (0, 0), (-1, -1), 0.9, colors.HexColor("#1d4ed8")),
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f5f8ff")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#dbeafe")),
            ("LINEBELOW", (0, 0), (-1, 0), 0.9, colors.HexColor("#1d4ed8")),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("ROWHEIGHT", (1, 0), (-1, -1), 6.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("TOPPADDING", (0, 0), (-1, -1), 1),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ]))
        paxbox.hAlign = "LEFT"

        tname = str(d.get("t_name") or "").strip() or "TICKET"
        title_txt = tname.replace("-", " to ", 1)
        star_pre = "<font color='#fbbf24'>&#9733; </font>" if d.get("starred") else ""
        star_ch = "\u2605 " if d.get("starred") else ""
        cls_txt = str(d.get("cls") or "").strip()
        alt_cls = str(d.get("alt_cls") or "").strip()
        cls_w = (min(23.0, col_w - 12.0) + 6.0) if cls_txt else 0
        if alt_cls:
            cls_w += min(23.0, col_w - 12.0) + 6.0
        avail_w = col_w - 10
        name_avail = avail_w - _pdfmetrics.stringWidth(star_ch, _FONT_BOLD, 8.5) \
                     - _pdfmetrics.stringWidth(f"C-{num}  ", _FONT_BOLD, 8.5) \
                     - _pdfmetrics.stringWidth("...", _FONT_BOLD, 8.5) - cls_w
        if _pdfmetrics.stringWidth(title_txt, _FONT_BOLD, 8.5) > name_avail:
            short = title_txt
            while short and len(short) > 1 and _pdfmetrics.stringWidth(short + "...", _FONT_BOLD, 8.5) > name_avail + \
                    _pdfmetrics.stringWidth("...", _FONT_BOLD, 8.5):
                short = short[:-1]
            title_txt = short.rstrip() + "..." if short else "..."

        hdr_st = ParagraphStyle("hF", fontName=_FONT_BOLD, fontSize=8.5, leading=10.5,
                                textColor=colors.HexColor("#fbbf24"))
        cls_html = ""
        hdr_line1 = Paragraph(f"{star_pre}C-{num}&nbsp;&nbsp;{_pdf_esc(title_txt)}{cls_html}", hdr_st)
        mob_style = ParagraphStyle("hM", fontName=_FONT_NORMAL, fontSize=7, leading=8.5,
                                   textColor=colors.HexColor("#f1f5f9"))
        hdr_line2 = Paragraph(f"mob: {_pdf_esc(mob)}", mob_style)
        hdrbox = Table([[hdr_line1], [hdr_line2]], colWidths=[col_w])
        hdrbox.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 1),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ]))
        hdrbox.hAlign = "LEFT"

        hd_bg = colors.HexColor("#b45309") if d.get("starred") else colors.HexColor("#1d4ed8")

        rows = [
            [hdrbox],
            [Paragraph(f"T.No.: {train} &nbsp;|&nbsp; Class: <font color='#7c3aed'><b>{cls}</b></font>"
                       f" &nbsp;\u00b7&nbsp; Quota: {quota}"
                       f" &nbsp;|&nbsp; Journey: <font color='#1d4ed8'><b>{jd}</b></font>", hB)],
            [paxbox],
        ]
        if info:
            rows.append([Paragraph(info, cS)])
        if booked_line:
            rows.append([Paragraph(booked_line, cS)])
        if desc:
            rows.append([Paragraph(f"Desc: <font color='#64748b'>{_pdf_esc(desc)}</font>", fS)])
        def _mk_table(rws):
            tt = Table(rws, colWidths=[col_w])
            tt.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ffffff")),
                ("BACKGROUND", (0, 0), (-1, 0), hd_bg),
                ("LINEBELOW", (0, 0), (-1, 0), 1.4, colors.HexColor("#fbbf24")),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))
            tt.hAlign = "LEFT"
            return tt

        t = _mk_table(rows)
        t.hAlign = "LEFT"
        try:
            hdr_h = hdrbox.wrap(col_w, card_h)[1]
        except Exception:
            hdr_h = 23.0
        try:
            ch = t.wrap(col_w, 10 ** 9)[1]
        except Exception:
            ch = card_h
        try:
            row_h = list(t._rowHeights)
        except Exception:
            row_h = []
        for _pass in range(3):
            if ch >= card_h - 0.3:
                break
            slack = card_h - ch - 4.0
            if slack <= 0.5:
                break
            rows.append([Spacer(1, slack)])
            t = _mk_table(rows)
            try:
                ch = t.wrap(col_w, 10 ** 9)[1]
            except Exception:
                ch = card_h
                break
        return t, cls_txt, hdr_h, ch, alt_cls

    # Same FROM -> TO orders must sit next to each other. Pages are filled
    # exactly like before (12 per page); only the card order changed.
    def _norm_station(v):
        """'NEW DELHI - NDLS' and 'NDLS' are the same station."""
        s = str(v or "").strip().upper()
        if not s:
            return "-"
        if " - " in s:
            code = s.rsplit(" - ", 1)[1].strip()
            if code:
                return code
        return s

    _buckets = {}
    for _d in sorted(docs, key=lambda d: (
        str(d.get("date") or "").strip(),
        str(d.get("train") or "").strip(),
        str(d.get("quota") or "GN").strip(),
        str(d.get("cls") or "").strip(),
    )):
        _buckets.setdefault(
            (_norm_station(_d.get("src")), _norm_station(_d.get("dst"))), []
        ).append(_d)

    # flatten: same FROM -> TO stay next to each other, then normal page fill
    docs_sorted = [_d for _key in sorted(_buckets) for _d in _buckets[_key]]

    buf = io.BytesIO()
    c = _canvas.Canvas(buf, pagesize=A4, title="Order Report", author="NXTGen PRS")
    n = len(docs_sorted)
    total_pages = max((n + grid_x * grid_y - 1) // (grid_x * grid_y), 1)

    probe = _canvas.Canvas(io.BytesIO(), pagesize=A4)

    def _draw_header(page_no):
        c.saveState()
        c.setFont(_FONT_BOLD, 9.5)
        c.setFillColor(colors.HexColor("#0f172a"))
        c.drawCentredString(page_w / 2.0, page_h - 4.5 * mm,
                            f"Order Report  {('|  ' + sub) if label else ''}")
        c.setFont(_FONT_NORMAL, 8.5)
        c.setFillColor(colors.HexColor("#1e40af"))
        c.drawRightString(page_w - right_m, page_h - 4.5 * mm,
                          f"Page {page_no} of {total_pages}")
        c.restoreState()

    def _draw_card(t, col, row, num, cls_txt="", hdr_h=23.0, ch=None, alt_cls=""):
        x = left_m + col * (col_w + gap)
        y_top = page_h - top_m - row * (card_h + gap)
        y_bot = y_top - card_h
        c.saveState()
        c.setFillColor(colors.HexColor("#ffffff"))
        c.setStrokeColor(colors.HexColor("#cbd5e1"))
        c.setLineWidth(1)
        c.rect(x, y_bot, col_w, card_h, stroke=1, fill=1)
        if ch is None:
            try:
                ch = t.wrap(col_w, 10 ** 9)[1]
            except Exception:
                ch = card_h
        scale = 1.0
        if ch > card_h:
            scale = card_h / ch
            c.translate(x, y_bot)
            c.scale(scale, scale)
            t.drawOn(c, 0, 0)
        else:
            t.drawOn(c, x, y_top - ch)
        c.restoreState()

        def _badge(cx, cy, dia, label, fill_hex, text_hex):
            c.saveState()
            c.setFillColor(colors.HexColor(fill_hex))
            c.setStrokeColor(colors.white)
            c.setLineWidth(0.8)
            c.circle(cx, cy, dia / 2.0, stroke=1, fill=1)
            fs = dia * 0.6
            while fs > 3.0 and _pdfmetrics.stringWidth(label, _FONT_BOLD, fs) > dia * 1.1:
                fs -= 0.3
            c.setFillColor(colors.HexColor(text_hex))
            c.setFont(_FONT_BOLD, fs)
            c.drawCentredString(cx, cy - fs * 0.35, label)
            c.restoreState()

        if cls_txt:
            band_h = hdr_h * scale
            avail_w = col_w - 12.0
            gap_b = 1.5
            if alt_cls:
                dia = min(band_h - 2.0, (avail_w - gap_b) / 1.7)
            else:
                dia = min(band_h - 2.0, avail_w)
            if dia > 6:
                cy = y_top - 2.0 - band_h / 2.0
                if alt_cls:
                    dia_alt = dia * 0.7
                    cx_alt = x + col_w - 5.0 - dia_alt / 2.0
                    cx_main = cx_alt - dia_alt / 2.0 - gap_b - dia / 2.0
                    _badge(cx_main, cy, dia, cls_txt, "#dc2626", "#ffffff")
                    _badge(cx_alt, cy, dia_alt, alt_cls, "#fbbf24", "#78350f")
                else:
                    cx = x + col_w - 5.0 - dia / 2.0
                    _badge(cx, cy, dia, cls_txt, "#dc2626", "#ffffff")

    page_no = 1
    for start in range(0, n, grid_x * grid_y):
        page_docs = docs_sorted[start:start + grid_x * grid_y]
        _draw_header(page_no)
        for idx, doc in enumerate(page_docs):
            t, cls_txt, hdr_h, ch, alt_cls = _card(doc, start + idx + 1)
            row_i, col_i = divmod(idx, grid_x)
            _draw_card(t, col_i, row_i, start + idx + 1, cls_txt, hdr_h, ch, alt_cls)
        page_no += 1
        c.showPage()
    c.save()
    buf.seek(0)
    return buf


class _NumberedCanvas(_canvas.Canvas):
    """Har page par title + 'Page X of Y' likhne wala canvas."""

    def __init__(self, *args, **kwargs):
        self._page_header = kwargs.pop("page_header", "")
        self._saved_states = []
        self._group_tags = []
        super().__init__(*args, **kwargs)

    def add_group_tag(self, x, y, text):
        """Page ke end par border line ke upar green group tag draw karne ke liye."""
        self._group_tags.append((x, y, text))

    def showPage(self):
        self._saved_states.append(dict(self.__dict__))
        self._startPage()
        self._group_tags = []

    def save(self):
        total = max(len(self._saved_states), 1)
        for state in self._saved_states:
            self.__dict__.update(state)
            self._draw_page_chrome(total)
            super().showPage()
        super().save()

    def _draw_group_tags(self):
        for x, y, text in getattr(self, "_group_tags", []):
            try:
                tw = _pdfmetrics.stringWidth(text, _FONT_BOLD, 8)
            except Exception:
                tw = 36
            self.saveState()
            # border ki red line ko dhakne ke liye white mask
            self.setFillColor(colors.white)
            self.rect(x - tw / 2.0 - 5, y - 5.2, tw + 10, 10.4, stroke=0, fill=1)
            self.setFillColor(colors.HexColor("#16a34a"))
            self.setFont(_FONT_BOLD, 8)
            self.drawCentredString(x, y - 2.8, text)
            self.restoreState()

    def _draw_page_chrome(self, total):
        w, h = self._pagesize
        self.saveState()
        self.setFont(_FONT_BOLD, 10)
        self.setFillColor(colors.HexColor("#0f172a"))
        self.drawCentredString(w / 2.0, h - 11.5 * mm, self._page_header)
        self.setFont(_FONT_NORMAL, 7.5)
        self.setFillColor(colors.HexColor("#1e40af"))
        self.drawRightString(w - 12 * mm, h - 11.5 * mm,
                             "Page %d of %d" % (self._pageNumber, total))
        self.setStrokeColor(colors.HexColor("#cbd5e1"))
        self.setLineWidth(0.6)
        self.line(12 * mm, h - 13.5 * mm, w - 12 * mm, h - 13.5 * mm)
        # Page ke beech me vertical red line (dono columns ke beech)
        self.setStrokeColor(colors.HexColor("#dc2626"))
        self.setLineWidth(0.75)  # ~1px
        top_m = 17 * mm
        bottom_m = 12 * mm
        self.line(w / 2.0, bottom_m, w / 2.0, h - top_m)
        self.restoreState()
        self._draw_group_tags()


class _VerticalText(Flowable):
    """90° ghumaya hua text — card label ke liye."""

    def __init__(self, text, width, height, font_name, font_size, color):
        Flowable.__init__(self)
        self.text = text
        self.width = width
        self.height = height
        self.font_name = font_name
        self.font_size = font_size
        self.color = color

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        size = self.font_size
        try:
            tw = _pdfmetrics.stringWidth(self.text, self.font_name, size)
            avail = max(self.height - 4, 8)
            if tw > avail and tw > 0:
                size = max(4.5, size * avail / tw)
        except Exception:
            pass
        c = self.canv
        c.saveState()
        c.setFillColor(self.color)
        c.setFont(self.font_name, size)
        c.translate(self.width / 2.0, self.height / 2.0)
        c.rotate(90)
        c.drawCentredString(0, -size / 3.0, self.text)
        c.restoreState()


class _GroupTagHeader(Flowable):
    """Group ka header draw karta hai + top border line par green 'Group N' tag.

    Tag canvas ke page-end hook se draw hota hai (border line ke upar), isliye
    white mask border ki line ko dhak leta hai aur text saaf dikhta hai."""

    def __init__(self, inner, text, offset=6.0):
        Flowable.__init__(self)
        self.inner = inner
        self.text = text
        self.offset = offset

    def wrap(self, availWidth, availHeight):
        w, h = self.inner.wrap(availWidth, availHeight)
        self.width, self.height = w, h
        return w, h

    def draw(self):
        self.inner.drawOn(self.canv, 0, 0)
        try:
            x, y = self.canv.absolutePosition(self.width / 2.0,
                                              self.height + self.offset)
            add = getattr(self.canv, "add_group_tag", None)
            if add:
                add(x, y, self.text)
        except Exception:
            pass


class _CircledNum(Flowable):
    """Serial number ko gola (circle) me draw karta hai."""

    def __init__(self, num, size=11.5, font_size=8.0, color="#334155"):
        Flowable.__init__(self)
        self.num = str(num)
        self.width = size
        self.height = size
        self._fs = font_size
        self._color = colors.HexColor(color)

    def wrap(self, aw, ah):
        return (self.width, self.height)

    def draw(self):
        c = self.canv
        r = self.width / 2.0
        c.saveState()
        c.setLineWidth(0.75)
        c.setStrokeColor(self._color)
        c.setFillColor(self._color)
        c.circle(r, self.height / 2.0, r - 0.6, stroke=1, fill=0)
        c.setFont(_FONT_BOLD, self._fs)
        c.drawCentredString(r, self.height / 2.0 - self._fs * 0.34, self.num)
        c.restoreState()


def _build_orders_list_pdf(docs, label=""):
    """Order List - compact printed list.

    Date sirf page header me ek baar; phir har train no. ek baar, uske neeche
    FROM to TO ek baar, aur class ke hisaab se sirf class ka label (red).
    Har order : 1. NAME  AGE+SEX  (serial 1 se), neeche mobile;
                right side me ADV-/TOT-/DUE-.
    """
    page_w, page_h = A4
    left_m = right_m = 12 * mm
    top_m = 17 * mm
    bottom_m = 12 * mm
    col_gap = 14
    # A4 par do column (left/right) - ek page me do list sata hua
    content_w = (page_w - left_m - right_m - col_gap) / 2.0

    def _money(v):
        try:
            return int(float(str(v or "0").replace(",", "").strip() or 0))
        except Exception:
            return 0

    def _jdate(dt_str):
        try:
            y, m, d = str(dt_str).split("-")
            if len(y) == 4:
                return f"{d}-{m}-{y}"
        except Exception:
            pass
        return str(dt_str or "-")

    def _stn(v):
        """'NEW DELHI - NDLS' -> 'NDLS'."""
        s = str(v or "").strip().upper()
        if not s:
            return "-"
        if " - " in s:
            code = s.rsplit(" - ", 1)[1].strip()
            if code:
                return code
        return s

    def _cls_rank(c):
        c = str(c or "").upper().strip()
        order = {"3A": 0, "3AC": 0, "2A": 1, "2AC": 1, "1A": 2, "1AC": 2,
                 "CC": 3, "EC": 3, "EA": 3, "SL": 4, "SLEEPER": 4, "2S": 5}
        return (order.get(c, 9), c)

    groups = OrderedDict()
    for d in sorted(docs, key=lambda x: (
        str(x.get("train") or "").strip(),
        _cls_rank(x.get("cls")),
        _stn(x.get("src")),
        _stn(x.get("dst")),
        str(x.get("date") or "").strip(),
        str(x.get("created_at") or ""),
    )):
        train = str(d.get("train") or "-").strip() or "-"
        cls = str(d.get("cls") or "-").strip() or "-"
        groups.setdefault(train, OrderedDict()).setdefault(cls, []).append(d)

    def _train_sort(kv):
        _train, _cls_map = kv
        best = min(_cls_rank(c)[0] for c in _cls_map)
        pax = sum(len(x.get("passengers") or [])
                  for ds in _cls_map.values() for x in ds)
        orders = sum(len(ds) for ds in _cls_map.values())
        return (best, -pax, -orders, _train)

    # Ek hi train ke saare class ek saath; jis train me zyada passenger - wo upar
    groups = OrderedDict(sorted(groups.items(), key=_train_sort))

    headS = ParagraphStyle("olH", fontName=_FONT_BOLD, fontSize=12, leading=14.5,
                           textColor=colors.HexColor("#0f172a"))
    clsS = ParagraphStyle("olC", fontName=_FONT_BOLD, fontSize=12, leading=14.5,
                          textColor=colors.HexColor("#dc2626"))
    routeS = ParagraphStyle("olR", fontName=_FONT_BOLD, fontSize=8.8, leading=10.8,
                            textColor=colors.HexColor("#475569"))
    paxS = ParagraphStyle("olP", fontName=_FONT_NORMAL, fontSize=9, leading=11.2,
                          textColor=colors.HexColor("#0f172a"))
    mobS = ParagraphStyle("olM", fontName=_FONT_NORMAL, fontSize=9.8, leading=12.6,
                          textColor=colors.HexColor("#475569"), alignment=TA_CENTER)
    moneyS = ParagraphStyle("olQ", fontName=_FONT_BOLD, fontSize=9.2, leading=12,
                            textColor=colors.HexColor("#eab308"), alignment=0)
    emptyS = ParagraphStyle("olE", fontName=_FONT_ITALIC, fontSize=8, leading=10,
                            textColor=colors.HexColor("#64748b"))

    story = []
    first_group = True
    for train, cls_map in groups.items():
        all_docs = [d for ds in cls_map.values() for d in ds]
        t_num = train.split("-")[0].strip() or train

        # Route same ho to ek hi baar, alag-alag ho to route badalne par
        srcs = {_stn(d.get("src")) for d in all_docs}
        dsts = {_stn(d.get("dst")) for d in all_docs}
        route_fixed = ""
        if len(srcs) == 1 and len(dsts) == 1:
            route_fixed = "%s to %s" % (next(iter(srcs)), next(iter(dsts)))

        first_route = ""
        _d0 = all_docs[0]
        _s0, _t0 = _stn(_d0.get("src")), _stn(_d0.get("dst"))
        if _s0 and _t0:
            first_route = "%s to %s" % (_s0, _t0)

        # Left column ki width poore train ke sabse lambe text ke hisaab se
        max_txt_w = 0.0
        max_adv_w = 0.0
        for d in all_docs:
            _rw = route_fixed
            if not _rw:
                _rw = _stn(d.get("src")) + " to " + _stn(d.get("dst"))
            max_txt_w = max(max_txt_w, _pdfmetrics.stringWidth(
                _rw, _FONT_BOLD, 8.8))
            for i, p in enumerate(d.get("passengers") or [], 1):
                line = "%s  %s" % (
                    str(p.get("name") or "-"),
                    (str(p.get("age") or "").strip()
                     + str(p.get("gender") or "").strip()).strip() or "-",
                )
                max_txt_w = max(max_txt_w, _pdfmetrics.stringWidth(
                    line, _FONT_BOLD, 9) + 15)
            mob_txt = str(d.get("mobile") or "").strip()
            if mob_txt:
                max_txt_w = max(max_txt_w, _pdfmetrics.stringWidth(
                    mob_txt, _FONT_NORMAL, 9.8) + 10)
            pay_chk = str(d.get("pay") or "").strip()
            adv_chk = (_money(d.get("adv_amount"))
                       if pay_chk == "Advanced" else 0)
            max_adv_w = max(max_adv_w, _pdfmetrics.stringWidth(
                "A-%s/-" % _inr(adv_chk), _FONT_BOLD, 9.2))
        left_w = min(content_w * 0.70, max(content_w * 0.35, max_txt_w + 9))
        money_w = content_w - left_w
        # Advance price ke liye jagah kam na pade
        need_money = max_adv_w + 24
        if money_w < need_money:
            left_w = max(content_w * 0.35, content_w - need_money)
            money_w = content_w - left_w

        first_cls = True
        header_has_route = False
        prev_route = ""
        for cls, group_docs in cls_map.items():
            if first_cls:
                # Header: TRAIN NO  FROM to TO  CLASS - teeno ek hi line me
                parts = [_pdf_esc(t_num)]
                _hr = route_fixed or first_route
                if _hr:
                    parts.append("&nbsp;&nbsp;" + _pdf_esc(_hr))
                    header_has_route = True
                parts.append(
                    "&nbsp;&nbsp;<font color='#dc2626'><b>"
                    + _pdf_esc(cls) + "</b></font>"
                )
                head_par = Paragraph("".join(parts), headS)
                prev_route = first_route if header_has_route else ""
                first_cls = False
            else:
                # Same train - sirf class likho
                head_par = Paragraph(_pdf_esc(cls), clsS)

            first_cls_blk = True
            for d in group_docs:
                total = _money(d.get("total"))
                pay = str(d.get("pay") or "").strip()
                if pay == "Advanced":
                    adv = _money(d.get("adv_amount"))
                elif not pay:
                    adv = 0
                else:
                    adv = 0

                passengers = d.get("passengers") or []
                mob = str(d.get("mobile") or "").strip()
                left_rows = []
                if not (header_has_route and route_fixed):
                    if route_fixed:
                        route_txt = route_fixed
                    else:
                        _rs, _rd = _stn(d.get("src")), _stn(d.get("dst"))
                        route_txt = ("%s to %s" % (_rs, _rd)) if (_rs and _rd) else ""
                    # Same route dobara nahi - sirf route badalne par line
                    if route_txt and route_txt != prev_route:
                        left_rows.append([Paragraph(_pdf_esc(route_txt), routeS)])
                        prev_route = route_txt
                if passengers:
                    num_w = 12.5
                    inner_w = left_w - 6 - num_w
                    for i, p in enumerate(passengers, 1):
                        name = _pdf_esc(str(p.get("name") or "-"))
                        age = _pdf_esc(str(p.get("age") or "").strip())
                        sex = _pdf_esc(str(p.get("gender") or "").strip())
                        asx = (age + sex).strip() or "-"
                        pax_line = Table(
                            [[_CircledNum(i),
                              Paragraph("<b>%s</b> &nbsp;&nbsp; %s"
                                        % (name, asx), paxS)]],
                            colWidths=[num_w, inner_w])
                        pax_line.setStyle(TableStyle([
                            ("LEFTPADDING", (0, 0), (-1, -1), 0),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                            ("TOPPADDING", (0, 0), (-1, -1), 0),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ]))
                        left_rows.append([pax_line])
                else:
                    left_rows.append([Paragraph("-", emptyS)])
                left_rows.append([Paragraph(_pdf_esc(mob) if mob else "-", mobS)])

                right_rows = [
                    [Paragraph("A-%s/-" % _pdf_esc(_inr(adv)), moneyS)],
                ]

                left_tbl = Table(left_rows, colWidths=[left_w - 6])
                left_tbl.setStyle(TableStyle([
                    ("LEFTPADDING", (0, 0), (-1, -1), 0),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]))
                right_tbl = Table(right_rows, colWidths=[money_w - 16])
                right_tbl.setStyle(TableStyle([
                    ("LEFTPADDING", (0, 0), (-1, -1), 2),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]))

                blk = Table([[left_tbl, right_tbl]], colWidths=[left_w, money_w])
                blk.setStyle(TableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LINEBEFORE", (1, 0), (1, 0), 0.5, colors.HexColor("#cbd5e1")),
                    ("LEFTPADDING", (0, 0), (0, 0), 4),
                    ("LEFTPADDING", (1, 0), (1, 0), 14),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]))

                if first_cls_blk:
                    if first_group:
                        story.append(KeepTogether([head_par, blk]))
                    else:
                        story.append(KeepTogether([Spacer(1, 5), head_par, blk]))
                    first_cls_blk = False
                    first_group = False
                else:
                    story.append(KeepTogether([blk]))

    if not story:
        story.append(Paragraph("Koi order nahi mila.", emptyS))

    buf = io.BytesIO()
    # Journey date poore PDF me sirf ek baar - page ke top par
    if label:
        shown = label
    else:
        seen = []
        for d in docs:
            jd = _jdate(d.get("date"))
            if jd and jd not in seen:
                seen.append(jd)
        shown = ", ".join(seen[:3]) + (" ..." if len(seen) > 3 else "")
    sub = f"Date: {shown}" if shown else "All Orders"
    title = "Order List" + (("  |  " + sub) if shown else "")
    frame_h = page_h - top_m - bottom_m
    fx1 = left_m
    fx2 = left_m + content_w + col_gap
    frames = [
        Frame(fx1, bottom_m, content_w, frame_h, id="col1",
              leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0),
        Frame(fx2, bottom_m, content_w, frame_h, id="col2",
              leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0),
    ]
    doc = BaseDocTemplate(
        buf, pagesize=A4,
        leftMargin=left_m, rightMargin=right_m,
        topMargin=top_m, bottomMargin=bottom_m,
        title="Order List", author="NXTGen PRS",
    )
    doc.addPageTemplates([PageTemplate(id="two-col", frames=frames)])
    doc.build(
        story,
        canvasmaker=lambda *a, **kw: _NumberedCanvas(*a, page_header=title, **kw),
    )
    buf.seek(0)
    return buf


@app.route("/api/tickets/export-list", methods=["POST"])
@login_required
@csrf_protected
def api_export_orders_list_pdf(user):
    """Train no. + class wise passenger list PDF (serial-wise, advance/due total)."""
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    label = (data.get("label") or "").strip()
    oids = []
    for i in ids:
        try:
            oids.append(ObjectId(str(i)))
        except (InvalidId, TypeError):
            pass
    if not oids:
        return _json_error("Koi order select nahi hua.", 400)
    try:
        docs = list(tickets_col.find({"_id": {"$in": oids}}).sort("created_at", 1))
    except PyMongoError:
        logger.exception("Could not load tickets for list export")
        return _json_error("Orders load nahi ho sake.", 500)
    docs = [d for d in docs if str(d.get("user_id")) == str(user["_id"]) or user.get("role") == "admin"]
    if not docs:
        return _json_error("Ek bhi order nahi mila.", 404)
    try:
        buf = _build_orders_list_pdf(docs, label)
    except Exception:
        logger.exception("Order list PDF generation failed")
        return _json_error("Order List PDF ban nahi paayi.", 500)
    safe = label.strip().replace("\\", "-").replace("/", "-").replace(":", "-").replace("(", "").replace(")", "")
    fname = f"Order-List-{safe or 'All'}.pdf"
    return send_file(buf, mimetype="application/pdf", download_name=fname, as_attachment=True, max_age=0)


# ---------------------------------------------------------------- Revenue PDF
_REV_MODES = ("Cash", "Scan QR", "PhonePe", "Kausher Pe", "Chacha Pe")


def _inr(n):
    """1234567 -> '12,34,567' (Indian grouping)."""
    n = int(round(n or 0))
    sign = "-" if n < 0 else ""
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups) + "," + tail
    return sign + s


_W_ONES = ("", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
           "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
           "Seventeen", "Eighteen", "Nineteen")
_W_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")


def _words_2(n):
    if n < 20:
        return _W_ONES[n]
    return _W_TENS[n // 10] + ((" " + _W_ONES[n % 10]) if n % 10 else "")


def _words_3(n):
    out = ""
    if n >= 100:
        out = _W_ONES[n // 100] + " Hundred"
        n %= 100
        if n:
            out += " "
    return out + _words_2(n)


def _in_words(num):
    num = int(round(abs(num or 0)))
    if not num:
        return "Zero"
    parts = []
    for div, name in ((10000000, "Crore"), (100000, "Lakh"), (1000, "Thousand")):
        if num >= div:
            parts.append(_words_3(num // div) + " " + name)
            num %= div
    if num:
        parts.append(_words_3(num))
    return " ".join(parts)


def _rev_amt(v):
    s = "".join(ch for ch in str(v or "") if ch.isdigit())
    return int(s) if s else 0


def _local_iso(dt):
    """UTC (naive ya aware) datetime -> user ke local timezone ki YYYY-MM-DD."""
    if not isinstance(dt, datetime):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%d")


def _valid_iso(s):
    s = str(s or "").strip()
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    return s


def _today_iso():
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _yesterday_iso():
    return (datetime.now().astimezone() - timedelta(days=1)).strftime("%Y-%m-%d")


def _ticket_paid(ticket_id):
    """Is ticket ke against ab tak accept hua total due."""
    try:
        rows = due_payments_col.find({"ticket_id": str(ticket_id)})
    except PyMongoError:
        return 0
    return sum(_rev_amt(r.get("amount")) for r in rows)


def _ticket_money(doc, paid=0):
    """Order + due + accepted due ka hisab (JS ke revInfo ka mirror)."""
    total = _rev_amt(doc.get("total"))
    adv = _rev_amt(doc.get("adv_amount")) if str(doc.get("pay") or "") == "Advanced" else 0
    if adv > total:
        total = adv
    due = max(total - adv, 0)
    paid = max(0, min(int(paid or 0), due))
    failed = bool(doc.get("failed"))
    refund = _rev_amt(doc.get("refund_amount")) if "refund_amount" in doc else adv + paid
    return {
        "total": total,
        "adv": adv,
        "due": due,
        "paid": paid,
        "remaining": 0 if failed else max(due - paid, 0),
        "failed": failed,
        "refund": refund,
        "mode": str(doc.get("pay_mode") or "").strip() or "Not set",
        "refund_mode": str(doc.get("refund_mode") or "").strip() or "Not set",
        "order_date": _local_iso(doc.get("created_at")),
    }


def _modes_order(store):
    keys = [m for m in _REV_MODES if m in store]
    keys += sorted(k for k in store if k not in _REV_MODES)
    return keys


def _revenue_ledger(docs, dues, main_date=None, back_date=None):
    """Poora hisab: main date ke order + us date par due recovery/return + back date.

    main_date=None -> sab din. Har amount int rupees me.
    """
    paid_by = {}
    for r in dues:
        tid = str(r.get("ticket_id") or "")
        paid_by[tid] = paid_by.get(tid, 0) + _rev_amt(r.get("amount"))

    def empty_bucket():
        return {"orders": 0, "total": 0, "adv": 0, "due": 0, "paid": 0, "remaining": 0}

    main_modes, back_modes, flow = {}, {}, {}

    def bucket(store, mode):
        if mode not in store:
            store[mode] = empty_bucket()
        return store[mode]

    main_tot = empty_bucket()
    main_tot.update({"adv_orders": 0, "due_orders": 0})
    back_tot = empty_bucket()
    flow_tot = {"adv": 0, "due_mila": 0, "ret": 0, "net": 0}
    fails, back_fails, receipts = [], [], []

    for d in docs:
        info = _ticket_money(d, paid_by.get(str(d["_id"]), 0))
        od = info["order_date"]
        in_main = main_date is None or od == main_date

        if in_main and info["adv"] > 0:
            # Advanced cash to us date hi aaya tha (fail hone par bhi — return alag row me).
            f = flow.setdefault(info["mode"], {"adv": 0, "due_mila": 0, "ret": 0})
            f["adv"] += info["adv"]

        if in_main and not info["failed"]:
            b = bucket(main_modes, info["mode"])
            for k in ("orders", "total", "adv", "due", "paid", "remaining"):
                v = 1 if k == "orders" else info[k]
                b[k] += v
                main_tot[k] += v
            if info["adv"] > 0:
                main_tot["adv_orders"] += 1
            if info["remaining"] > 0:
                main_tot["due_orders"] += 1

        if back_date and od == back_date and not info["failed"]:
            b = bucket(back_modes, info["mode"])
            for k in ("orders", "total", "adv", "due", "paid", "remaining"):
                v = 1 if k == "orders" else info[k]
                b[k] += v
                back_tot[k] += v

        if info["failed"]:
            fd = str(d.get("failed_date") or "")
            row = {
                "name": d.get("t_name", ""),
                "order_date": od,
                "failed_date": fd,
                "mode": info["refund_mode"],
                "adv": info["adv"],
                "due_cancelled": max(info["due"] - info["paid"], 0),
                "refund": info["refund"],
            }
            if in_main or (main_date is not None and fd == main_date):
                fails.append(row)
            if back_date and od == back_date:
                back_fails.append(row)
            if main_date is None or fd == main_date:
                if info["refund"] > 0:
                    f = flow.setdefault(info["refund_mode"], {"adv": 0, "due_mila": 0, "ret": 0})
                    f["ret"] += info["refund"]

    for r in dues:
        ad = str(r.get("accepted_date") or "")
        if main_date is not None and ad != main_date:
            continue
        mode = str(r.get("pay_mode") or "").strip() or "Not set"
        amount = _rev_amt(r.get("amount"))
        f = flow.setdefault(mode, {"adv": 0, "due_mila": 0, "ret": 0})
        f["due_mila"] += amount
        receipts.append({
            "order_date": r.get("order_date", ""),
            "mode": mode,
            "amount": amount,
            "note": r.get("note", ""),
        })

    for f in flow.values():
        for k in ("adv", "due_mila", "ret"):
            flow_tot[k] += f[k]
    flow_tot["net"] = flow_tot["adv"] + flow_tot["due_mila"] - flow_tot["ret"]

    def rows(store):
        return [dict(mode=m, **store[m]) for m in _modes_order(store)]

    flow_rows = [dict(mode=m, **flow[m]) for m in _modes_order(flow)]
    return {
        "main_rows": rows(main_modes),
        "main_tot": main_tot,
        "back_rows": rows(back_modes),
        "back_tot": back_tot,
        "flow_rows": flow_rows,
        "flow_tot": flow_tot,
        "fails": fails,
        "back_fails": back_fails,
        "receipts": receipts,
        "main_date": main_date or "",
        "back_date": back_date or "",
    }


def _serialize_due(doc):
    return {
        "id": str(doc["_id"]),
        "ticket_id": str(doc.get("ticket_id") or ""),
        "order_date": doc.get("order_date", ""),
        "amount": doc.get("amount", 0),
        "pay_mode": doc.get("pay_mode", ""),
        "accepted_date": doc.get("accepted_date", ""),
        "accepted_at": doc.get("accepted_at"),
        "note": doc.get("note", ""),
    }



def _build_revenue_pdf(docs, dues, main_date=None, back_date=None, label=""):
    """A4 hisab-kitab sheet (same numbers as the dashboard Revenue tab)."""
    page_w, page_h = A4
    left = 16 * mm
    right = 16 * mm
    top = 15 * mm
    bottom = 16 * mm
    inner_w = page_w - left - right

    led = _revenue_ledger(docs, dues, main_date, back_date)
    mt, bt, ft = led["main_tot"], led["back_tot"], led["flow_tot"]
    now = datetime.now()
    stamp = now.strftime("%d/%m/%Y, %I:%M %p")

    buf = io.BytesIO()
    c = _canvas.Canvas(buf, pagesize=A4, title="Revenue - Hisab Kitab", author="NXTGen PRS")

    def _paper():
        c.setFillColor(colors.HexColor("#fffdf6"))
        c.rect(0, 0, page_w, page_h, stroke=0, fill=1)
        c.setFillColor(colors.HexColor("#f0b4b4"))
        c.rect(left - 7 * mm, 0, 0.7, page_h, stroke=0, fill=1)
        return page_h - top

    y = _paper()

    def _fit(txt, font, size, width):
        txt = str(txt or "")
        if _pdfmetrics.stringWidth(txt, font, size) <= width:
            return txt
        while txt and _pdfmetrics.stringWidth(txt + "...", font, size) > width:
            txt = txt[:-1]
        return txt.rstrip() + "..."

    def _break_if(space):
        nonlocal y
        if y - space < bottom:
            c.showPage()
            y = _paper()
            c.setFillColor(colors.HexColor("#57657a"))
            c.setFont(_FONT_NORMAL, 8.5)
            c.drawString(left, y - 10, "HISAB KITAB (continued)  |  " + (label or "All Days"))
            c.setStrokeColor(colors.HexColor("#334155"))
            c.setLineWidth(0.8)
            c.line(left, y - 15, page_w - right, y - 15)
            y -= 28

    # ---- header ----
    c.setFillColor(colors.HexColor("#1f2937"))
    c.setFont(_FONT_BOLD, 18)
    c.drawString(left, y - 15, "HISAB KITAB")
    c.setFillColor(colors.HexColor("#57657a"))
    c.setFont(_FONT_NORMAL, 9)
    c.drawString(left, y - 29, "Revenue  |  " + (label or "All Days"))
    c.drawRightString(page_w - right, y - 13, "%d order" % mt["orders"])
    c.drawRightString(page_w - right, y - 26, stamp)
    y -= 38
    c.setStrokeColor(colors.HexColor("#334155"))
    c.setLineWidth(1.2)
    c.line(left, y, page_w - right, y)
    y -= 16

    def _boxes(items, per_row=4, bh=38):
        nonlocal y
        gap = 6
        bw = (inner_w - gap * (per_row - 1)) / float(per_row)
        for start in range(0, len(items), per_row):
            row = items[start:start + per_row]
            for i, (k, v) in enumerate(row):
                x = left + i * (bw + gap)
                c.saveState()
                c.setDash(2, 2)
                c.setStrokeColor(colors.HexColor("#93a2b8"))
                c.setLineWidth(0.6)
                c.rect(x, y - bh, bw, bh, stroke=1, fill=0)
                c.restoreState()
                c.setFillColor(colors.HexColor("#64748b"))
                c.setFont(_FONT_BOLD, 6.2)
                c.drawString(x + 6, y - 12, k)
                c.setFillColor(colors.HexColor("#1f2937"))
                c.setFont(_FONT_BOLD, 11)
                c.drawString(x + 6, y - 27, _fit(v, _FONT_BOLD, 11, bw - 12))
            y -= bh + 6
        y -= 8

    # ---- main summary ----
    _boxes((("TOTAL ORDER", str(mt["orders"])),
            ("TOTAL AMOUNT", "Rs. " + _inr(mt["total"])),
            ("ADVANCED MILA", "Rs. " + _inr(mt["adv"])),
            ("BAKI DUE", "Rs. " + _inr(mt["remaining"]))))

    def _section(title, note=""):
        nonlocal y
        _break_if(40)
        c.setFillColor(colors.HexColor("#334155"))
        c.setFont(_FONT_BOLD, 10.5)
        c.drawString(left, y, title)
        if note:
            c.setFillColor(colors.HexColor("#57657a"))
            c.setFont(_FONT_ITALIC, 7.4)
            c.drawString(left + _pdfmetrics.stringWidth(title, _FONT_BOLD, 10.5) + 8, y, note)
        y -= 5
        c.setStrokeColor(colors.HexColor("#334155"))
        c.setLineWidth(0.7)
        c.line(left, y, page_w - right, y)
        y -= 11

    def _table(title, header, rows, widths, right_cols, total_row=None, size=7.8):
        nonlocal y
        _break_if(30 + 13 * (len(rows) + 1))
        c.setFillColor(colors.HexColor("#334155"))
        c.setFont(_FONT_BOLD, 8.2)
        c.drawString(left, y, title)
        y -= 12
        data = [list(header)] + rows + ([total_row] if total_row else [])
        t = Table(data, colWidths=widths, hAlign="LEFT")
        cmds = [
            ("FONTNAME", (0, 0), (-1, -1), _FONT_NORMAL),
            ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD),
            ("FONTSIZE", (0, 0), (-1, -1), size),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#334155")),
            ("TEXTCOLOR", (0, 1), (-1, -1), colors.HexColor("#1f2937")),
            ("LINEBELOW", (0, 0), (-1, 0), 1.0, colors.HexColor("#334155")),
            ("TOPPADDING", (0, 0), (-1, -1), 4.0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4.0),
            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]
        last_body = (len(data) - 2) if total_row else (len(data) - 1)
        if last_body >= 1:
            cmds.append(("LINEBELOW", (0, 1), (-1, last_body), 0.4,
                         colors.HexColor("#94a3b8")))
        for col in right_cols:
            cmds.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
        if total_row:
            r = len(data) - 1
            cmds += [
                ("FONTNAME", (0, r), (-1, r), _FONT_BOLD),
                ("LINEABOVE", (0, r), (-1, r), 1.0, colors.HexColor("#334155")),
            ]
        t.setStyle(TableStyle(cmds))
        _w, h = t.wrap(inner_w, 10 ** 9)
        t.drawOn(c, left, y - h)
        y -= h + 10

    # ---- section 1: main date ----
    if main_date is None:
        _section("SAB DIN KA HISAB", label or "")
    elif main_date == _today_iso():
        _section("AAJ KA HISAB", label or "")
    else:
        _section("IS DATE KA HISAB", label or "")

    col_last = 28 * mm
    col_num = 22 * mm
    w_main = [inner_w - col_num * 4 - col_last, 12 * mm, col_num, col_num, col_num, col_num, col_last]
    rows = []
    for r in led["main_rows"]:
        rows.append([_fit(r["mode"], _FONT_NORMAL, 7.8, w_main[0] - 6),
                     str(r["orders"]), _inr(r["adv"]), _inr(r["due"]),
                     _inr(r["paid"]), _inr(r["remaining"]), _inr(r["adv"] + r["due"])])
    _table("KIS MODE ME KITNA  (rashi Rs. me)",
           ("Payment Mode", "Order", "Advanced", "Due Bana", "Due Mila", "Due Baki", "Due+Adv"),
           rows or [["Is date ka koi order nahi.", "", "", "", "", "", ""]],
           w_main, (1, 2, 3, 4, 5, 6),
           ["Total", str(mt["orders"]), _inr(mt["adv"]), _inr(mt["due"]),
            _inr(mt["paid"]), _inr(mt["remaining"]), _inr(mt["adv"] + mt["due"])])

    # ---- cash flow ----
    banner = "IS DATE PAR PAISA" if main_date else "SAB DIN KA PAISA"
    _boxes((("PURANA DUE MILA", "Rs. " + _inr(ft["due_mila"])),
            ("FAIL RETURN", "Rs. " + _inr(ft["ret"])),
            ("NET CASH", "Rs. " + _inr(ft["net"]))), per_row=3, bh=34)
    _section(banner, "advanced + purana due mila - fail return")

    w_flow = [inner_w - 32 * mm * 4, 32 * mm, 32 * mm, 32 * mm, 32 * mm]
    frows = []
    for r in led["flow_rows"]:
        net = r["adv"] + r["due_mila"] - r["ret"]
        frows.append([_fit(r["mode"], _FONT_NORMAL, 7.8, w_flow[0] - 6),
                      _inr(r["adv"]), _inr(r["due_mila"]), _inr(r["ret"]), _inr(net)])
    _table("KIS MODE ME PAISA AAYA  (rashi Rs. me)",
           ("Payment Mode", "Naya Advanced", "Purana Due Mila", "Fail Return", "Net"),
           frows or [["Is date par koi cash movement nahi.", "", "", "", ""]],
           w_flow, (1, 2, 3, 4),
           ["Total", _inr(ft["adv"]), _inr(ft["due_mila"]), _inr(ft["ret"]), _inr(ft["net"])])

    # ---- failed / returned orders (order date ke hisaab se) ----
    if led["fails"]:
        w_fail = [inner_w - 18 * mm - 20 * mm - 24 * mm - 22 * mm - 24 * mm,
                  18 * mm, 20 * mm, 24 * mm, 22 * mm, 24 * mm]
        frs = []
        for r in led["fails"]:
            frs.append([_fit(r["name"], _FONT_NORMAL, 7.8, w_fail[0] - 6),
                        r["order_date"][5:] if r["order_date"] else "-",
                        r["failed_date"][5:] if r["failed_date"] else "-",
                        _fit(r["mode"], _FONT_NORMAL, 7.8, w_fail[3] - 6),
                        _inr(r["refund"]), _inr(r["due_cancelled"])])
        _table("FAIL / RETURN TICKET  (due cancel + paisa wapas)",
               ("Ticket", "Order", "Fail", "Mode", "Return", "Due Cancel"),
               frs, w_fail, (4, 5))

    # ---- section 2: back date ----
    if back_date and back_date != main_date:
        _break_if(120)
        c.setStrokeColor(colors.HexColor("#334155"))
        c.setLineWidth(1.0)
        c.line(left, y, page_w - right, y)
        y -= 14
        _section("PICHHLE DATE KA HISAB",
                 "back date " + back_date + "  |  due mila " + _inr(bt["paid"]) +
                 "  |  due baki " + _inr(bt["remaining"]))
        w_back = [inner_w - 12 * mm - 28 * mm * 3, 12 * mm, 28 * mm, 28 * mm, 28 * mm, 28 * mm]
        brows = []
        for r in led["back_rows"]:
            brows.append([_fit(r["mode"], _FONT_NORMAL, 7.8, w_back[0] - 6),
                          str(r["orders"]), _inr(r["adv"]), _inr(r["due"]),
                          _inr(r["paid"]), _inr(r["remaining"])])
        _table("BACK DATE " + back_date + "  (rashi Rs. me)",
               ("Payment Mode", "Order", "Advanced", "Due Bana", "Due Mila", "Due Baki"),
               brows or [["Us date ka koi order nahi.", "", "", "", "", ""]],
               w_back, (1, 2, 3, 4, 5),
               ["Total", str(bt["orders"]), _inr(bt["adv"]), _inr(bt["due"]),
                _inr(bt["paid"]), _inr(bt["remaining"])])
        if led["back_fails"]:
            for r in led["back_fails"]:
                _break_if(22)
                c.setFillColor(colors.HexColor("#57657a"))
                c.setFont(_FONT_NORMAL, 8)
                line = ("Fail: %s  |  return Rs. %s  |  due cancel Rs. %s"
                        % (r["name"], _inr(r["refund"]), _inr(r["due_cancelled"])))
                c.drawString(left + 2, y, _fit(line, _FONT_NORMAL, 8, inner_w - 4))
                y -= 12
            y -= 4

    # ---- amount in words ----
    _break_if(92)
    words_h = 82
    c.saveState()
    c.setDash(2, 2)
    c.setStrokeColor(colors.HexColor("#93a2b8"))
    c.setLineWidth(0.6)
    c.rect(left, y - words_h, inner_w, words_h, stroke=1, fill=0)
    c.restoreState()
    lines = [
        ("Order ka kul (Due + Advanced):  Rs. " + _inr(mt["adv"] + mt["due"]), _FONT_NORMAL),
        ("Advanced mila:  Rs. " + _inr(mt["adv"]), _FONT_NORMAL),
        ("Purana due mila:  Rs. " + _inr(ft["due_mila"]), _FONT_NORMAL),
        ("Fail return:  Rs. " + _inr(ft["ret"]), _FONT_NORMAL),
        ("Net cash (advanced + due mila - return):  Rs. " + _inr(ft["net"]), _FONT_BOLD),
        ("Shabd me:  Rupees " + _in_words(ft["net"]) + " only", _FONT_ITALIC),
    ]
    yy = y - 14
    for txt, font in lines:
        c.setFillColor(colors.HexColor("#334155" if font != _FONT_ITALIC else "#57657a"))
        c.setFont(font, 9)
        c.drawString(left + 8, yy, _fit(txt, font, 9, inner_w - 16))
        yy -= 12
    y -= words_h + 26

    # ---- signature ----
    _break_if(34)
    c.setStrokeColor(colors.HexColor("#94a3b8"))
    c.setLineWidth(0.5)
    c.setDash(1, 2)
    c.line(left, y, left + 45 * mm, y)
    c.line(page_w - right - 45 * mm, y, page_w - right, y)
    c.setDash()
    c.setFillColor(colors.HexColor("#57657a"))
    c.setFont(_FONT_NORMAL, 8)
    c.drawString(left, y - 10, "Signature")
    c.drawRightString(page_w - right, y - 10, "Date: " + now.strftime("%d/%m/%Y"))

    c.save()
    buf.seek(0)
    return buf


@app.route("/api/dues", methods=["GET"])
@login_required
def api_list_dues(user):
    """Logged-in user ke saare due accept entries (hisab ke liye)."""
    try:
        docs = list(due_payments_col.find({"user_id": str(user["_id"])}).sort("accepted_at", -1))
    except PyMongoError:
        logger.exception("Could not load due payments")
        return jsonify({"success": False, "error": "Due entries load nahi hui."}), 500
    return jsonify({"success": True, "dues": [_serialize_due(d) for d in docs]})


@app.route("/api/dues", methods=["POST"])
@login_required
@csrf_protected
def api_accept_due(user):
    """Back-date order ka due accept karo (payment mode ke saath)."""
    data = request.get_json(silent=True) or request.form
    ticket_id = str(data.get("ticket_id") or "").strip()
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return _json_error("Invalid ticket id.", 400)
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return _json_error("Ticket not found.", 404)
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return _json_error("Is ticket ka due accept karne ki permission nahi hai.", 403)
    if doc.get("failed"):
        return _json_error("Fail ticket ka due accept nahi hota. Pehle fail undo karein.", 400)

    info = _ticket_money(doc, _ticket_paid(str(oid)))
    amount = _rev_amt(data.get("amount"))
    if amount <= 0:
        return _json_error("Due amount 0 se zyada hona chahiye.", 400)
    if amount > info["remaining"]:
        return _json_error("Itna due nahi hai. Baki due Rs. %s hai." % _inr(info["remaining"]), 400)

    mode = str(data.get("pay_mode") or "").strip()
    if not mode:
        return _json_error("Payment mode chunein.", 400)
    if len(mode) > 40:
        return _json_error("Payment mode bahut lamba hai.", 400)
    note = str(data.get("note") or "").strip()[:200]
    today = _today_iso()
    rec = {
        "user_id": str(user["_id"]),
        "username": user.get("username", ""),
        "ticket_id": str(oid),
        "order_date": _local_iso(doc.get("created_at")),
        "amount": amount,
        "pay_mode": mode,
        "accepted_date": today,
        "accepted_at": datetime.now(timezone.utc),
        "note": note,
    }
    try:
        result = due_payments_col.insert_one(rec)
    except PyMongoError:
        logger.exception("Could not save due payment")
        return _json_error("Due accept save nahi hua.", 500)
    rec["_id"] = result.inserted_id
    return jsonify({
        "success": True,
        "message": "Rs. %s due accept ho gaya (%s)." % (_inr(amount), mode),
        "due": _serialize_due(rec),
        "remaining": info["remaining"] - amount,
    }), 201


@app.route("/api/tickets/<ticket_id>/fail", methods=["POST"])
@login_required
@csrf_protected
def api_fail_ticket(user, ticket_id):
    """Ticket fail/cancel — advanced (aur accepted due) return + baki due cancel."""
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return _json_error("Invalid ticket id.", 400)
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return _json_error("Ticket not found.", 404)
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return _json_error("Is ticket ko fail karne ki permission nahi hai.", 403)
    if doc.get("failed"):
        return _json_error("Ticket pehle se fail hai.", 400)

    data = request.get_json(silent=True) or request.form
    paid_raw = _ticket_paid(str(oid))
    info = _ticket_money(doc, paid_raw)
    max_refund = info["adv"] + paid_raw
    raw = data.get("refund_amount", None)
    refund = max_refund if raw in (None, "") else _rev_amt(raw)
    if refund > max_refund:
        return _json_error("Return Rs. %s se zyada nahi ho sakta." % _inr(max_refund), 400)
    mode = str(data.get("pay_mode") or "").strip() or info["mode"]
    if len(mode) > 40:
        return _json_error("Payment mode bahut lamba hai.", 400)
    note = str(data.get("note") or "").strip()[:200]
    now_utc = datetime.now(timezone.utc)
    updates = {
        "failed": True,
        "failed_at": now_utc,
        "failed_date": _today_iso(),
        "refund_amount": refund,
        "refund_mode": mode,
        "refund_note": note,
        "remaining_due_cancelled": max(info["due"] - info["paid"], 0),
        "updated_at": now_utc,
    }
    try:
        tickets_col.update_one({"_id": oid}, {"$set": updates})
    except PyMongoError:
        logger.exception("Could not mark ticket failed")
        return _json_error("Ticket fail mark nahi hua.", 500)
    doc.update(updates)
    return jsonify({
        "success": True,
        "message": "Ticket fail mark hua. Rs. %s return + due cancel." % _inr(refund),
        "ticket": _serialize_ticket(doc),
    })


@app.route("/api/tickets/<ticket_id>/unfail", methods=["POST"])
@login_required
@csrf_protected
def api_unfail_ticket(user, ticket_id):
    """Fail galti se laga ho to undo — accepted due wapas waisa hi rahega."""
    try:
        oid = ObjectId(ticket_id)
    except (InvalidId, TypeError):
        return _json_error("Invalid ticket id.", 400)
    doc = tickets_col.find_one({"_id": oid})
    if doc is None:
        return _json_error("Ticket not found.", 404)
    if doc.get("user_id") != str(user["_id"]) and user.get("role") != "admin":
        return _json_error("Is ticket ko update karne ki permission nahi hai.", 403)
    try:
        tickets_col.update_one({"_id": oid}, {
            "$unset": {
                "failed": "", "failed_at": "", "failed_date": "",
                "refund_amount": "", "refund_mode": "", "refund_note": "",
                "remaining_due_cancelled": "",
            },
            "$set": {"updated_at": datetime.now(timezone.utc)},
        })
    except PyMongoError:
        logger.exception("Could not undo ticket fail")
        return _json_error("Fail undo nahi hua.", 500)
    updated = tickets_col.find_one({"_id": oid})
    return jsonify({"success": True, "message": "Fail undo ho gaya.", "ticket": _serialize_ticket(updated)})


@app.route("/api/revenue/export", methods=["POST"])
@login_required
@csrf_protected
def api_export_revenue_pdf(user):
    """Revenue tab ka A4 hisab-kitab PDF (do hisse: main date + back date)."""
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "today").strip().lower()
    label = str(data.get("label") or "").strip()
    back_date = _valid_iso(data.get("back_date")) or _yesterday_iso()
    if mode == "all":
        main_date = None
        label = label or "All Days"
    else:
        main_date = _valid_iso(data.get("date")) or _today_iso()
        label = label or main_date
    try:
        docs = list(tickets_col.find({"user_id": str(user["_id"])}))
        dues = list(due_payments_col.find({"user_id": str(user["_id"])}))
    except PyMongoError:
        logger.exception("Could not load tickets for revenue export")
        return _json_error("Hisab load nahi ho saka.", 500)
    if not docs:
        return _json_error("Ek bhi order nahi mila.", 404)
    try:
        buf = _build_revenue_pdf(docs, dues, main_date, back_date, label)
    except Exception:
        logger.exception("Revenue PDF generation failed")
        return _json_error("Revenue PDF ban nahi paayi.", 500)
    safe = label.strip().replace("\\", "-").replace("/", "-").replace(":", "-").replace("(", "").replace(")", "")
    fname = "Revenue-%s.pdf" % (safe or "All")
    return send_file(buf, mimetype="application/pdf", download_name=fname, as_attachment=True, max_age=0)


# ---------------------------------------------------------------- Chat (login ke baad)
_CHAT_IMAGE_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


def _serialize_chat_msg(doc):
    return {
        "id": str(doc["_id"]),
        "user_id": doc.get("user_id", ""),
        "username": doc.get("username", ""),
        "text": doc.get("text", ""),
        "image": bool(doc.get("image_key")),
        "image_id": str(doc["_id"]) if doc.get("image_key") else "",
        "img_url": f"/api/chat/images/{doc['_id']}" if doc.get("image_key") else "",
        "ts": doc.get("ts"),
    }


@app.route("/api/chat/messages", methods=["GET"])
@login_required
def api_chat_messages(user):
    since = (request.args.get("since") or "").strip()
    limit = min(int(request.args.get("limit") or 50), 100)
    filt = {}
    if since:
        try:
            filt["_id"] = {"$gt": ObjectId(since)}
        except (InvalidId, TypeError):
            filt = {}
    msgs = list(chat_col.find(filt).sort("_id", -1).limit(limit))
    msgs.reverse()
    return jsonify({
        "success": True,
        "me_id": str(user["_id"]),
        "me": user.get("username", ""),
        "messages": [_serialize_chat_msg(m) for m in msgs],
    })


@app.route("/api/chat/messages", methods=["POST"])
@login_required
@csrf_protected
def api_chat_send(user):
    data = request.get_json(silent=True) or request.form
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"success": False, "error": "Kuch likh ke bhejo."}), 400
    if len(text) > 2000:
        return jsonify({"success": False, "error": "Message 2000 characters se chhota hona chahiye."}), 400
    doc = {
        "user_id": str(user["_id"]),
        "username": user.get("username", ""),
        "text": text,
        "ts": datetime.now(timezone.utc),
    }
    try:
        result = chat_col.insert_one(doc)
    except PyMongoError:
        logger.exception("Could not save chat message")
        return jsonify({"success": False, "error": "Message bheja nahi ja saka."}), 500
    doc["_id"] = result.inserted_id
    return jsonify({"success": True, "message": "Bhej diya.", "msg": _serialize_chat_msg(doc)}), 201


@app.route("/api/chat/messages/history", methods=["DELETE"])
@login_required
@csrf_protected
def api_chat_clear_history(user):
    if user.get("role") != "admin":
        return _json_error("Sirf admin hi purana chat clear kar sakta hai.", 403)
    ist = timezone(timedelta(hours=5, minutes=30))
    today_start = datetime.now(ist).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        result = chat_col.delete_many({"ts": {"$lt": today_start}})
    except PyMongoError:
        logger.exception("Could not clear chat history")
        return _json_error("Purana chat clear nahi hua.", 500)
    return jsonify({
        "success": True,
        "deleted": result.deleted_count,
        "message": "Purana chat clear ho gaya. Aaj ke messages safe hain.",
    })


@app.route("/api/chat/images", methods=["POST"])
@login_required
@csrf_protected
def api_chat_image(user):
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"success": False, "error": "Image file chahiye."}), 400
    fname = (file.filename or "").lower()
    ext = fname.rsplit(".", 1)[-1] if "." in fname else ""
    ct = _CHAT_IMAGE_TYPES.get(ext)
    if ct is None:
        return jsonify({"success": False, "error": "Sirf PNG, JPG, GIF, WEBP bhej sakte ho."}), 400
    data = file.read()
    if not data:
        return jsonify({"success": False, "error": "Image khali hai."}), 400
    if len(data) > 5 * 1024 * 1024:
        return jsonify({"success": False, "error": "Image 5MB se bada hai."}), 400
    doc = {
        "user_id": str(user["_id"]),
        "username": user.get("username", ""),
        "text": "",
        "image_key": None,
        "image_ct": ct,
        "ts": datetime.now(timezone.utc),
    }
    try:
        result = chat_col.insert_one(doc)
        key = f"chat/{result.inserted_id}{('.' + ext) if ext else ''}"
        b2.upload_bytes(data, key, ct)
        chat_col.update_one({"_id": result.inserted_id}, {"$set": {"image_key": key}})
    except B2Error as exc:
        logger.error("Could not upload chat image: %s", exc)
        return jsonify({"success": False, "error": "Image upload nahi hui."}), exc.status_code
    except PyMongoError:
        logger.exception("Could not save chat image")
        return jsonify({"success": False, "error": "Image save nahi ho saki."}), 500
    doc["_id"] = result.inserted_id
    doc["image_key"] = key
    return jsonify({"success": True, "message": "Image bhej di.", "msg": _serialize_chat_msg(doc)}), 201


@app.route("/api/chat/images/<message_id>", methods=["GET"])
@login_required
def api_chat_image_get(user, message_id):
    try:
        oid = ObjectId(message_id)
    except (InvalidId, TypeError):
        return _json_error("Invalid image id.", 400)
    doc = chat_col.find_one({"_id": oid})
    if doc is None or not doc.get("image_key"):
        return _json_error("Image nahi mili.", 404)
    try:
        data = b2.get_object_bytes(doc["image_key"])
    except B2Error as exc:
        logger.error("Could not fetch chat image %s: %s", doc["image_key"], exc)
        return _json_error(exc.message, exc.status_code)
    return send_file(io.BytesIO(data), mimetype=doc.get("image_ct", "image/jpeg"),
                     download_name="chat_image", max_age=3600)


# ---------------------------------------------------------------- Voice group call (WebRTC mesh via polling signals)
def _sig_ser(s):
    return {
        "id": str(s["_id"]),
        "from": s.get("from", ""),
        "to": s.get("to", "*"),
        "kind": s.get("kind", ""),
        "payload": s.get("payload", {}),
    }


def _enqueue_call_signal(from_id, to_id, kind, payload):
    doc = {
        "room": _CALL_ROOM,
        "from": from_id,
        "to": to_id or "*",
        "kind": kind,
        "payload": payload,
        "ts": time.time(),
    }
    try:
        call_signals_col.insert_one(doc)
        if call_signals_col.count_documents({"room": _CALL_ROOM}) > 1000:
            to_drop = list(call_signals_col.find({"room": _CALL_ROOM}).sort("_id", 1).limit(400))
            if to_drop:
                call_signals_col.delete_many({"_id": {"$in": [d["_id"] for d in to_drop]}})
    except PyMongoError:
        logger.exception("Could not store call signal")


def _prune_call_members():
    """Stale members (tub > 40s) hatao + sabko 'left' signal bhejo. Returns live members."""
    now = time.time()
    stale = list(call_members_col.find({"room": _CALL_ROOM, "last_seen": {"$lt": now - _CALL_TIMEOUT_SECONDS}}))
    for m in stale:
        call_members_col.delete_one({"_id": m["_id"]})
        _enqueue_call_signal(m["user_id"], "*", "left", {"user_id": m["user_id"], "username": m.get("username", "")})
    return list(call_members_col.find({"room": _CALL_ROOM}))


@app.route("/api/call/join", methods=["POST"])
@login_required
@csrf_protected
def api_call_join(user):
    uid = str(user["_id"])
    uname = user.get("username", "")
    now = time.time()
    try:
        call_members_col.update_one(
            {"user_id": uid, "room": _CALL_ROOM},
            {"$set": {"username": uname, "last_seen": now}},
            upsert=True,
        )
    except PyMongoError:
        logger.exception("Could not join call")
        return _json_error("Call join nahi ho saka.", 500)

    members = _prune_call_members()
    others = [{"user_id": m["user_id"], "username": m.get("username", "")} for m in members if m["user_id"] != uid]
    recent = list(call_signals_col.find({"room": _CALL_ROOM}).sort("_id", -1).limit(30))
    recent.reverse()
    return jsonify({
        "success": True,
        "me": {"user_id": uid, "username": uname},
        "participants": others,
        "signals": [_sig_ser(s) for s in recent],
        "since": str(recent[-1]["_id"]) if recent else "",
    })


@app.route("/api/call/state", methods=["GET"])
@login_required
def api_call_state(user):
    uid = str(user["_id"])
    since = (request.args.get("since") or "").strip()
    now = time.time()
    try:
        call_members_col.update_one(
            {"user_id": uid, "room": _CALL_ROOM},
            {"$set": {"username": user.get("username", ""), "last_seen": now}},
            upsert=True,
        )
    except PyMongoError:
        logger.exception("Could not touch call member")
        return _json_error("Call state update nahi hua.", 500)

    members = _prune_call_members()
    others = [{"user_id": m["user_id"], "username": m.get("username", "")} for m in members if m["user_id"] != uid]

    filt = {"room": _CALL_ROOM}
    if since:
        try:
            filt["_id"] = {"$gt": ObjectId(since)}
        except (InvalidId, TypeError):
            filt = {"room": _CALL_ROOM}

    rows = list(call_signals_col.find(filt).sort("_id", -1).limit(100))
    rows.reverse()
    last_id = ""
    if rows:
        last_id = str(rows[-1]["_id"])
    elif since:
        last_id = since
    # garantee monotonic since: newest existing marker
    if not last_id:
        newest = call_signals_col.find_one({"room": _CALL_ROOM}, sort=[("_id", -1)])
        if newest:
            last_id = str(newest["_id"])

    return jsonify({
        "success": True,
        "participants": others,
        "signals": [_sig_ser(s) for s in rows],
        "since": last_id,
    })


@app.route("/api/call/signal", methods=["POST"])
@login_required
@csrf_protected
def api_call_signal(user):
    data = request.get_json(silent=True) or request.form
    to_uid = (data.get("to") or "*").strip()
    kind = (data.get("kind") or "").strip()
    payload = data.get("payload") or {}
    if kind not in ("offer", "answer", "ice", "left"):
        return _json_error("Signal type galat hai.", 400)
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = {"value": payload}
    _enqueue_call_signal(str(user["_id"]), to_uid, kind, payload)
    return jsonify({"success": True, "message": "Signal bhej diya."})


@app.route("/api/call/leave", methods=["POST"])
@login_required
@csrf_protected
def api_call_leave(user):
    uid = str(user["_id"])
    doc = call_members_col.find_one_and_delete({"user_id": uid, "room": _CALL_ROOM})
    _enqueue_call_signal(uid, "*", "left", {"user_id": uid, "username": user.get("username", "")})
    return jsonify({"success": True, "message": "Call chhoda."})


@app.route("/api/fresh-ids", methods=["GET"])
@login_required
def api_list_fresh_ids(user):
    docs = fresh_ids_col.find({}).sort("created_at", -1)
    return jsonify({"success": True, "fresh_ids": [_serialize_fresh_id(d) for d in docs]})


@app.route("/api/fresh-ids", methods=["POST"])
@login_required
@csrf_protected
def api_add_fresh_id(user):
    data = request.get_json(silent=True) or request.form
    uid_val = (data.get("user_id_value") or "").strip()
    password = (data.get("password") or "").strip()
    owner = (data.get("owner") or "").strip()
    if not uid_val or not password:
        return jsonify({"success": False, "error": "User ID aur Password dono daalein."}), 400
    default_owner = (user.get("emp") or {}).get("full_name") or user.get("username", "")
    doc = {
        "user_id_value": uid_val,
        "password": password,
        "owner": owner or default_owner,
        "created_by": str(user["_id"]),
        "created_at": datetime.now(timezone.utc),
    }
    try:
        result = fresh_ids_col.insert_one(doc)
    except PyMongoError:
        logger.exception("Could not save fresh id")
        return jsonify({"success": False, "error": "ID save nahi ho payi."}), 500
    doc["_id"] = result.inserted_id
    return jsonify({"success": True, "message": "ID add ho gayi.", "fresh_id": _serialize_fresh_id(doc)}), 201


@app.route("/api/fresh-ids/<fresh_id>", methods=["DELETE"])
@login_required
@csrf_protected
def api_delete_fresh_id(user, fresh_id):
    try:
        oid = ObjectId(fresh_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Invalid id."}), 400
    doc = fresh_ids_col.find_one({"_id": oid})
    if doc is None:
        return jsonify({"success": False, "error": "ID not found."}), 404
    if doc.get("created_by") != str(user["_id"]) and user.get("role") != "admin":
        return jsonify({"success": False, "error": "Is ID ko delete karne ki permission nahi hai."}), 403
    try:
        fresh_ids_col.delete_one({"_id": oid})
    except PyMongoError:
        logger.exception("Could not delete fresh id")
        return jsonify({"success": False, "error": "ID delete nahi ho payi."}), 500
    return jsonify({"success": True, "message": "ID deleted."})


@app.route("/api/fresh-ids/bulk", methods=["POST"])
@login_required
@csrf_protected
def api_bulk_add_fresh_ids(user):
    data = request.get_json(silent=True) or request.form
    raw_ids = (data.get("ids") or "")
    password = (data.get("password") or "").strip()
    owner = (data.get("owner") or "").strip()
    id_list = [x.strip() for x in raw_ids.replace(",", "\n").splitlines() if x.strip()]
    if not id_list or not password:
        return jsonify({"success": False, "error": "Kam se kam ek User ID aur common Password daalein."}), 400
    default_owner = (user.get("emp") or {}).get("full_name") or user.get("username", "")
    owner_val = owner or default_owner
    created = []
    for uid_val in id_list:
        if fresh_ids_col.find_one({"user_id_value": uid_val}):
            continue
        doc = {
            "user_id_value": uid_val,
            "password": password,
            "owner": owner_val,
            "created_by": str(user["_id"]),
            "created_at": datetime.now(timezone.utc),
        }
        try:
            result = fresh_ids_col.insert_one(doc)
        except PyMongoError:
            logger.exception("Could not save bulk fresh id")
            continue
        doc["_id"] = result.inserted_id
        created.append(_serialize_fresh_id(doc))
    return jsonify({
        "success": True,
        "message": f"{len(created)} ID(s) add ho gayi.",
        "fresh_ids": created,
    }), 201 if created else 200


@app.route("/notepad")
@login_required
def notepad_page(user):
    return render_template("notepad.html", user=user)


@app.route("/bulk-id")
def bulk_id_page():
    return render_template("bulk_id.html")


@app.route("/dashboard")
@login_required
def dashboard(user):
    return render_template("dashboard.html", user=user)


_NOTEPAD_STATE_ID = "board"


def _note_coord(value, default):
    """Notepad board par note ki position (canvas ka 0-100 percent)."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return float(default)
    if num != num or num in (float("inf"), float("-inf")):
        return float(default)
    return round(max(0.0, min(100.0, num)), 3)


def _note_iso(dt):
    if not isinstance(dt, datetime):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().isoformat()


def _notepad_selection():
    try:
        doc = notepad_state_col.find_one({"_id": _NOTEPAD_STATE_ID}) or {}
    except PyMongoError:
        logger.warning("Could not read notepad selection", exc_info=True)
        return None
    sel = doc.get("selection") or None
    if not sel or not sel.get("note_id"):
        return None
    return sel


def _selection_json(sel):
    if not sel:
        return None
    return {
        "note_id": str(sel.get("note_id") or ""),
        "by": sel.get("by", ""),
        "by_id": sel.get("by_id", ""),
        "at": _note_iso(sel.get("at")),
    }


def _clear_notepad_selection(note_id=None):
    if note_id is not None:
        sel = _notepad_selection()
        if not sel or str(sel.get("note_id") or "") != str(note_id):
            return
    try:
        notepad_state_col.update_one(
            {"_id": _NOTEPAD_STATE_ID}, {"$unset": {"selection": ""}}
        )
    except PyMongoError:
        logger.warning("Could not clear notepad selection", exc_info=True)


def _serialize_note(doc, user, index=0):
    author_id = doc.get("author_id", "")
    return {
        "id": str(doc["_id"]),
        "author": doc.get("author_name", ""),
        "author_id": author_id,
        "text": doc.get("text", ""),
        "x": _note_coord(doc.get("x"), 4 + (index % 3) * 26),
        "y": _note_coord(doc.get("y"), 6 + (index % 4) * 14),
        "created_at": _note_iso(doc.get("created_at")),
        "edited": bool(doc.get("edited_by")),
        "edited_by": doc.get("edited_by", ""),
        "mine": author_id == str((user or {}).get("_id", "")),
    }


@app.route("/api/notepad", methods=["GET"])
def api_get_notepad():
    user = get_current_user()
    if user is None:
        return jsonify({"success": False, "error": "login-required"}), 401
    docs = list(notes_col.find({}).sort("created_at", ASCENDING).limit(500))
    sel = _notepad_selection()
    if sel:
        known_ids = {str(d["_id"]) for d in docs}
        if str(sel.get("note_id") or "") not in known_ids:
            _clear_notepad_selection()
            sel = None
    return jsonify({
        "success": True,
        "me_id": str(user["_id"]),
        "notes": [_serialize_note(d, user, i) for i, d in enumerate(docs)],
        "selection": _selection_json(sel),
    })


@app.route("/api/notepad", methods=["POST"])
@csrf_protected
def api_save_notepad():
    user = get_current_user()
    if user is None:
        return jsonify({"success": False, "error": "login-required"}), 401
    data = request.get_json(silent=True) or request.form
    text = (data.get("text") or data.get("content") or "").strip()
    if not text:
        return jsonify({"success": False, "error": "Kuch likho."}), 400
    if len(text) > 2000:
        return jsonify({"success": False, "error": "2000 characters se chhota rakho."}), 400
    doc = {
        "author_id": str(user["_id"]),
        "author_name": user.get("username", ""),
        "text": text,
        "x": _note_coord(data.get("x"), 6),
        "y": _note_coord(data.get("y"), 8),
        "created_at": datetime.now(timezone.utc),
    }
    try:
        result = notes_col.insert_one(doc)
    except PyMongoError:
        logger.exception("Could not save note")
        return jsonify({"success": False, "error": "Note save nahi hua."}), 500
    doc["_id"] = result.inserted_id
    return jsonify({"success": True, "note": _serialize_note(doc, user)}), 201


@app.route("/api/notepad/<note_id>", methods=["PUT"])
@csrf_protected
def api_edit_notepad(note_id):
    user = get_current_user()
    if user is None:
        return jsonify({"success": False, "error": "login-required"}), 401
    data = request.get_json(silent=True) or request.form
    has_text = "text" in data
    has_pos = "x" in data or "y" in data
    if not has_text and not has_pos:
        return jsonify({"success": False, "error": "Kuch badalne ke liye bhejo."}), 400
    update = {}
    if has_text:
        text = (data.get("text") or "").strip()
        if not text:
            return jsonify({"success": False, "error": "Kuch likho."}), 400
        if len(text) > 2000:
            return jsonify({"success": False, "error": "2000 characters se chhota rakho."}), 400
        update.update({
            "text": text,
            "edited_by": user.get("username", ""),
            "updated_at": datetime.now(timezone.utc),
        })
    if "x" in data:
        update["x"] = _note_coord(data.get("x"), 6)
    if "y" in data:
        update["y"] = _note_coord(data.get("y"), 8)
    try:
        oid = ObjectId(note_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Galat note id."}), 400
    try:
        result = notes_col.update_one({"_id": oid}, {"$set": update})
        if not result.matched_count:
            return jsonify({"success": False, "error": "Note nahi mila."}), 404
        doc = notes_col.find_one({"_id": oid})
    except PyMongoError:
        logger.exception("Could not edit note")
        return jsonify({"success": False, "error": "Edit nahi hua."}), 500
    if not doc:
        return jsonify({"success": False, "error": "Note nahi mila."}), 404
    return jsonify({"success": True, "note": _serialize_note(doc, user)})


@app.route("/api/notepad/<note_id>", methods=["DELETE"])
@csrf_protected
def api_delete_notepad(note_id):
    user = get_current_user()
    if user is None:
        return jsonify({"success": False, "error": "login-required"}), 401
    try:
        oid = ObjectId(note_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Galat note id."}), 400
    try:
        notes_col.delete_one({"_id": oid})
        _clear_notepad_selection(note_id)
    except PyMongoError:
        logger.exception("Could not delete note")
        return jsonify({"success": False, "error": "Delete nahi hua."}), 500
    return jsonify({"success": True})


@app.route("/api/notepad/select", methods=["POST"])
@csrf_protected
def api_select_notepad():
    user = get_current_user()
    if user is None:
        return jsonify({"success": False, "error": "login-required"}), 401
    data = request.get_json(silent=True) or request.form
    note_id = str(data.get("note_id") or "").strip()
    if not note_id:
        _clear_notepad_selection()
        return jsonify({"success": True, "selection": None})
    try:
        oid = ObjectId(note_id)
    except (InvalidId, TypeError):
        return jsonify({"success": False, "error": "Galat note id."}), 400
    try:
        if not notes_col.find_one({"_id": oid}, {"_id": 1}):
            return jsonify({"success": False, "error": "Note nahi mila."}), 404
        sel = {
            "note_id": note_id,
            "by": user.get("username", ""),
            "by_id": str(user["_id"]),
            "at": datetime.now(timezone.utc),
        }
        notepad_state_col.update_one(
            {"_id": _NOTEPAD_STATE_ID}, {"$set": {"selection": sel}}, upsert=True
        )
    except PyMongoError:
        logger.exception("Could not save notepad selection")
        return jsonify({"success": False, "error": "Selection save nahi hui."}), 500
    return jsonify({"success": True, "selection": _selection_json(sel)})


# ---------------------------------------------------------------- CLI command
@app.cli.command("create-admin")
@click.argument("username")
@click.argument("password")
@click.option("--email", default="", help="Optional email for the admin account.")
def create_admin_command(username, password, email):
    """Create an admin user from the terminal, e.g.:
    flask --app app create-admin prakashadmin StrongPass123 --email admin@prakashtravel.com
    """
    if len(password) < 4:
        click.echo("Error: password must be at least 4 characters.")
        raise SystemExit(1)
    if users_col.find_one({"username": username}):
        click.echo("Error: username already exists.")
        raise SystemExit(1)
    users_col.insert_one(
        {
            "username": username,
            "email": (email or f"{username}@prakashtravel.local").lower(),
            "password_hash": generate_password_hash(password),
            "role": "admin",
            "created_at": datetime.now(timezone.utc),
        }
    )
    click.echo(f"Admin user '{username}' created.")


# ---------------------------------------------------------------- Error handlers
def _render_error(status, message, details=""):
    if request.path.startswith("/admin/api"):
        return jsonify({"success": False, "error": message, "details": details}), status
    return render_template("error.html", status=status, message=message, app_name=Config.APP_NAME), status


@app.errorhandler(403)
def forbidden_handler(exc):
    return _render_error(403, "Access denied. You must be an admin to open this page.")


@app.errorhandler(404)
def not_found_handler(exc):
    return _render_error(404, "Page not found.")


@app.errorhandler(413)
def too_large_handler(exc):
    return _render_error(
        413,
        f"File too large. Maximum allowed size is {Config.MAX_PDF_SIZE_MB} MB.",
    )


@app.errorhandler(500)
def server_error_handler(exc):
    logger.exception("Unhandled server error")
    return _render_error(500, "Something went wrong on the server. Please try again.")


@app.errorhandler(RequestEntityTooLarge)
def entity_too_large_handler(exc):
    return _render_error(
        413,
        f"File too large. Maximum allowed size is {Config.MAX_PDF_SIZE_MB} MB.",
    )


# ---------------------------------------------------------------- Security headers
@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


# ---------------------------------------------------------------- Warm-up (non-blocking)
try:
    import threading as _threading

    _threading.Thread(target=_warm_mongo_background, daemon=True).start()
except Exception:
    pass


# ---------------------------------------------------------------- Entry point
if __name__ == "__main__":
    _prime_mongo()
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "false").strip().lower() in ("1", "true", "yes", "on")
    app.run(host="0.0.0.0", port=port, debug=debug, threaded=True)
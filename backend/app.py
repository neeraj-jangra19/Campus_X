"""CampusX backend: Flask + MongoDB.

Serves the REST API under /api, protected media under /media and (for convenience)
the frontend pages from ../frontend, so the whole project runs with one command:
    python app.py   ->   http://127.0.0.1:5000
"""
import os, re, json, time, queue, threading, hashlib, secrets, smtplib, logging, io
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, Response, request, jsonify, session, send_from_directory, redirect, abort
from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass

import cloudinary
import cloudinary.uploader
import cloudinary.utils
from cloudinary.exceptions import Error as CloudinaryError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("campusx")

# --------------------------------------------------------------------------- config
BASE = Path(__file__).resolve().parent
FRONTEND_DIR = Path(os.getenv("FRONTEND_DIR", BASE.parent / "frontend"))
MONGO_URI = os.getenv("MONGO_URI", "mongodb://127.0.0.1:27017")
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "campusx")
cloudinary.config(secure=True)
mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
mongo_db = mongo_client[MONGO_DB_NAME]
UPLOADS = Path(os.getenv("UPLOAD_DIR", BASE / "uploads"))
KYC_DIR, PROFILE_DIR = UPLOADS / "kyc", UPLOADS / "profiles"
for d in (KYC_DIR, PROFILE_DIR):
    d.mkdir(parents=True, exist_ok=True)

def _secret_key():
    key = os.getenv("SECRET_KEY", "").strip()
    if key:
        return key
    f = BASE / ".secret_key"
    if f.exists():
        return f.read_text().strip()
    key = secrets.token_hex(32)
    f.write_text(key)
    try:
        os.chmod(f, 0o600)
    except OSError:
        pass
    return key

app = Flask(__name__, static_folder=None)
app.secret_key = _secret_key()
app.config.update(
    MAX_CONTENT_LENGTH=18 * 1024 * 1024,
    SESSION_COOKIE_NAME="campusx_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    RATE_LIMIT=os.getenv("RATE_LIMIT", "true").lower() == "true",
)
ALLOWED_ORIGINS = {o.strip() for o in os.getenv(
    "FRONTEND_ORIGINS", "http://127.0.0.1:5500,http://localhost:5500").split(",") if o.strip()}

MAX_KYC = 5 * 1024 * 1024
MAX_PHOTO = 5 * 1024 * 1024
STATIC_EXT = {"html", "css", "js", "png", "jpg", "jpeg", "webp", "svg", "ico", "woff", "woff2"}

GENDERS = {"male": "Male", "female": "Female", "non-binary": "Non-binary", "prefer-not": "Prefer not to say"}
YEARS = {"1": "1st Year", "2": "2nd Year", "3": "3rd Year", "4": "4th Year", "masters": "Master's"}
RESIDENCE = {"hosteller": "Hosteller", "day-scholar": "Day Scholar"}
RELIGIONS = {"", "hindu", "muslim", "christian", "sikh", "buddhist", "jain", "other", "prefer-not"}
KYC_COURSES = {"cs", "eng", "bus", "arts", "sci", "other"}
KYC_YEARS = {"1", "2", "3", "4", "grad"}
QUESTIONS = ["What's something you're always up for?",
             "What's your perfect college day?",
             "What's something you want to try this year?"]
MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "pdf": "application/pdf"}
MEDIA_URL_TTL = 10 * 60

# ------------------------------------------------------------------------- database
@contextmanager
def db():
    yield mongo_db

def allocate_id(c, collection):
    return c.counters.find_one_and_update(
            {"_id": collection}, {"$inc": {"seq": 1}}, upsert=True,
            return_document=ReturnDocument.AFTER)["seq"]

def insert(c, collection, values):
    values = dict(values)
    if "id" not in values:
        values["id"] = allocate_id(c, collection)
    values["_id"] = values["id"]
    c[collection].insert_one(values)
    return values["id"]

class MediaStorageError(Exception):
    pass

def upload_media(data, category, uid, kind):
    config = cloudinary.config()
    if not (config.cloud_name and config.api_key and config.api_secret):
        raise MediaStorageError("Cloudinary is not configured. Set CLOUDINARY_URL in backend/.env.")
    resource_type = "raw" if kind == "pdf" else "image"
    public_id = f"campusx/{category}/{uid}/{secrets.token_hex(16)}"
    if resource_type == "raw":
        public_id += f".{kind}"
    stream = io.BytesIO(data)
    stream.name = f"{category}-{uid}.{kind}"
    try:
        result = cloudinary.uploader.upload(stream, public_id=public_id, resource_type=resource_type,
            type="authenticated", overwrite=False, use_filename=False, unique_filename=False,
            tags=["campusx", category])
    except CloudinaryError as exc:
        log.exception("Cloudinary upload failed.")
        raise MediaStorageError("Cloudinary upload failed. Please try again.") from exc
    return {"public_id": result["public_id"], "secure_url": result["secure_url"],
            "resource_type": resource_type, "delivery_type": "authenticated",
            "format": result.get("format") or kind}

def delete_media(asset):
    if not isinstance(asset, dict) or not asset.get("public_id"):
        return
    try:
        result = cloudinary.uploader.destroy(asset["public_id"],
            resource_type=asset.get("resource_type", "image"),
            type=asset.get("delivery_type", "authenticated"), invalidate=True)
    except CloudinaryError:
        log.exception("Cloudinary asset deletion failed for %s.", asset["public_id"])
        return
    if result.get("result") not in {"ok", "not found"}:
        log.error("Cloudinary did not delete asset %s: %s", asset["public_id"], result.get("result"))

def cleanup_media_reference(reference, legacy_directory):
    if isinstance(reference, dict):
        delete_media(reference)
    elif isinstance(reference, str):
        if Path(reference).name != reference:
            log.error("Refusing to delete invalid legacy media path.")
            return
        try:
            (legacy_directory / reference).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log.exception("Could not remove legacy media file %s.", reference)

def private_media_url(asset):
    return cloudinary.utils.private_download_url(
        asset["public_id"], asset.get("format"),
        resource_type=asset.get("resource_type", "image"),
        type=asset.get("delivery_type", "authenticated"),
        attachment=False,
        expires_at=int(time.time()) + MEDIA_URL_TTL)

def init_db():
    c = mongo_db
    c.users.create_index([("email", ASCENDING)], unique=True)
    c.admins.create_index([("email", ASCENDING)], unique=True)
    c.kyc.create_index([("user_id", ASCENDING)], unique=True)
    c.profiles.create_index([("user_id", ASCENDING)], unique=True)
    c.likes.create_index([("from_user", ASCENDING), ("to_user", ASCENDING)], unique=True)
    c.passes.create_index([("from_user", ASCENDING), ("to_user", ASCENDING)], unique=True)
    c.connections.create_index([("user_a", ASCENDING), ("user_b", ASCENDING)], unique=True)
    c.messages.create_index([("sender_id", ASCENDING), ("receiver_id", ASCENDING), ("id", ASCENDING)])
    c.messages.create_index([("receiver_id", ASCENDING), ("sender_id", ASCENDING), ("read_at", ASCENDING)])
    c.password_resets.create_index([("token_hash", ASCENDING)], unique=True)
    c.reports.create_index([("reporter_id", ASCENDING), ("reported_id", ASCENDING)], unique=True)
    email = os.getenv("ADMIN_EMAIL", "admin@campusx.local").strip().lower()
    name = os.getenv("ADMIN_NAME", "CampusX Administrator")
    pw = os.getenv("ADMIN_PASSWORD", "campusX@2026")
    row = c.admins.find_one({"email": email})
    if not row:
        insert(c, "admins", {"name": name, "email": email, "password_hash": generate_password_hash(pw)})
    else:
        changes = {"name": name}
        if not check_password_hash(row["password_hash"], pw):
            changes["password_hash"] = generate_password_hash(pw)
        c.admins.update_one({"_id": row["_id"]}, {"$set": changes})
    if os.getenv("ADMIN_PASSWORD", "campusX@2026") == "campusX@2026":
        log.warning("Admin is using the default password. Change ADMIN_PASSWORD in .env before real use.")

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

# ------------------------------------------------------------------------- helpers
def ok(**kw):
    return jsonify(success=True, **kw)

def fail(message, code=400, **kw):
    return jsonify(success=False, message=message, **kw), code

_hits = {}
def allowed(key, limit, window):
    """Tiny in-memory rate limiter. Returns False when the limit is exceeded."""
    if not app.config["RATE_LIMIT"]:
        return True
    t = time.time()
    q = [x for x in _hits.get(key, []) if t - x < window]
    if len(q) >= limit:
        _hits[key] = q
        return False
    q.append(t)
    _hits[key] = q
    return True

def clean(v, n):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v if v is not None else "")).strip()[:n]

def sniff(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n": return "png"
    if data[:3] == b"\xff\xd8\xff": return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP": return "webp"
    if data[:5] == b"%PDF-": return "pdf"
    return None

def read_upload(f, limit, kinds):
    """Return (bytes, kind) or (None, error message). File type comes from the content, not the name."""
    data = f.read(limit + 1)
    if not data:
        return None, "The uploaded file is empty."
    if len(data) > limit:
        return None, f"File must be under {limit // (1024 * 1024)} MB."
    kind = sniff(data)
    if kind not in kinds:
        return None, "Unsupported file type."
    return data, kind

def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    with db() as c:
        r = c.users.find_one({"id": uid}, {"_id": 0, "id": 1, "full_name": 1, "email": 1, "status": 1})
    if not r:
        session.pop("uid", None)
    return dict(r) if r else None

def login_required(fn):
    @wraps(fn)
    def w(*a, **k):
        u = current_user()
        if not u:
            return fail("Please log in first.", 401)
        request.user = u
        return fn(*a, **k)
    return w

def verified_required(fn):
    @wraps(fn)
    def w(*a, **k):
        u = current_user()
        if not u:
            return fail("Please log in first.", 401)
        if u["status"] != "verified":
            return fail("Your college ID has not been verified yet.", 403)
        request.user = u
        return fn(*a, **k)
    return w

def admin_required(fn):
    @wraps(fn)
    def w(*a, **k):
        aid = session.get("aid")
        if not aid:
            return fail("Admin login required.", 401)
        with db() as c:
            if not c.admins.find_one({"id": aid}, {"_id": 1}):
                session.pop("aid", None)
                return fail("Admin login required.", 401)
        return fn(*a, **k)
    return w

def valid_identifier(s):
    if not (3 <= len(s) <= 120) or re.search(r"\s", s):
        return False
    if "@" in s:
        return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", s))
    return bool(re.fullmatch(r"[A-Za-z0-9._\-/]+", s))

# ---------------------------------------------------------- profile + recommendation
STOP = set("a an and are as at be but by for from has have i if in is it its me my of on or so that the this to was we with you your am im".split())

def tokens(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 1 and w not in STOP}

def score(me, other):
    """Score(A,B) = min(|TA∩TB| / |TA∪TB| + 0.12[same course] + 0.05[same year], 1)"""
    ta = tokens((me["hobbies"] or "") + " " + (me["bio"] or ""))
    tb = tokens((other["hobbies"] or "") + " " + (other["bio"] or ""))
    union = ta | tb
    s = len(ta & tb) / len(union) if union else 0.0
    if (me["course"] or "").strip().lower() and (me["course"] or "").strip().lower() == (other["course"] or "").strip().lower():
        s += 0.12
    if (me["year"] or "") and me["year"] == other["year"]:
        s += 0.05
    return round(min(s, 1.0), 3)

def photo_list(row):
    photos = row["photos"] or []
    try:
        if isinstance(photos, str):
            photos = json.loads(photos)
        return [p for p in photos if p]
    except (TypeError, ValueError):
        return []

def profile_photo_url(uid, index):
    return f"/media/profile/{uid}/{index}"

def interests(row):
    out = []
    for h in (row["hobbies"] or "").split(","):
        h = h.strip()
        if h and h.lower() not in [x.lower() for x in out]:
            out.append(h[:30])
    return out[:12]

def public_profile(row, sc=None):
    qs = [row["q1"], row["q2"], row["q3"]]
    photos = photo_list(row)
    d = {
        "id": row["user_id"], "name": row["nickname"], "age": row["age"],
        "gender": GENDERS.get(row["gender"], row["gender"] or "-"),
        "height": row["height"] or "-", "course": row["course"] or "-",
        "year": YEARS.get(row["year"], row["year"] or "-"),
        "residence": RESIDENCE.get(row["hosteller"], row["hosteller"] or "-"),
        "hometown": row["hometown"] or "-", "interests": interests(row), "bio": row["bio"] or "",
        "prompts": [[QUESTIONS[i], a] for i, a in enumerate(qs) if a],
        "photos": [profile_photo_url(row["user_id"], i) for i in range(len(photos))],
    }
    if sc is not None:
        d["score"] = sc
    return d

def own_profile(row):
    d = public_profile(row)
    d["raw"] = {k: row[k] for k in ("nickname", "age", "gender", "course", "year", "height", "hometown",
                                    "hosteller", "religion", "hobbies", "bio")}
    d["raw"].update(question1=row["q1"], question2=row["q2"], question3=row["q3"])
    return d

def get_profile_row(c, uid):
    return c.profiles.find_one({"user_id": uid})

# --------------------------------------------------------------- request hooks
@app.before_request
def csrf_origin_check():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and origin != "null" and origin not in ALLOWED_ORIGINS \
                and urlparse(origin).netloc != request.host:
            return fail("Cross-site request blocked.", 403)

@app.after_request
def headers(resp):
    origin = request.headers.get("Origin")
    if origin in ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
        resp.headers["Vary"] = "Origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    if request.path.startswith(("/api/", "/media/")):
        resp.headers["Cache-Control"] = "no-store"
    elif request.path.endswith((".html", ".js", ".css")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.errorhandler(404)
def not_found(e):
    return fail("Not found.", 404) if request.path.startswith("/api/") else ("Not found", 404)

@app.errorhandler(405)
def bad_method(e):
    return fail("Method not allowed.", 405)

@app.errorhandler(413)
def too_big(e):
    return fail("Uploaded files are too large.", 413)

@app.errorhandler(500)
def server_error(e):
    log.exception("Unhandled error")
    return fail("Something went wrong on the server.", 500)

# -------------------------------------------------------------------------- auth
@app.get("/api/health")
def health():
    return ok(service="CampusX API", status="running")

@app.post("/api/signup")
def signup():
    d = request.get_json(silent=True) or {}
    if not allowed(f"signup:{request.remote_addr}", 10, 3600):
        return fail("Too many sign-ups from this network. Try again later.", 429)
    name = clean(d.get("fullName", d.get("full_name")), 80)
    ident = clean(d.get("email"), 120).lower()
    pw = str(d.get("password", ""))
    if len(name) < 2:
        return fail("Please enter your full name.")
    if not valid_identifier(ident):
        return fail("Enter a valid college email or college ID.")
    if len(pw) < 6:
        return fail("Password must contain at least 6 characters.")
    if len(pw) > 128:
        return fail("Password is too long.")
    try:
        with db() as c:
            uid = insert(c, "users", {"full_name": name, "email": ident,
                "password_hash": generate_password_hash(pw), "status": "kyc_pending", "created_at": now()})
    except DuplicateKeyError:
        return fail("This email / college ID is already registered.", 409)
    session.pop("uid", None)
    session.permanent = True
    session["uid"] = uid
    return ok(message="Account created. Please verify your college ID.", next="kyc.html"), 201

def next_page(u):
    """Where should this user go after logging in?"""
    with db() as c:
        k = c.kyc.find_one({"user_id": u["id"]}, {"_id": 0, "status": 1, "reason": 1})
        prof = get_profile_row(c, u["id"])
    if u["status"] == "verified":
        return ("dashboard.html" if prof else "profile.html"), None
    if not k:
        return "kyc.html", "Please upload your college ID to continue."
    if k["status"] == "rejected":
        return "kyc.html", "Your college ID was rejected" + (f": {k['reason']}" if k["reason"] else ".") + " Please upload it again."
    return None, "Your college ID is still being reviewed. Please check back soon."

@app.post("/api/login")
def login():
    d = request.get_json(silent=True) or {}
    ident = clean(d.get("email"), 120).lower()
    if not allowed(f"login:{request.remote_addr}:{ident}", 8, 600):
        return fail("Too many login attempts. Please wait a few minutes.", 429)
    with db() as c:
        u = c.users.find_one({"email": ident})
    if not u or not check_password_hash(u["password_hash"], str(d.get("password", ""))):
        return fail("Incorrect email / college ID or password.", 401)
    session.pop("uid", None)
    session.permanent = True
    session["uid"] = u["id"]
    nxt, msg = next_page(dict(u))
    return ok(status=u["status"], next=nxt, message=msg, user={"id": u["id"], "full_name": u["full_name"]})

@app.post("/api/logout")
def logout():
    session.pop("uid", None)
    return ok()

@app.get("/api/me")
@login_required
def me():
    u = request.user
    with db() as c:
        p = get_profile_row(c, u["id"])
        k = c.kyc.find_one({"user_id": u["id"]}, {"_id": 0, "status": 1, "reason": 1})
    return ok(user=u, kyc=k or {"status": "not_submitted"},
              profile=own_profile(p) if p else None)

# --------------------------------------------------------------------------- KYC
@app.post("/api/kyc")
@login_required
def kyc_submit():
    u = request.user
    if u["status"] == "verified":
        return fail("Your account is already verified.", 409)
    if not allowed(f"kyc:{u['id']}", 10, 3600):
        return fail("Too many attempts. Please try again later.", 429)
    f = {k: clean(request.form.get(k), 120) for k in ("fullName", "college", "studentId", "course", "year")}
    if not all(f.values()):
        return fail("Please complete all verification fields.")
    if f["course"] not in KYC_COURSES or f["year"] not in KYC_YEARS:
        return fail("Please select a valid course and year.")
    up = request.files.get("document") or request.files.get("file")
    if not up or not up.filename:
        return fail("Please upload your college ID.")
    data, kind = read_upload(up, MAX_KYC, {"png", "jpg", "pdf"})
    if data is None:
        return fail(kind if kind != "Unsupported file type." else "Please upload a PNG, JPG or PDF file.")
    original = secure_filename(up.filename)[:100] or f"id.{kind}"
    try:
        asset = upload_media(data, "kyc", u["id"], kind)
    except MediaStorageError as exc:
        return fail(str(exc), 503)
    with db() as c:
        dup = c.kyc.find_one({"college": {"$regex": f"^{re.escape(f['college'])}$", "$options": "i"},
                              "student_id": {"$regex": f"^{re.escape(f['studentId'])}$", "$options": "i"},
                              "user_id": {"$ne": u["id"]}, "status": {"$in": ["pending", "approved"]}},
                             {"_id": 1})
        if dup:
            delete_media(asset)
            return fail("This college ID is already linked to another account.", 409)
        old = c.kyc.find_one({"user_id": u["id"]}, {"stored_file": 1, "cloudinary_asset": 1})
        values = {"full_name": f["fullName"], "college": f["college"], "student_id": f["studentId"],
                  "course": f["course"], "year": f["year"], "original_file": original, "stored_file": None,
                  "cloudinary_asset": asset, "document_url": asset["secure_url"],
                  "status": "pending", "reason": None, "submitted_at": now(), "reviewed_at": None}
        if old:
            c.kyc.update_one({"user_id": u["id"]}, {"$set": values})
        else:
            insert(c, "kyc", {"user_id": u["id"], **values})
        c.users.update_one({"id": u["id"]}, {"$set": {"status": "kyc_pending"}})
    if old:
        if old.get("cloudinary_asset"):
            cleanup_media_reference(old["cloudinary_asset"], KYC_DIR)
        elif old.get("stored_file"):
            cleanup_media_reference(old["stored_file"], KYC_DIR)
    return ok(message="Verification submitted.", status="pending"), 201

@app.get("/api/kyc/status")
@login_required
def kyc_status():
    with db() as c:
        r = c.kyc.find_one({"user_id": request.user["id"]},
                           {"_id": 0, "status": 1, "reason": 1, "submitted_at": 1, "reviewed_at": 1})
    return ok(**(r or {"status": "not_submitted"}))

# -------------------------------------------------------------------------- admin
@app.post("/api/admin/login")
def admin_login():
    d = request.get_json(silent=True) or {}
    email = clean(d.get("email"), 120).lower()
    if not allowed(f"admin:{request.remote_addr}", 8, 600):
        return fail("Too many login attempts. Please wait a few minutes.", 429)
    with db() as c:
        a = c.admins.find_one({"email": email})
    if not a or not check_password_hash(a["password_hash"], str(d.get("password", ""))):
        return fail("Invalid admin credentials.", 401)
    session.pop("aid", None)
    session.permanent = True
    session["aid"] = a["id"]
    return ok(admin_id=a["id"], name=a["name"], email=a["email"])

@app.post("/api/admin/logout")
def admin_logout():
    session.pop("aid", None)
    return ok()

@app.get("/api/admin/me")
@admin_required
def admin_me():
    with db() as c:
        a = c.admins.find_one({"id": session["aid"]}, {"_id": 0, "id": 1, "name": 1, "email": 1})
    return ok(admin=a)

@app.get("/api/admin/stats")
@admin_required
def admin_stats():
    with db() as c:
        total = c.users.count_documents({})
        cnt = {}
        for r in c.kyc.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}]):
            cnt[r["_id"]] = r["n"]
    return ok(stats={"total_users": total, "pending": cnt.get("pending", 0),
                     "approved": cnt.get("approved", 0), "rejected": cnt.get("rejected", 0)})

@app.get("/api/admin/kyc")
@admin_required
def admin_kyc():
    with db() as c:
        rows = []
        for k in c.kyc.find().sort("submitted_at", DESCENDING):
            u = c.users.find_one({"id": k["user_id"]})
            if u:
                rows.append({"kyc_id": k["id"], "user_id": k["user_id"], "email": u["email"],
                    "name": k["full_name"], "signup_name": u["full_name"], "college": k["college"],
                    "student_id": k["student_id"], "course": k["course"], "academic_year": k["year"],
                    "file_name": k["original_file"], "status": k["status"],
                    "rejection_reason": k.get("reason"), "submitted_at": k["submitted_at"],
                    "reviewed_at": k.get("reviewed_at")})
    return ok(applications=rows)

@app.get("/api/admin/kyc/document/<int:kid>")
@admin_required
def admin_kyc_doc(kid):
    with db() as c:
        r = c.kyc.find_one({"id": kid}, {"stored_file": 1, "cloudinary_asset": 1})
    if not r:
        return fail("Document not found.", 404)
    if r.get("cloudinary_asset"):
        try:
            return redirect(private_media_url(r["cloudinary_asset"]), code=302)
        except (CloudinaryError, ValueError):
            log.exception("Could not create a signed KYC document URL.")
            return fail("The KYC document is temporarily unavailable.", 502)
    if r.get("stored_file"):
        ext = r["stored_file"].rsplit(".", 1)[-1]
        return send_from_directory(KYC_DIR, r["stored_file"], mimetype=MIME.get(ext, "application/octet-stream"))
    return fail("Document not found.", 404)

def review(user_id, state):
    d = request.get_json(silent=True) or {}
    reason = clean(d.get("reason"), 300)
    if state == "rejected" and not reason:
        return fail("Please enter a rejection reason.")
    with db() as c:
        k = c.kyc.find_one({"user_id": user_id}, {"_id": 1})
        if not k:
            return fail("Application not found.", 404)
        c.kyc.update_one({"user_id": user_id}, {"$set": {
            "status": state, "reason": reason if state == "rejected" else None, "reviewed_at": now()}})
        c.users.update_one({"id": user_id}, {"$set": {
            "status": "verified" if state == "approved" else "kyc_rejected"}})
    return ok(message=f"KYC {state}.")

# NOTE: the admin panel sends the *user id* in these two URLs.
@app.post("/api/admin/kyc/<int:user_id>/approve")
@admin_required
def admin_approve(user_id):
    return review(user_id, "approved")

@app.post("/api/admin/kyc/<int:user_id>/reject")
@admin_required
def admin_reject(user_id):
    return review(user_id, "rejected")

@app.get("/api/admin/reports")
@admin_required
def admin_reports():
    with db() as c:
        rows = []
        for r in c.reports.find().sort("id", DESCENDING):
            reporter = c.users.find_one({"id": r["reporter_id"]}, {"email": 1})
            reported = c.users.find_one({"id": r["reported_id"]}, {"email": 1})
            if reporter and reported:
                rows.append({"id": r["id"], "reason": r.get("reason"), "created_at": r["created_at"],
                             "reporter": reporter["email"], "reported": reported["email"]})
    return ok(reports=rows)

# ------------------------------------------------------------------------ profile
@app.post("/api/profile")
@verified_required
def save_profile():
    uid = request.user["id"]
    g = lambda k, n=100: clean(request.form.get(k), n)
    nickname, course = g("nickname", 40), g("course", 60)
    gender, year, host, religion = g("gender"), g("year"), g("hosteller"), g("religion")
    try:
        age = int(g("age", 3))
    except ValueError:
        age = 0
    answers = [g("question1", 180), g("question2", 180), g("question3", 180)]
    if not nickname:
        return fail("Please enter your nickname.")
    if age < 18 or age > 99:
        return fail("You must be 18 or older.")
    if gender not in GENDERS:
        return fail("Please select your gender.")
    if not course:
        return fail("Please enter your branch/course.")
    if year not in YEARS:
        return fail("Please select your year.")
    if host not in RESIDENCE:
        return fail("Please select your living status.")
    if religion not in RELIGIONS:
        return fail("Invalid religion option.")
    for i, a in enumerate(answers, 1):
        if not a:
            return fail(f"Please answer question {i}.")
    with db() as c:
        old = get_profile_row(c, uid)
        photos = (photo_list(old) if old else [])
        photos = (photos + [None, None, None])[:3] if old and len(photo_list(old)) == 3 else [None, None, None]
        new_files, replaced = {}, []
        for i in range(3):
            f = request.files.get(f"photo{i}")
            if f and f.filename:
                data, kind = read_upload(f, MAX_PHOTO, {"png", "jpg", "webp"})
                if data is None:
                    return fail(f"Photo {i + 1}: " + ("must be a JPG, PNG or WEBP image." if kind == "Unsupported file type." else kind))
                new_files[i] = (data, kind)
        if not all(photos[i] or i in new_files for i in range(3)):
            return fail("Please upload all 3 profile photos.")
        uploaded = []
        try:
            for i, (data, kind) in new_files.items():
                asset = upload_media(data, "profiles", uid, kind)
                uploaded.append(asset)
                if photos[i]:
                    replaced.append(photos[i])
                photos[i] = asset
        except MediaStorageError as exc:
            for asset in uploaded:
                delete_media(asset)
            return fail(str(exc), 503)
        values = {"nickname": nickname, "age": age, "gender": gender, "course": course, "year": year,
                  "height": g("height", 20), "hometown": g("hometown", 60), "hosteller": host,
                  "religion": religion, "hobbies": g("hobbies", 200), "bio": g("bio", 300),
                  "q1": answers[0], "q2": answers[1], "q3": answers[2], "photos": photos, "updated_at": now()}
        c.profiles.update_one({"user_id": uid}, {"$set": values, "$setOnInsert": {"user_id": uid}}, upsert=True)
        row = get_profile_row(c, uid)
    for reference in replaced:
        cleanup_media_reference(reference, PROFILE_DIR)
    return ok(message="Profile saved.", profile=own_profile(row), next="dashboard.html")

@app.get("/api/profile/<int:uid>")
@verified_required
def get_profile(uid):
    with db() as c:
        row = c.profiles.find_one({"user_id": uid})
        user = c.users.find_one({"id": uid, "status": "verified"}, {"_id": 1})
        if not user:
            row = None
    if not row:
        return fail("Profile not found.", 404)
    return ok(profile=public_profile(row))

@app.get("/media/profile/<int:uid>/<int:index>")
def profile_media(uid, index):
    u = current_user()
    if not (session.get("aid") or (u and u["status"] == "verified")):
        return fail("Please log in first.", 401)
    with db() as c:
        profile = c.profiles.find_one({"user_id": uid})
    photos = photo_list(profile) if profile else []
    if index < 0 or index >= len(photos):
        return fail("Photo not found.", 404)
    photo = photos[index]
    if isinstance(photo, dict) and photo.get("public_id"):
        try:
            return redirect(private_media_url(photo), code=302)
        except (CloudinaryError, ValueError):
            log.exception("Could not create a signed profile photo URL.")
            return fail("The profile photo is temporarily unavailable.", 502)
    if not isinstance(photo, str):
        return fail("Photo not found.", 404)
    resp = send_from_directory(PROFILE_DIR, photo)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp

@app.get("/media/profile/<path:filename>")
def legacy_profile_media(filename):
    u = current_user()
    if not (session.get("aid") or (u and u["status"] == "verified")):
        return fail("Please log in first.", 401)
    resp = send_from_directory(PROFILE_DIR, filename)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp

# ------------------------------------------------------------ discover / like / pass
@app.get("/api/discover")
@verified_required
def discover():
    uid = request.user["id"]
    with db() as c:
        mine = get_profile_row(c, uid)
        if not mine:
            return ok(profiles=[], needs_profile=True)
        excluded = {uid}
        excluded.update(r["to_user"] for r in c.likes.find({"from_user": uid}, {"to_user": 1}))
        excluded.update(r["to_user"] for r in c.passes.find({"from_user": uid}, {"to_user": 1}))
        excluded.update(r["reported_id"] for r in c.reports.find({"reporter_id": uid}, {"reported_id": 1}))
        for connection in c.connections.find({"$or": [{"user_a": uid}, {"user_b": uid}]}):
            excluded.add(connection["user_b"] if connection["user_a"] == uid else connection["user_a"])
        verified_ids = [u["id"] for u in c.users.find({"status": "verified"}, {"id": 1})]
        rows = list(c.profiles.find({"user_id": {"$in": verified_ids, "$nin": list(excluded)}}))
    ranked = sorted(((score(mine, r), r) for r in rows), key=lambda t: (-t[0], t[1]["user_id"]))
    return ok(profiles=[public_profile(r, s) for s, r in ranked[:100]])

def target_profile(c, uid, target):
    if target == uid or not c.users.find_one({"id": target, "status": "verified"}, {"_id": 1}):
        return None
    return c.profiles.find_one({"user_id": target})

def target_id(d):
    try:
        return int(d.get("user_id"))
    except (TypeError, ValueError):
        return None

@app.post("/api/like")
@verified_required
def like():
    uid, t = request.user["id"], target_id(request.get_json(silent=True) or {})
    with db() as c:
        row = target_profile(c, uid, t) if t else None
        if not row:
            return fail("Student not found.", 404)
        c.likes.update_one({"from_user": uid, "to_user": t},
                           {"$setOnInsert": {"id": allocate_id(c, "likes"), "created_at": now()}},
                           upsert=True)
        c.passes.delete_one({"from_user": uid, "to_user": t})
        match = c.likes.find_one({"from_user": t, "to_user": uid}, {"_id": 1}) is not None
        if match:
            a, b = sorted((uid, t))
            c.connections.update_one({"user_a": a, "user_b": b},
                {"$setOnInsert": {"id": allocate_id(c, "connections"), "status": "accepted",
                                  "created_at": now()}}, upsert=True)
    if match:
        with db() as c:
            me_p = get_profile_row(c, uid)
        publish(t, "match", {"peer": uid, "name": me_p["nickname"] if me_p else "Someone"})
    return ok(match=match, user_id=t, name=row["nickname"])

@app.post("/api/pass")
@verified_required
def pass_profile():
    uid, t = request.user["id"], target_id(request.get_json(silent=True) or {})
    with db() as c:
        if not t or not target_profile(c, uid, t):
            return fail("Student not found.", 404)
        c.passes.update_one({"from_user": uid, "to_user": t},
            {"$setOnInsert": {"id": allocate_id(c, "passes"), "created_at": now()}},
            upsert=True)
    return ok()

@app.post("/api/report")
@verified_required
def report():
    d = request.get_json(silent=True) or {}
    uid, t = request.user["id"], target_id(d)
    with db() as c:
        if not t or not target_profile(c, uid, t):
            return fail("Student not found.", 404)
        c.reports.update_one({"reporter_id": uid, "reported_id": t},
            {"$setOnInsert": {"id": allocate_id(c, "reports"), "reason": clean(d.get("reason"), 300),
                              "created_at": now()}}, upsert=True)
    return ok(message="Thanks. This report will be reviewed.")

# ------------------------------------------------- live chat (Server-Sent Events)
HEARTBEAT = float(os.getenv("SSE_HEARTBEAT", "8"))
_subs = {}                      # user id -> set of open event queues (one per open tab)
_subs_lock = threading.Lock()

def publish(uid, event, data):
    with _subs_lock:
        qs = list(_subs.get(uid, ()))
    for q in qs:
        try:
            q.put_nowait((event, data))
        except queue.Full:
            pass

def is_online(uid):
    with _subs_lock:
        return bool(_subs.get(uid))

def sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"

def is_connected(c, a, b):
    x, y = sorted((a, b))
    return c.connections.find_one({"user_a": x, "user_b": y, "status": "accepted"}, {"_id": 1}) is not None

def connected_ids(c, uid):
    return [r["user_b"] if r["user_a"] == uid else r["user_a"]
            for r in c.connections.find({"$or": [{"user_a": uid}, {"user_b": uid}],
                                         "status": "accepted"})]

def announce_presence(uid, online, last_seen=None):
    with db() as c:
        peers = connected_ids(c, uid)
    for p in peers:
        publish(p, "presence", {"peer": uid, "online": online, "last_seen": last_seen})

def mark_delivered(uid):
    """Messages sent to uid while offline count as delivered as soon as uid connects."""
    with db() as c:
        rows = list(c.messages.aggregate([
            {"$match": {"receiver_id": uid, "delivered_at": None}},
            {"$group": {"_id": "$sender_id", "top": {"$max": "$id"}}}
        ]))
        ts = now()
        for r in rows:
            c.messages.update_many({"receiver_id": uid, "sender_id": r["_id"], "delivered_at": None,
                                    "id": {"$lte": r["top"]}}, {"$set": {"delivered_at": ts}})
    for r in rows:
        publish(r["_id"], "delivered", {"peer": uid, "up_to": r["top"]})

def msg_status(r):
    return "read" if r["read_at"] else ("delivered" if r["delivered_at"] else "sent")

def msg_dict(r, uid):
    return {"id": r["id"], "mine": r["sender_id"] == uid, "body": r["body"],
            "created_at": r["created_at"], "status": msg_status(r)}

@app.get("/api/stream")
@verified_required
def stream():
    uid = request.user["id"]
    q = queue.Queue(maxsize=500)
    with _subs_lock:
        first = not _subs.get(uid)
        _subs.setdefault(uid, set()).add(q)
    if first:
        announce_presence(uid, True)
    mark_delivered(uid)

    def gen():
        try:
            yield "retry: 2000\n\n"
            yield sse("ready", {"user_id": uid})
            while True:
                try:
                    ev, data = q.get(timeout=HEARTBEAT)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield sse(ev, data)
        finally:
            with _subs_lock:
                s = _subs.get(uid, set())
                s.discard(q)
                last = not s
                if last:
                    _subs.pop(uid, None)
            if last:
                ts = now()
                with db() as c:
                    c.users.update_one({"id": uid}, {"$set": {"last_seen": ts}})
                announce_presence(uid, False, ts)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.get("/api/connections")
@verified_required
def connections():
    uid = request.user["id"]
    out = []
    with db() as c:
        for other in connected_ids(c, uid):
            p = c.profiles.find_one({"user_id": other})
            u = c.users.find_one({"id": other, "status": "verified"}, {"last_seen": 1})
            if not p or not u:
                continue
            pair = {"$or": [{"sender_id": uid, "receiver_id": other},
                            {"sender_id": other, "receiver_id": uid}]}
            m = c.messages.find_one(pair, sort=[("id", DESCENDING)])
            unread = c.messages.count_documents({"sender_id": other, "receiver_id": uid, "read_at": None})
            a, b = sorted((uid, other))
            cx_row = c.connections.find_one({"user_a": a, "user_b": b}, {"created_at": 1})
            photos = photo_list(p)
            out.append({"user_id": other, "name": p["nickname"], "age": p["age"],
                        "photo": profile_photo_url(other, 0) if photos else None,
                        "matched_at": cx_row["created_at"], "unread": unread,
                        "online": is_online(other), "last_seen": u.get("last_seen"),
                        "last_message": {"body": m["body"], "mine": m["sender_id"] == uid,
                                         "created_at": m["created_at"], "status": msg_status(m)} if m else None,
                        "_sort": m["created_at"] if m else cx_row["created_at"]})
    out.sort(key=lambda x: x.pop("_sort"), reverse=True)
    return ok(connections=out)

@app.get("/api/messages/<int:other>")
@verified_required
def get_messages(other):
    uid = request.user["id"]
    try:
        after = int(request.args.get("after", 0))
    except ValueError:
        after = 0
    pair = {"$or": [{"sender_id": uid, "receiver_id": other},
                    {"sender_id": other, "receiver_id": uid}]}
    with db() as c:
        if not is_connected(c, uid, other):
            return fail("You can message only a connected student.", 403)
        if after:
            rows = list(c.messages.find({**pair, "id": {"$gt": after}}).sort("id", ASCENDING).limit(500))
        else:  # first load: the most recent 500 messages
            rows = list(c.messages.find(pair).sort("id", DESCENDING).limit(500))
            rows.reverse()
        seen = c.users.find_one({"id": other}, {"last_seen": 1})
    return ok(messages=[msg_dict(r, uid) for r in rows],
              peer={"online": is_online(other), "last_seen": seen.get("last_seen") if seen else None})

@app.post("/api/messages")
@verified_required
def send_message():
    uid = request.user["id"]
    d = request.get_json(silent=True) or {}
    try:
        other = int(d.get("receiver_id"))
    except (TypeError, ValueError):
        return fail("Invalid recipient.")
    body = str(d.get("body", "")).strip()
    if not body or len(body) > 2000:
        return fail("Message must be between 1 and 2000 characters.")
    if not allowed(f"msg:{uid}", 60, 60):
        return fail("You are sending messages too fast.", 429)
    with db() as c:
        if not is_connected(c, uid, other):
            return fail("You can message only a connected student.", 403)
        ts = now()
        delivered = ts if is_online(other) else None
        mid = insert(c, "messages", {"sender_id": uid, "receiver_id": other, "body": body,
                                     "created_at": ts, "delivered_at": delivered, "read_at": None})
    m = {"id": mid, "mine": True, "body": body, "created_at": ts, "status": "delivered" if delivered else "sent"}
    publish(other, "message", {"peer": uid, "message": {**m, "mine": False}})
    publish(uid, "message", {"peer": other, "message": m})      # keeps the sender's other tabs in sync
    return ok(message=m), 201

@app.post("/api/messages/<int:other>/read")
@verified_required
def read_messages(other):
    uid = request.user["id"]
    with db() as c:
        if not is_connected(c, uid, other):
            return fail("You can message only a connected student.", 403)
        newest = c.messages.find_one({"sender_id": other, "receiver_id": uid, "read_at": None},
                                     {"id": 1}, sort=[("id", DESCENDING)])
        top = newest["id"] if newest else None
        if top:
            ts = now()
            c.messages.update_many({"sender_id": other, "receiver_id": uid, "read_at": None,
                                    "id": {"$lte": top}},
                                   {"$set": {"read_at": ts}})
            c.messages.update_many({"sender_id": other, "receiver_id": uid, "delivered_at": None,
                                    "id": {"$lte": top}}, {"$set": {"delivered_at": ts}})
    if top:
        publish(other, "read", {"peer": uid, "up_to": top})
        publish(uid, "read_self", {"peer": other})
    return ok(up_to=top)

@app.post("/api/typing")
@verified_required
def typing():
    uid = request.user["id"]
    d = request.get_json(silent=True) or {}
    try:
        other = int(d.get("receiver_id"))
    except (TypeError, ValueError):
        return fail("Invalid recipient.")
    if not allowed(f"typing:{uid}", 120, 60):
        return ok()
    with db() as c:
        if not is_connected(c, uid, other):
            return fail("You can message only a connected student.", 403)
    publish(other, "typing", {"peer": uid, "typing": bool(d.get("typing"))})
    return ok()

# --------------------------------------------------------------- password reset
def send_reset(to, link):
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        log.warning("PASSWORD RESET LINK for %s (SMTP not configured): %s", to, link)
        return
    msg = EmailMessage()
    msg["Subject"], msg["To"] = "Campus X password reset", to
    msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or "no-reply@campusx.local"
    msg.set_content(f"Use this link to reset your Campus X password (valid for 30 minutes):\n\n{link}\n\n"
                    "If you did not request this, you can ignore this email.")
    try:
        with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=10) as s:
            s.starttls()
            if os.getenv("SMTP_USER"):
                s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD", ""))
            s.send_message(msg)
    except Exception:
        log.exception("Could not send reset email")

@app.post("/api/forgot-password")
def forgot_password():
    d = request.get_json(silent=True) or {}
    ident = clean(d.get("email"), 120).lower()
    generic = ok(message="If this email is registered, a password reset link will be sent.")
    if not allowed(f"forgot:{request.remote_addr}", 5, 3600):
        return fail("Too many requests. Please try again later.", 429)
    with db() as c:
        u = c.users.find_one({"email": ident}, {"_id": 0, "id": 1, "email": 1})
        if not u:
            return generic
        token = secrets.token_urlsafe(32)
        c.password_resets.update_many({"user_id": u["id"], "used": 0}, {"$set": {"used": 1}})
        insert(c, "password_resets", {"user_id": u["id"],
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(timespec="seconds"),
            "used": 0})
    base = os.getenv("PUBLIC_URL", "").strip().rstrip("/") or request.host_url.rstrip("/")
    link = f"{base}/reset-password.html?token={token}"
    if "@" in u["email"]:
        send_reset(u["email"], link)
    else:
        log.warning("User %s signed up with a college ID, not an email; reset link: %s", u["email"], link)
    return generic

@app.post("/api/reset-password")
def reset_password():
    d = request.get_json(silent=True) or {}
    token, pw = str(d.get("token", "")), str(d.get("password", ""))
    if not allowed(f"reset:{request.remote_addr}", 10, 3600):
        return fail("Too many attempts. Please try again later.", 429)
    if len(pw) < 6 or len(pw) > 128:
        return fail("Password must contain at least 6 characters.")
    th = hashlib.sha256(token.encode()).hexdigest()
    with db() as c:
        r = c.password_resets.find_one({"token_hash": th})
        if not r or r["used"] or datetime.fromisoformat(r["expires_at"]) < datetime.now(timezone.utc):
            return fail("This reset link is invalid or has expired.", 400)
        c.users.update_one({"id": r["user_id"]}, {"$set": {"password_hash": generate_password_hash(pw)}})
        c.password_resets.update_one({"id": r["id"], "used": 0}, {"$set": {"used": 1}})
    return ok(message="Password updated. You can now log in.")

# --------------------------------------------------------------- serve frontend
@app.get("/")
def root():
    return redirect("/login.html")

@app.get("/<path:filename>")
def frontend(filename):
    if filename.startswith(("api/", "media/")) or filename.rsplit(".", 1)[-1].lower() not in STATIC_EXT:
        abort(404)
    return send_from_directory(FRONTEND_DIR, filename)

init_db()

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    log.info("CampusX running at http://127.0.0.1:%s", port)
    app.run(host="127.0.0.1", port=port, debug=os.getenv("FLASK_DEBUG", "false").lower() == "true", threaded=True)

# app.py — main app: config, DBs, face model, login/options, dynamic blueprint wiring
import os, re, datetime, importlib
from io import BytesIO
from typing import Optional

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    jsonify,
    send_file,
    abort,
)
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

# password helpers
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from pymongo import MongoClient, ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError
from bson import ObjectId
import gridfs
import numpy as np

# Face recognizer
from insightface.app import FaceAnalysis

# ───────────── Config ─────────────
load_dotenv(override=True)

MONGO_URI = os.getenv(
    "MONGO_URI", "mongodb://localhost:27017/?directConnection=true"
)
MONGO_DB = os.getenv("MONGO_DB", "SailNextFRS")
TURN_DB = os.getenv("TURN_DB", "SailNextTurnstile")


FACE_THRESHOLD = float(os.getenv("FACE_THRESHOLD", "0.35"))
ORT_PROVIDER = (os.getenv("ORT_PROVIDER", "cpu") or "cpu").lower()
FACE_MODEL = os.getenv("FACE_MODEL", "buffalo_l")

SECRET_KEY = os.getenv("SECRET_KEY", "change-this-in-prod")
LOG_TTL_DAYS = int(os.getenv("LOG_TTL_DAYS", "30"))  # keep logs for 30 days

# runtime toggles
DEBUG = str(os.getenv("FLASK_DEBUG", "1")).lower() in ("1", "true", "yes")
COOKIE_SECURE = str(os.getenv("COOKIE_SECURE", "0")).lower() in ("1", "true", "yes")
COOKIE_SAMESITE = os.getenv("COOKIE_SAMESITE", "Lax")

PROTECTED_SUPERADMIN_USERNAME = os.getenv("SUPERADMIN_USERNAME", "Adyapragnya")
PROTECTED_SUPERADMIN_LOWER = PROTECTED_SUPERADMIN_USERNAME.lower()
SUPERADMIN_PASSWORD = os.getenv("SUPERADMIN_PASSWORD", "Aditya@2608")  # dev fallback

# Role & module policy
ROLES = ("user", "supervisor", "admin", "superadmin")
MODULE_SLUGS = [
    "turnstile",
    "frs",
    "control",
    "operator",
    "users",
]  # 'users' = user mgmt


def default_modules_for(role: str):
    r = (role or "user").lower()
    if r == "superadmin":
        return ["turnstile", "frs", "control", "operator", "users"]
    if r == "admin":
        return ["turnstile", "frs", "operator"]
    if r == "supervisor":
        return ["operator"]
    return []  # plain users: none unless granted


def sanitize_modules(mods):
    if not isinstance(mods, (list, tuple)):
        return []
    seen = set()
    out = []
    for m in mods:
        m = (m or "").strip().lower()
        if m == "control-room":
            m = "control"
        if m in MODULE_SLUGS and m not in seen:
            seen.add(m)
            out.append(m)
    return out


# ───────────── App ─────────────
app = Flask(__name__, static_folder="static", template_folder="templates")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=SECRET_KEY or os.urandom(32),
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE=COOKIE_SAMESITE,
    PROTECTED_SUPERADMIN_LOWER=PROTECTED_SUPERADMIN_LOWER,
)
CORS(
    app,
    supports_credentials=True,
    origins=os.getenv("CORS_ORIGINS", "*").split(","),
)

# DBs
client = MongoClient(MONGO_URI)
db = client[MONGO_DB]
fs = gridfs.GridFS(db)
turn_db = client[TURN_DB]
turn_fs = gridfs.GridFS(turn_db)

# Collections (primary)
people = db["people"]
verifications = db["verifications"]
archives = db["archives"]
users = db["users"]
# Indexes (primary)
people.create_index([("email", ASCENDING)], unique=False)
people.create_index([("name", ASCENDING)], unique=False)
people.create_index([("contact", ASCENDING)], unique=False)
people.create_index([("qr_code", ASCENDING)], unique=True, sparse=True)
users.create_index([("username_lower", ASCENDING)], unique=True)
users.create_index([("role", ASCENDING)], unique=False)
users.create_index([("active", ASCENDING)], unique=False)

# Collections (turnstile)
t_turnstiles = turn_db["turnstiles"]
t_assign = turn_db["assignments"]
t_logs = turn_db["logs"]
t_live_sessions = turn_db["live_sessions"]
t_counts = turn_db["counts"]

# Presence tracking
t_presence = turn_db["t_presence"]
t_passages = turn_db["t_passages"]

# Indexes (turnstile)
t_turnstiles.create_index([("name", ASCENDING)], unique=True)
t_turnstiles.create_index([("slug", ASCENDING)], unique=True)
t_assign.create_index([("person_id", ASCENDING)], unique=True)
t_logs.create_index([("timestamp", DESCENDING)], unique=False)
t_logs.create_index([("ts_utc", DESCENDING)])
t_logs.create_index([("date_ist", DESCENDING), ("device_id", ASCENDING)])
t_logs.create_index([("verified", ASCENDING), ("mode", ASCENDING)])
t_live_sessions.create_index(
    [("device_id", ASCENDING), ("mode", ASCENDING)], unique=True
)
t_live_sessions.create_index([("expireAt", ASCENDING)], expireAfterSeconds=0)
t_counts.create_index([("device_id", ASCENDING), ("date", ASCENDING)], unique=True)

t_presence.create_index([("person_id", ASCENDING)], unique=True)
t_passages.create_index([("ts_utc", DESCENDING)])
t_passages.create_index([("person_id", ASCENDING), ("ts_utc", DESCENDING)])


# Auto-expire raw logs so DB doesn't grow unbounded
if LOG_TTL_DAYS > 0:
    t_logs.create_index(
        [("ts_utc", ASCENDING)],
        expireAfterSeconds=LOG_TTL_DAYS * 86400,
    )
# ───────────── Jinja2 globals ─────────────

@app.context_processor
def inject_globals():
    def has_ep(name: str) -> bool:
        try:
            return any(rule.endpoint == name for rule in app.url_map.iter_rules())
        except Exception:
            return False

    return dict(
        PROTECTED_SUPERADMIN_LOWER=app.config.get(
            "PROTECTED_SUPERADMIN_LOWER", PROTECTED_SUPERADMIN_LOWER
        ),
        has_ep=has_ep,
    )


# ───────────── Time helpers ─────────────
def ist_tz():
    from datetime import timezone, timedelta

    return timezone(timedelta(hours=5, minutes=30))


def now_ist_dt():
    return datetime.datetime.now(ist_tz())


def now_ist_iso():
    return now_ist_dt().isoformat(timespec="seconds")


def ensure_aware_ist(dt: datetime.datetime) -> Optional[datetime.datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=ist_tz())


def parse_dt(s: Optional[str]) -> Optional[datetime.datetime]:
    if not s:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            y, m, d = map(int, s.split("-"))
            return datetime.datetime(y, m, d, 0, 0, 0, tzinfo=ist_tz())
        dt = datetime.datetime.fromisoformat(s)
        return ensure_aware_ist(dt)
    except Exception:
        return None


# ───────────── Face model ─────────────
def _init_face_model():
    providers = (
        ["CPUExecutionProvider"] if ORT_PROVIDER != "gpu" else ["CUDAExecutionProvider"]
    )
    fa = FaceAnalysis(name=FACE_MODEL, providers=providers)
    ctx_id = -1 if ORT_PROVIDER != "gpu" else 0
    ds = os.getenv("DET_SIZE", "320x320")
    w, h = (int(x) for x in ds.lower().split("x"))
    fa.prepare(ctx_id=ctx_id, det_size=(w, h))
    return fa


face_app = _init_face_model()


# ───────────── Auth helpers ─────────────
def seed_super_admin():
    u = users.find_one({"username_lower": PROTECTED_SUPERADMIN_LOWER})
    if u:
        if not u.get("modules"):
            users.update_one(
                {"_id": u["_id"]},
                {"$set": {"modules": default_modules_for("superadmin")}},
            )
        return
    users.insert_one(
        {
            "username": PROTECTED_SUPERADMIN_USERNAME,
            "username_lower": PROTECTED_SUPERADMIN_LOWER,
            "password_hash": generate_password_hash(SUPERADMIN_PASSWORD),
            "role": "superadmin",
            "modules": default_modules_for("superadmin"),
            "active": True,
            "locked": False,
            "bulk_enabled": True,
            "subscription_start": None,
            "subscription_end": None,
            "created_at": now_ist_iso(),
            "updated_at": now_ist_iso(),
            "last_login_at": None,
            "created_by": "system",
        }
    )


seed_super_admin()


def require_login(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("options_page"))
        return fn(*args, **kwargs)

    return wrapper


def require_primary_superadmin(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("options_page"))
        if session.get("username", "").lower() != PROTECTED_SUPERADMIN_LOWER:
            return abort(403)
        return fn(*args, **kwargs)

    return wrapper


def is_user_expired(u: dict) -> bool:
    if not u:
        return True
    if u.get("role") == "superadmin":
        return False
    if not u.get("active", True):
        return True
    if u.get("locked", False):
        return True
    end = parse_dt(u.get("subscription_end"))
    try:
        return bool(end and now_ist_dt() > end)
    except TypeError:
        end = ensure_aware_ist(end)
        return bool(end and now_ist_dt() > end)


# expose shared stuff to blueprints via config
app.config.update(
    DB=db,
    FS=fs,
    TURN_DB=turn_db,
    TURN_FS=turn_fs,
    FACE_APP=face_app,
    FACE_THRESHOLD=FACE_THRESHOLD,
    COLLECTIONS=dict(
        people=people,
        verifications=verifications,
        archives=archives,
        users=users,
        t_turnstiles=t_turnstiles,
        t_assign=t_assign,
        t_logs=t_logs,
        t_live_sessions=t_live_sessions,
        t_counts=t_counts,
        t_presence=t_presence,
        t_passages=t_passages,
    ),
    require_login=require_login,
    require_primary_superadmin=require_primary_superadmin,
    now_ist_iso=now_ist_iso,
    now_ist_dt=now_ist_dt,
)

# ───────────── Options + Module-aware Login ─────────────
MODULES = {
    "turnstile": {"title": "TURNSTILE", "hero": "assets/turnstile.png"},
    "frs": {"title": "F.R.S", "hero": "assets/frs.png"},
    "control-room": {"title": "CONTROL ROOM", "hero": "assets/control.png"},
    "operator": {"title": "OPERATOR", "hero": "assets/supadmin.png"},
}


@app.get("/healthz")
def healthz():
    try:
        client.admin.command("ping")
        return jsonify(ok=True, db="up")
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


@app.get("/options")
def options_page():
    return render_template("options.html", no_shell=True, title="Welcome")


@app.get("/")
def root_redirect():
    return redirect(url_for("options_page"))


def _has_endpoint(ep: str) -> bool:
    try:
        # iterate endpoints without raising if missing
        return any(rule.endpoint == ep for rule in app.url_map.iter_rules())
    except Exception:
        return False


@app.route("/login/<module>", methods=["GET", "POST"])
def login_module(module):
    module = (module or "").lower().strip()
    if module not in MODULES:
        module = "control-room"

    if request.method == "POST":
        user = request.form.get("username", "").strip()
        pw = request.form.get("password", "")
        u = users.find_one({"username_lower": user.lower()})
        if (
            (not u)
            or (not check_password_hash(u.get("password_hash", ""), pw))
            or is_user_expired(u)
        ):
            return render_template(
                "login.html",
                error="Invalid credentials or inactive account",
                no_shell=True,
                module=module,
                module_title=MODULES[module]["title"],
                hero_img=MODULES[module]["hero"],
                post_url=url_for("login_module", module=module),
            )

        users.update_one({"_id": u["_id"]}, {"$set": {"last_login_at": now_ist_iso()}})
        role = (u.get("role") or "user").lower()
        mods = sanitize_modules(u.get("modules")) or default_modules_for(role)

        session.permanent = True
        session["logged_in"] = True
        session["user_id"] = str(u["_id"])
        session["username"] = u.get("username")
        session["role"] = role
        session["modules"] = mods
        session["bulk_enabled"] = bool(u.get("bulk_enabled", False))
        session["last_module"] = module

        # Route based on chosen module and role, with safe fallbacks
        if module == "turnstile" and "turn" in app.blueprints:
            return redirect(url_for("turn.gate_login"))
        if module == "control-room" and "ctrl" in app.blueprints:
            if role in ("superadmin", "admin"):
                return redirect(url_for("ctrl.super_dashboard"))
            # non-admin → fallback to turn if present
            if "turn" in app.blueprints:
                return redirect(url_for("turn.gate_login"))
            return redirect(url_for("options_page"))
        if module == "operator" and "operator" in app.blueprints:
            return redirect(url_for("operator.dashboard"))
        # default → FRS if available, else turnstile, else options
        if _has_endpoint("frs.reg"):
            return redirect(url_for("frs.reg"))
        if "turn" in app.blueprints:
            return redirect(url_for("turn.gate_login"))
        return redirect(url_for("options_page"))

    return render_template(
        "login.html",
        no_shell=True,
        module=module,
        module_title=MODULES[module]["title"],
        hero_img=MODULES[module]["hero"],
        post_url=url_for("login_module", module=module),
    )


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("options_page"))


# ───────────── Binary serving (GridFS) ─────────────
def _gridout_to_sendfile(gridout):
    ctype = (
        getattr(gridout, "contentType", None)
        or getattr(gridout, "content_type", None)
        or "application/octet-stream"
    )
    fname = getattr(gridout, "filename", "file.bin")
    return send_file(BytesIO(gridout.read()), mimetype=ctype, download_name=fname)


@app.get("/img/<file_id>")
def serve_img(file_id):
    try:
        gridout = fs.get(ObjectId(file_id))
    except Exception:
        return "Not Found", 404
    return _gridout_to_sendfile(gridout)


@app.get("/turn_img/<file_id>")
def serve_turn_img(file_id):
    try:
        gridout = turn_fs.get(ObjectId(file_id))
    except Exception:
        return "Not Found", 404
    return _gridout_to_sendfile(gridout)


# ───────────── Users Admin (superuser only) ─────────────
def _user_to_row(u):
    return {
        "_id": str(u["_id"]),
        "username": u.get("username"),
        "email": u.get("email"),
        "contact": u.get("contact"),
        "role": (u.get("role") or "user"),
        "modules": sanitize_modules(u.get("modules")),
        "active": bool(u.get("active", True)),
        "locked": bool(u.get("locked", False)),
        "bulk_enabled": bool(u.get("bulk_enabled", False)),
        "subscription_start": u.get("subscription_start"),
        "subscription_end": u.get("subscription_end"),
        "last_login_at": u.get("last_login_at"),
        "created_at": u.get("created_at"),
        "updated_at": u.get("updated_at"),
    }


@app.get("/admin/users")
@require_login
@require_primary_superadmin
def admin_users_page():
    return render_template("admin_users.html", title="User Management")


@app.get("/api/users")
@require_login
@require_primary_superadmin
def api_users_list():
    q = {"username_lower": {"$ne": PROTECTED_SUPERADMIN_LOWER}}
    active = request.args.get("active")
    role = request.args.get("role")
    text = request.args.get("q")
    if active in ("true", "false"):
        q["active"] = active == "true"
    if role:
        q["role"] = role
    if text:
        q["$or"] = [
            {"username": {"$regex": text, "$options": "i"}},
            {"email": {"$regex": text, "$options": "i"}},
            {"contact": {"$regex": text, "$options": "i"}},
        ]
    data = [_user_to_row(u) for u in users.find(q).sort([("created_at", DESCENDING)])]
    return jsonify({"ok": True, "data": data})


@app.post("/api/users")
@require_login
@require_primary_superadmin
def api_users_create():
    js = request.get_json(force=True, silent=True) or {}
    username = (js.get("username") or "").strip()
    password = js.get("password") or ""
    role = (js.get("role") or "user").strip().lower()
    if not username or not password:
        return jsonify({"ok": False, "error": "Username and password required"}), 400
    if role not in ROLES or role == "superadmin":
        role = "user"
    modules = sanitize_modules(js.get("modules")) or default_modules_for(role)

    active = bool(js.get("active", True))
    locked = bool(js.get("locked", False))
    bulk_enabled = bool(js.get("bulk_enabled", False))
    sub_start = js.get("subscription_start") or None
    sub_end = js.get("subscription_end") or None
    email = js.get("email") or None
    contact = js.get("contact") or None

    try:
        users.insert_one(
            {
                "username": username,
                "username_lower": username.lower(),
                "password_hash": generate_password_hash(password),
                "email": email,
                "contact": contact,
                "role": role,
                "modules": modules,
                "active": active,
                "locked": locked,
                "bulk_enabled": bulk_enabled,
                "subscription_start": sub_start,
                "subscription_end": sub_end,
                "created_at": now_ist_iso(),
                "updated_at": now_ist_iso(),
                "last_login_at": None,
                "created_by": session.get("username", "superadmin"),
            }
        )
    except DuplicateKeyError:
        return jsonify({"ok": False, "error": "Username already exists"}), 409
    return jsonify({"ok": True})


@app.patch("/api/users/<uid>")
@require_login
@require_primary_superadmin
def api_users_update(uid):
    try:
        _id = ObjectId(uid)
    except Exception:
        return jsonify({"ok": False, "error": "Bad id"}), 400
    u = users.find_one({"_id": _id})
    if not u:
        return jsonify({"ok": False, "error": "User not found"}), 404
    if u.get("username_lower") == PROTECTED_SUPERADMIN_LOWER:
        return (
            jsonify({"ok": False, "error": "Protected account cannot be edited"})
            ),403

    js = request.get_json(force=True, silent=True) or {}
    updates = {}

    if "username" in js:
        newu = (js["username"] or "").strip()
        if not newu:
            return jsonify({"ok": False, "error": "Username cannot be empty"}), 400
        if users.find_one({"_id": {"$ne": _id}, "username_lower": newu.lower()}):
            return jsonify({"ok": False, "error": "Username already exists"}), 409
        updates["username"] = newu
        updates["username_lower"] = newu.lower()

    if "password" in js and js["password"]:
        updates["password_hash"] = generate_password_hash(js["password"])

    if "role" in js:
        new_role = (js.get("role") or "user").lower()
        if new_role not in ROLES:
            return jsonify({"ok": False, "error": "Invalid role"}), 400
        updates["role"] = new_role
        if "modules" not in js:
            updates["modules"] = default_modules_for(new_role)

    if "modules" in js:
        updates["modules"] = sanitize_modules(js.get("modules"))

    for k in (
        "email",
        "contact",
        "active",
        "locked",
        "subscription_start",
        "subscription_end",
        "bulk_enabled",
    ):
        if k in js:
            updates[k] = js[k]

    if not updates:
        return jsonify({"ok": False, "error": "No updates"}), 400
    updates["updated_at"] = now_ist_iso()
    users.update_one({"_id": _id}, {"$set": updates})
    return jsonify({"ok": True})


@app.delete("/api/users/<uid>")
@require_login
@require_primary_superadmin
def api_users_delete(uid):
    try:
        _id = ObjectId(uid)
    except Exception:
        return jsonify({"ok": False, "error": "Bad id"}), 400
    u = users.find_one({"_id": _id})
    if not u:
        return jsonify({"ok": False, "error": "User not found"}), 404
    if u.get("username_lower") == PROTECTED_SUPERADMIN_LOWER:
        return (
            jsonify({"ok": False, "error": "Protected account cannot be deleted"}),
            403,
        )
    users.delete_one({"_id": _id})
    return jsonify({"ok": True})


# ───────────── Dynamic blueprint loading ─────────────
def _register_blueprint(module_name: str, attr_name: str, alias: str):
    """
    Try to import `module_name` and register its blueprint `attr_name`.
    `alias` should match the blueprint.name used for url_for('<alias>.<endpoint>')
    """
    try:
        mod = importlib.import_module(module_name)
        bp = getattr(mod, attr_name)
        app.register_blueprint(bp)  # blueprint defines its own routes
        app.logger.info(f"Registered blueprint: {module_name}.{attr_name}")
        return True
    except Exception as e:
        app.logger.warning(f"Skipping blueprint {module_name}.{attr_name}: {e}")
        return False


# ───────────── Dynamic blueprint loading ─────────────
HAS_TURN = _register_blueprint("turnstile", "turn_bp", "turn")
HAS_CTRL = _register_blueprint("control", "ctrl_bp", "ctrl")
HAS_OPER = _register_blueprint("operator_dash", "operator_bp", "operator")
HAS_FRS  = _register_blueprint("frs", "frs_bp", "frs")
HAS_LIVE = _register_blueprint("live_api", "bp", "live")  # ← live analytics/API


# ───────────── Main ─────────────
if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        debug=DEBUG,
    )

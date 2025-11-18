# turnstile.py — Gate station & relay control + presence tracking
from __future__ import annotations

import datetime
import io
import os
import time
from typing import Tuple, Optional

import cv2
import numpy as np
from bson import ObjectId
from flask import (
    Blueprint,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

try:
    from PIL import Image  # fallback image decode
except Exception:
    Image = None

# Drivers (HTTP GPIO/pigpio/MQTT) + @LOCAL/@LIVE mapper
from relay_drivers import choose_driver, resolve_env_base

turn_bp = Blueprint("turn", __name__)


# ────────────────────────────────────────────────────────────────────────────────
# Short-hands from app.config
# ────────────────────────────────────────────────────────────────────────────────
def _c() -> dict:
    """All shared collections are mounted here by app.py"""
    return current_app.config["COLLECTIONS"]


def _fa():
    return current_app.config["FACE_APP"]


def _dbt():
    return current_app.config["TURN_DB"]


def _tfs():
    return current_app.config["TURN_FS"]


def _now_iso() -> str:
    return current_app.config["now_ist_iso"]()


def _now_ist_dt():
    return current_app.config["now_ist_dt"]()


def _require_login(fn):
    from functools import wraps

    @wraps(fn)
    def wrap(*a, **k):
        if not session.get("logged_in"):
            return redirect(url_for("options_page"))
        return fn(*a, **k)

    return wrap


# ────────────────────────────────────────────────────────────────────────────────
# Tunables / env knobs
# ────────────────────────────────────────────────────────────────────────────────
FACE_THRESHOLD = None  # read from app.config in handler
DEFAULT_ACTIVE_LOW = str(os.getenv("DEFAULT_ACTIVE_LOW", "false")).strip().lower() in (
    "1",
    "true",
    "yes",
)

# Movement cooldowns & debounces (seconds)
ENTRY_REENTRY_COOLDOWN = int(os.getenv("ENTRY_REENTRY_COOLDOWN", "30"))  # after exit
ENTRY_DUP_COOLDOWN = int(os.getenv("ENTRY_DUP_COOLDOWN", "8"))  # double entry bounce
EXIT_DUP_COOLDOWN = int(os.getenv("EXIT_DUP_COOLDOWN", "8"))  # double exit bounce


# ────────────────────────────────────────────────────────────────────────────────
# Collections (with safe fallbacks)
# ────────────────────────────────────────────────────────────────────────────────
def _presence():
    """
    One document per person:
      {
        person_id, inside: bool,
        # on entry:
        last_entry_id, entry_time, entry_ts_utc, entry_device_id, entry_device_name, entry_similarity,
        # on last exit:
        last_exit_time, last_exit_ts_utc, last_exit_device_id, last_exit_device_name, last_exit_similarity,
        # denormalized person fields:
        name, contact, email
      }
    """
    coll = _c().get("t_presence")
    if coll is not None:
        return coll
    # Fallback for older deployments if COLLECTIONS lacked t_presence
    return _dbt()["presence"]


def _passages():
    """Append-only movement audit of entries & exits"""
    coll = _c().get("t_passages")
    if coll is not None:
        return coll
    return _dbt()["passages"]


def _turns():
    coll = _c().get("t_turnstiles")
    if coll is not None:
        return coll
    return _dbt()["turnstiles"]


# ────────────────────────────────────────────────────────────────────────────────
# Presence helpers
# ────────────────────────────────────────────────────────────────────────────────
def _presence_get(pid: ObjectId) -> Optional[dict]:
    return _presence().find_one({"person_id": pid})


def _presence_set_entry(
    pid: ObjectId, person: dict, dev: dict, entry_id: ObjectId, sim: float
):
    _presence().update_one(
        {"person_id": pid},
        {
            "$set": {
                "person_id": pid,
                "inside": True,
                "last_entry_id": entry_id,
                "entry_time": _now_iso(),
                "entry_ts_utc": datetime.datetime.utcnow(),
                "entry_device_id": dev.get("_id"),
                "entry_device_name": dev.get("name"),
                "entry_similarity": float(sim),
                "name": person.get("name"),
                "contact": person.get("contact"),
                "email": person.get("email"),
                "company": person.get("company"),
                "qr_code": person.get("qr_code"),
            },
            "$unset": {  # clear exit metadata on fresh entry
                "last_exit_time": "",
                "last_exit_ts_utc": "",
                "last_exit_device_id": "",
                "last_exit_device_name": "",
                "last_exit_similarity": "",
            },
        },
        upsert=True,
    )


def _presence_set_exit(
    pid: ObjectId, person: dict, dev: dict, entry_id: Optional[ObjectId], sim: float
):
    _presence().update_one(
        {"person_id": pid},
        {
            "$set": {
                "person_id": pid,
                "inside": False,
                "last_exit_time": _now_iso(),
                "last_exit_ts_utc": datetime.datetime.utcnow(),
                "last_exit_device_id": dev.get("_id"),
                "last_exit_device_name": dev.get("name"),
                "last_exit_similarity": float(sim),
                "name": person.get("name"),
                "contact": person.get("contact"),
                "email": person.get("email"),
                "company": person.get("company"),
                "qr_code": person.get("qr_code"),
                # keep last_entry_id for linking
            },
        },
        upsert=True,
    )


def _passages_insert(
    kind: str,
    pid: ObjectId,
    person: dict,
    dev: dict,
    sim: float,
    entry_ref: Optional[ObjectId] = None,
    scan_source: str = "face",
    scan_payload: Optional[str] = None,
) -> ObjectId:
    now_ist = _now_ist_dt()
    doc = {
        "type": kind,  # 'entry' | 'exit'
        "timestamp": _now_iso(),  # IST string
        "ts_utc": datetime.datetime.utcnow(),  # UTC
        "date_ist": now_ist.date().isoformat(),  # 'YYYY-MM-DD'
        "hour_ist": now_ist.hour,  # 0..23
        "person_id": pid,
        "name": person.get("name"),
        "contact": person.get("contact"),
        "email": person.get("email"),
        "company": person.get("company"),
        "qr_code": person.get("qr_code"),
        "device_id": dev.get("_id"),
        "device_name": dev.get("name"),
        "similarity": float(sim),
        "scan_source": scan_source,  # 'face' | 'qr' | future types
        "scan_payload": scan_payload,  # the raw QR string we scanned
    }
    if entry_ref:
        doc["entry_ref"] = entry_ref
    ins = _passages().insert_one(doc)
    return ins.inserted_id


# ────────────────────────────────────────────────────────────────────────────────
# Small utils
# ────────────────────────────────────────────────────────────────────────────────
def slugify(s: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "-", (s or "").strip().lower()).strip("-")


def load_image_bytes_to_bgr(img_bytes: bytes):
    arr = np.frombuffer(img_bytes, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None and Image is not None:
        bgr = np.array(Image.open(io.BytesIO(img_bytes)).convert("RGB"))[:, :, ::-1]
    return bgr


def assess_quality(bgr, bbox):
    """
    Quick heuristics to refuse bad frames & simple spoof cuts.
    bbox format: [x1,y1,x2,y2]
    """
    MIN_FACE_RATIO = float(os.getenv("MIN_FACE_RATIO", "0.50"))
    MIN_BLUR = float(os.getenv("MIN_BLUR", "80"))
    MIN_BRIGHT = float(os.getenv("MIN_BRIGHT", "0.12"))
    MAX_BRIGHT = float(os.getenv("MAX_BRIGHT", "0.85"))
    MIN_GRAD_STD = float(os.getenv("MIN_GRAD_STD", "8"))
    MAX_SPECULAR = float(os.getenv("MAX_SPECULAR", "0.30"))

    h, w = bgr.shape[:2]
    x1, y1, x2, y2 = map(int, bbox)
    x1 = max(0, min(w - 1, x1))
    x2 = max(0, min(w - 1, x2))
    y1 = max(0, min(h - 1, y1))
    y2 = max(0, min(h - 1, y2))
    if x2 <= x1 or y2 <= y1:
        return dict(face_ratio=0, blur=0, bright=0, grad_std=0, specular=0, ready=False)

    face = bgr[y1:y2, x1:x2]
    gray = cv2.cvtColor(face, cv2.COLOR_BGR2GRAY)
    blur = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    bright = float(gray.mean()) / 255.0

    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad_std = float(np.hypot(gx, gy).std())

    specular = float((gray > 245).sum()) / float(gray.size)

    face_ratio = max((y2 - y1) / float(h), (x2 - x1) / float(w))
    spoof = (grad_std < MIN_GRAD_STD) or (specular > MAX_SPECULAR)
    ready = (
        face_ratio >= MIN_FACE_RATIO
        and blur >= MIN_BLUR
        and MIN_BRIGHT <= bright <= MAX_BRIGHT
        and grad_std >= MIN_GRAD_STD
        and not spoof
    )
    return dict(
        face_ratio=face_ratio,
        blur=blur,
        bright=bright,
        grad_std=grad_std,
        specular=specular,
        ready=ready,
        spoof=spoof,
    )


# Gallery cache
_gallery = {"vecs": None, "meta": None, "ts": 0.0}


def _load_gallery():
    vecs, meta = [], []
    people = _c()["people"]
    for doc in people.find(
        {},
        {
            "embedding": 1,
            "name": 1,
            "company": 1,
            "email": 1,
            "contact": 1,
            "photo_file_id": 1,
            "qr_code": 1,
        },
    ):
        emb = doc.get("embedding")
        if not emb:
            continue
        vecs.append(np.asarray(emb, dtype=np.float32))
        meta.append(
            {
                "_id": doc["_id"],
                "name": doc.get("name"),
                "company": doc.get("company"),
                "email": doc.get("email"),
                "contact": doc.get("contact"),
                "photo_file_id": doc.get("photo_file_id"),
                "qr_code": doc.get("qr_code"),
            }
        )
    if not vecs:
        _gallery["vecs"] = None
        _gallery["meta"] = None
        _gallery["ts"] = time.time()
        return
    _gallery["vecs"] = np.stack(vecs, axis=0)
    _gallery["meta"] = meta
    _gallery["ts"] = time.time()


def _get_gallery():
    now = time.time()
    if (_gallery["vecs"] is None) or (now - _gallery["ts"] > 30.0):
        _gallery["vecs"], _gallery["meta"] = _load_gallery()
        _gallery["ts"] = now
    return _gallery["vecs"], _gallery["meta"]


def _best_match_vec(emb):
    G, meta = _get_gallery()
    if G is None:
        return None, 0.0
    emb = emb.astype(np.float32)
    emb = emb / (np.linalg.norm(emb) + 1e-9)
    sims = np.dot(G, emb)
    idx = int(np.argmax(sims))
    return meta[idx], float(sims[idx])


# ────────────────────────────────────────────────────────────────────────────────
# Pages
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.get("/gate/select")
@_require_login
def gate_login():
    return render_template("gate_login.html", title="Gate Station Select")


@turn_bp.get("/gate")
@_require_login
def gate_station():
    if not session.get("turn_device_id"):
        return redirect(url_for("turn.gate_login"))
    dev = _turns().find_one({"_id": ObjectId(session["turn_device_id"])})
    return render_template(
        "gate.html",
        title="Gate Station",
        gate_mode=session.get("turn_mode", "entry"),
        turnstile_id=session.get("turn_device_id"),
        turnstile_name=session.get("turn_device_name"),
        turnstile_base=dev.get("base_url") if dev else "",
    )


@turn_bp.get("/turn/<slug>/<mode>")
@_require_login
def choose_turnstile(slug, mode):
    mode = (mode or "").lower()
    if mode not in ("entry", "exit"):
        return abort(400)
    dev = _turns().find_one({"slug": slugify(slug), "enabled": True})
    if not dev:
        return abort(404)
    session["turn_mode"] = mode
    session["turn_device_id"] = str(dev["_id"])
    session["turn_device_name"] = dev["name"]
    return redirect(url_for("turn.gate_login"))


# ────────────────────────────────────────────────────────────────────────────────
# Session (bind/heartbeat)
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.post("/gate/start")
@_require_login
def gate_start():
    js = request.get_json(force=True)
    tid = js.get("turnstile_id")
    prefer = (js.get("mode") or "entry").lower()
    try:
        dev = _turns().find_one({"_id": ObjectId(tid), "enabled": True})
    except Exception:
        dev = None
    if not dev:
        return jsonify({"ok": False, "error": "device not found"}), 404
    session["turn_device_id"] = str(dev["_id"])
    session["turn_device_name"] = dev["name"]
    session["turn_mode"] = prefer if prefer in ("entry", "exit") else "entry"
    session.modified = True
    return jsonify(
        {"ok": True, "assigned_mode": session["turn_mode"], "device": dev["name"]}
    )


@turn_bp.get("/api/gate/session")
@_require_login
def api_gate_session_get():
    return jsonify(
        {
            "ok": True,
            "mode": session.get("turn_mode"),
            "turnstile_id": session.get("turn_device_id"),
            "turnstile_name": session.get("turn_device_name"),
        }
    )


@turn_bp.post("/api/gate/session")
@_require_login
def api_gate_session_set():
    js = request.get_json(force=True, silent=True) or {}
    tid = js.get("turnstile_id")
    mode = (js.get("mode") or "entry").lower()
    try:
        dev = _turns().find_one({"_id": ObjectId(tid), "enabled": True})
    except Exception:
        dev = None
    if not dev:
        return jsonify({"ok": False, "error": "device not found"}), 404
    session["turn_device_id"] = str(dev["_id"])
    session["turn_device_name"] = dev["name"]
    session["turn_mode"] = "exit" if mode == "exit" else "entry"
    session.modified = True
    return jsonify(
        {
            "ok": True,
            "turnstile_id": session["turn_device_id"],
            "mode": session["turn_mode"],
        }
    )


@turn_bp.post("/api/session/heartbeat")
@_require_login
def api_session_heartbeat():
    return jsonify({"ok": True})


@turn_bp.post("/api/session/release")
@_require_login
def api_session_release():
    for k in ("turn_device_id", "turn_device_name", "turn_mode"):
        session.pop(k, None)
    return jsonify({"ok": True})


# ────────────────────────────────────────────────────────────────────────────────
# Public list for operators (id/name/base_url only)
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.get("/api/turnstiles_public")
@_require_login
def api_turnstiles_public():
    rows = []
    for d in _turns().find({"enabled": True}).sort([("name", 1)]):
        rows.append(
            {
                "_id": str(d["_id"]),
                "name": d.get("name"),
                "base_url": d.get("base_url") or "",
            }
        )
    return jsonify({"ok": True, "data": rows})


# ────────────────────────────────────────────────────────────────────────────────
# Relay helper
# ────────────────────────────────────────────────────────────────────────────────
def _relay_pulse_for_device(dev: dict, mode: str) -> Tuple[bool, str, int, float, str]:
    """
    Pulse the proper pin on the configured device via an appropriate driver.
    Returns: ok, err, pin, seconds, resolved_base
    """
    base_raw = (dev.get("base_url") or "").strip()
    base = resolve_env_base(base_raw) or base_raw  # map @LIVE / @LOCAL to .env roots
    pin = int(dev.get("entry_pin") if mode == "entry" else dev.get("exit_pin"))
    sec = float(dev.get("toggle_period", 1.0))
    drv = choose_driver(base)
    ok, err = drv.toggle(base, pin, sec, DEFAULT_ACTIVE_LOW)
    return ok, (err or ""), pin, sec, base


# ────────────────────────────────────────────────────────────────────────────────
# Verify & Open — main API used by gate_live.js
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.post("/api/gate/verify_open")
@_require_login
def api_gate_verify_open():
    FACE_THRESHOLD = current_app.config["FACE_THRESHOLD"]

    f = request.files.get("frame")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "no frame"}), 400
    frame_bytes = f.read()

    mode = (request.form.get("mode") or session.get("turn_mode") or "entry").lower()
    if mode not in ("entry", "exit"):
        mode = "entry"

    bgr = load_image_bytes_to_bgr(frame_bytes)
    if bgr is None:
        return jsonify({"ok": False, "error": "bad image"}), 400

    faces = _fa().get(bgr)
    face_count = len(faces)
    if face_count == 0:
        return (
            jsonify(
                {"ok": True, "verified": False, "opened": False, "reason": "No face"}
            ),
            200,
        )
    if face_count > 1:
        return (
            jsonify(
                {
                    "ok": True,
                    "verified": False,
                    "opened": False,
                    "reason": "Multiple faces",
                }
            ),
            200,
        )

    # pick largest face
    faces = sorted(
        faces,
        key=lambda f: max(1, int((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))),
        reverse=True,
    )
    bbox = faces[0].bbox
    q = assess_quality(bgr, bbox)
    if not q["ready"]:
        return (
            jsonify(
                {
                    "ok": True,
                    "verified": False,
                    "opened": False,
                    "reason": "Frame not clear",
                }
            ),
            200,
        )

    emb = np.asarray(faces[0].normed_embedding, dtype=np.float32)
    cand, sim = _best_match_vec(emb)
    sim = float(max(0.0, sim or 0.0))
    verified = bool(cand and sim >= FACE_THRESHOLD)

    resp = {
        "ok": True,
        "verified": verified,
        "similarity": round(sim, 4),
        "threshold": float(FACE_THRESHOLD),
        "opened": False,
        "face_count": face_count,
        "ready": bool(q["ready"]),
    }
    if not verified:
        return jsonify(resp), 200

        # Attach person meta for UI + presence/logs
    person_meta = {
        "name": cand.get("name"),
        "email": cand.get("email"),
        "contact": cand.get("contact"),
        "company": cand.get("company"),
        "qr_code": cand.get("qr_code"),
        "photo": (
            f"/img/{str(cand.get('photo_file_id'))}"
            if cand.get("photo_file_id")
            else None
        ),
    }

    resp["person"] = person_meta

    # Resolve device to operate
    dev = None
    tid = request.form.get("turnstile_id") or session.get("turn_device_id")
    try:
        if tid:
            dev = _turns().find_one({"_id": ObjectId(tid), "enabled": True})
    except Exception:
        dev = None

    if not dev:
        resp["turnstile"] = {
            "device": None,
            "mode": mode,
            "gate_opened": False,
            "error": "No device bound",
        }
        # log as verified but unopened
        _c()["t_logs"].insert_one(
            {
                "timestamp": _now_iso(),
                "ts_utc": datetime.datetime.utcnow(),
                "date_ist": _now_ist_dt().date().isoformat(),
                "hour_ist": _now_ist_dt().hour,
                "verified": True,
                "mode": mode,
                "device_id": None,
                "device_name": None,
                "person_id": cand["_id"],
                "name": cand.get("name"),
                "contact": cand.get("contact"),
                "similarity": float(sim),
                "captured_urls": {},
                "snapshot_file_id": None,
                "relay": {
                    "base_url": None,
                    "pin": 0,
                    "toggle_period": 0,
                    "ok": False,
                    "error": "No device bound",
                },
            }
        )
        return jsonify(resp), 200

    # ── Movement state guard + cooldowns/debounces
    pid = cand["_id"]
    pres = _presence_get(pid)
    now_utc = datetime.datetime.utcnow()

    # Already inside trying to entry again
    if mode == "entry" and pres and pres.get("inside"):
        since = pres.get("entry_time")
        at = pres.get("entry_device_name") or "unknown gate"
        msg = f"Already inside since {since} at {at}. Exit first."
        resp["turnstile"] = {
            "device": dev.get("name"),
            "mode": mode,
            "gate_opened": False,
            "error": msg,
        }
        _c()["t_logs"].insert_one(
            {
                "timestamp": _now_iso(),
                "ts_utc": now_utc,
                "date_ist": _now_ist_dt().date().isoformat(),
                "hour_ist": _now_ist_dt().hour,
                "verified": True,
                "mode": mode,
                "device_id": dev.get("_id"),
                "device_name": dev.get("name"),
                "person_id": pid,
                "name": cand.get("name"),
                "contact": cand.get("contact"),
                "similarity": float(sim),
                "relay": {
                    "base_url": dev.get("base_url"),
                    "pin": 0,
                    "toggle_period": 0,
                    "ok": False,
                    "error": "blocked_reentry_already_inside",
                },
            }
        )
        return jsonify(resp), 200

    # Re-entry too soon after exit (cooldown)
    if mode == "entry" and pres and not pres.get("inside"):
        last_exit = pres.get("last_exit_ts_utc")
        if last_exit and (now_utc - last_exit).total_seconds() < ENTRY_REENTRY_COOLDOWN:
            wait = ENTRY_REENTRY_COOLDOWN - int((now_utc - last_exit).total_seconds())
            msg = f"Recent exit. Re-entry allowed in {wait}s."
            resp["turnstile"] = {
                "device": dev.get("name"),
                "mode": mode,
                "gate_opened": False,
                "error": msg,
            }
            _c()["t_logs"].insert_one(
                {
                    "timestamp": _now_iso(),
                    "ts_utc": now_utc,
                    "date_ist": _now_ist_dt().date().isoformat(),
                    "hour_ist": _now_ist_dt().hour,
                    "verified": True,
                    "mode": mode,
                    "device_id": dev.get("_id"),
                    "device_name": dev.get("name"),
                    "person_id": pid,
                    "name": cand.get("name"),
                    "contact": cand.get("contact"),
                    "similarity": float(sim),
                    "relay": {
                        "base_url": dev.get("base_url"),
                        "pin": 0,
                        "toggle_period": 0,
                        "ok": False,
                        "error": "blocked_reentry_cooldown",
                    },
                }
            )
            return jsonify(resp), 200

        # Duplicate entry debounce (back-to-back entries)
        last_entry = pres.get("entry_ts_utc")
        if last_entry and (now_utc - last_entry).total_seconds() < ENTRY_DUP_COOLDOWN:
            msg = "Duplicate entry ignored (debounce)."
            resp["turnstile"] = {
                "device": dev.get("name"),
                "mode": mode,
                "gate_opened": False,
                "error": msg,
            }
            _c()["t_logs"].insert_one(
                {
                    "timestamp": _now_iso(),
                    "ts_utc": now_utc,
                    "date_ist": _now_ist_dt().date().isoformat(),
                    "hour_ist": _now_ist_dt().hour,
                    "verified": True,
                    "mode": mode,
                    "device_id": dev.get("_id"),
                    "device_name": dev.get("name"),
                    "person_id": pid,
                    "name": cand.get("name"),
                    "contact": cand.get("contact"),
                    "similarity": float(sim),
                    "relay": {
                        "base_url": dev.get("base_url"),
                        "pin": 0,
                        "toggle_period": 0,
                        "ok": False,
                        "error": "blocked_duplicate_entry",
                    },
                }
            )
            return jsonify(resp), 200

    # Exit without an active entry
    if mode == "exit" and (not pres or not pres.get("inside")):
        msg = "No active entry to exit."
        resp["turnstile"] = {
            "device": dev.get("name"),
            "mode": mode,
            "gate_opened": False,
            "error": msg,
        }
        _c()["t_logs"].insert_one(
            {
                "timestamp": _now_iso(),
                "ts_utc": now_utc,
                "date_ist": _now_ist_dt().date().isoformat(),
                "hour_ist": _now_ist_dt().hour,
                "verified": True,
                "mode": mode,
                "device_id": dev.get("_id"),
                "device_name": dev.get("name"),
                "person_id": pid,
                "name": cand.get("name"),
                "contact": cand.get("contact"),
                "similarity": float(sim),
                "relay": {
                    "base_url": dev.get("base_url"),
                    "pin": 0,
                    "toggle_period": 0,
                    "ok": False,
                    "error": "blocked_exit_without_entry",
                },
            }
        )
        return jsonify(resp), 200

    # Duplicate exit debounce
    if mode == "exit" and pres:
        last_exit = pres.get("last_exit_ts_utc")
        if last_exit and (now_utc - last_exit).total_seconds() < EXIT_DUP_COOLDOWN:
            msg = "Duplicate exit ignored (debounce)."
            resp["turnstile"] = {
                "device": dev.get("name"),
                "mode": mode,
                "gate_opened": False,
                "error": msg,
            }
            _c()["t_logs"].insert_one(
                {
                    "timestamp": _now_iso(),
                    "ts_utc": now_utc,
                    "date_ist": _now_ist_dt().date().isoformat(),
                    "hour_ist": _now_ist_dt().hour,
                    "verified": True,
                    "mode": mode,
                    "device_id": dev.get("_id"),
                    "device_name": dev.get("name"),
                    "person_id": pid,
                    "name": cand.get("name"),
                    "contact": cand.get("contact"),
                    "similarity": float(sim),
                    "relay": {
                        "base_url": dev.get("base_url"),
                        "pin": 0,
                        "toggle_period": 0,
                        "ok": False,
                        "error": "blocked_duplicate_exit",
                    },
                }
            )
            return jsonify(resp), 200

    # ── Pulse the relay
    ok, err, pin, sec, base = _relay_pulse_for_device(dev, mode)
    resp["opened"] = bool(ok)
    resp["turnstile"] = {
        "device": dev.get("name"),
        "mode": mode,
        "gate_opened": bool(ok),
        "error": "" if ok else (err or "relay error"),
    }

    # ── Record movement only if gate actually opened
    if ok:
        if mode == "entry":
            entry_id = _passages_insert("entry", pid, person_meta, dev, sim)
            _presence_set_entry(pid, person_meta, dev, entry_id, sim)
        else:
            entry_ref = pres.get("last_entry_id") if pres else None
            _passages_insert("exit", pid, person_meta, dev, sim, entry_ref=entry_ref)
            _presence_set_exit(pid, person_meta, dev, entry_ref, sim)

    # Keep legacy log shape
    _c()["t_logs"].insert_one(
        {
            "timestamp": _now_iso(),
            "ts_utc": datetime.datetime.utcnow(),
            "date_ist": _now_ist_dt().date().isoformat(),
            "hour_ist": _now_ist_dt().hour,
            "verified": True,
            "mode": mode,
            "device_id": dev.get("_id"),
            "device_name": dev.get("name"),
            "person_id": pid,
            "name": cand.get("name"),
            "contact": cand.get("contact"),
            "similarity": float(sim),
            "captured_urls": {},
            "snapshot_file_id": None,
            "relay": {
                "base_url": base,
                "pin": pin,
                "toggle_period": sec,
                "ok": bool(ok),
                "error": err or "",
            },
        }
    )
    return jsonify(resp), 200


# ────────────────────────────────────────────────────────────────────────────────
# Device CRUD (superadmin UI uses these)
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.get("/admin/turnstiles")
@_require_login
def turnstiles_page():
    return render_template("turnstiles.html", title="Turnstiles")


@turn_bp.get("/api/turnstiles")
@_require_login
def api_turnstiles_list():
    rows = []
    for d in _turns().find().sort([("name", 1)]):
        tp = float(d.get("toggle_period", 1.0))
        en = bool(d.get("enabled", True))
        rows.append(
            {
                "_id": str(d["_id"]),
                "name": d.get("name"),
                "slug": d.get("slug"),
                "base_url": d.get("base_url"),
                "entry_pin": d.get("entry_pin"),
                "exit_pin": d.get("exit_pin"),
                "toggle_period": tp,
                "enabled": en,
                # legacy aliases for any older front-end
                "pin_entry": d.get("entry_pin"),
                "pin_exit": d.get("exit_pin"),
                "toggle_sec": tp,
                "active": en,
                "created_at": d.get("created_at"),
            }
        )
    return jsonify({"ok": True, "data": rows})


@turn_bp.post("/api/turnstiles")
@_require_login
def api_turnstiles_create():
    js = request.get_json(force=True, silent=True) or {}
    name = (js.get("name") or "").strip()
    base_url = (js.get("base_url") or "").strip().rstrip("/")
    entry_pin = int(js.get("entry_pin") or js.get("pin_entry") or 18)
    exit_pin = int(js.get("exit_pin") or js.get("pin_exit") or 25)
    toggle_period = float(js.get("toggle_period") or js.get("toggle_sec") or 1.0)
    enabled = js.get("enabled")
    if enabled is None:
        enabled = bool(js.get("active", True))
    if not name or not base_url:
        return jsonify({"ok": False, "error": "name and base_url required"}), 400
    try:
        _turns().insert_one(
            {
                "name": name,
                "slug": slugify(name),
                "base_url": base_url,
                "entry_pin": entry_pin,
                "exit_pin": exit_pin,
                "toggle_period": toggle_period,
                "enabled": bool(enabled),
                "created_at": _now_iso(),
            }
        )
        return jsonify({"ok": True})
    except Exception:
        return (
            jsonify({"ok": False, "error": "Device with that name already exists"}),
            409,
        )


@turn_bp.patch("/api/turnstiles/<tid>")
@_require_login
def api_turnstiles_update(tid):
    try:
        _id = ObjectId(tid)
    except Exception:
        return jsonify({"ok": False, "error": "bad id"}), 400
    js = request.get_json(force=True, silent=True) or {}
    updates = {}
    if "name" in js and js["name"]:
        updates["name"] = js["name"].strip()
        updates["slug"] = slugify(updates["name"])
    if "base_url" in js and js["base_url"]:
        updates["base_url"] = js["base_url"].strip().rstrip("/")
    if "entry_pin" in js or "pin_entry" in js:
        updates["entry_pin"] = int(js.get("entry_pin") or js.get("pin_entry"))
    if "exit_pin" in js or "pin_exit" in js:
        updates["exit_pin"] = int(js.get("exit_pin") or js.get("pin_exit"))
    if any(k in js for k in ("toggle_period", "toggle_sec")):
        updates["toggle_period"] = float(
            js.get("toggle_period") or js.get("toggle_sec")
        )
    if "enabled" in js or "active" in js:
        updates["enabled"] = bool(
            js.get("enabled") if "enabled" in js else js.get("active")
        )
    if not updates:
        return jsonify({"ok": False, "error": "no updates"}), 400
    _turns().update_one({"_id": _id}, {"$set": updates})
    return jsonify({"ok": True})


@turn_bp.delete("/api/turnstiles/<tid>")
@_require_login
def api_turnstiles_delete(tid):
    try:
        _id = ObjectId(tid)
    except Exception:
        return jsonify({"ok": False, "error": "bad id"}), 400
    _turns().delete_one({"_id": _id})
    return jsonify({"ok": True})


# Simple “assign person -> device” mapping (optional)
@turn_bp.post("/api/assign_turnstile")
@_require_login
def api_assign_turnstile():
    js = request.get_json(force=True, silent=True) or {}
    pid = js.get("person_id")
    did = js.get("device_id")
    if not pid or not did:
        return jsonify({"ok": False, "error": "person_id and device_id required"}), 400
    try:
        _pid = ObjectId(pid)
        _did = ObjectId(did)
    except Exception:
        return jsonify({"ok": False, "error": "bad id(s)"}), 400
    person = _c()["people"].find_one({"_id": _pid}, {"name": 1})
    device = _turns().find_one({"_id": _did})
    if not person or not device:
        return jsonify({"ok": False, "error": "person or device not found"}), 404
    _c()["t_assign"].update_one(
        {"person_id": _pid},
        {
            "$set": {
                "person_id": _pid,
                "person_name": person.get("name"),
                "device_id": _did,
                "device_name": device.get("name"),
                "updated_at": _now_iso(),
            }
        },
        upsert=True,
    )
    return jsonify({"ok": True})


# ────────────────────────────────────────────────────────────────────────────────
# Logs (for operator/admin tables)
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.get("/api/turn_logs")
@_require_login
def api_turn_logs():
    limit = int(request.args.get("limit", "50"))
    rows = []
    for v in _c()["t_logs"].find().sort([("_id", -1)]).limit(limit):
        rows.append(
            {
                "timestamp": v.get("timestamp"),
                "mode": v.get("mode"),
                "device_name": v.get("device_name"),
                "name": v.get("name"),
                "contact": v.get("contact"),
                "similarity": float(v.get("similarity", 0.0)),
                "snapshot": (
                    f"/turn_img/{str(v.get('snapshot_file_id'))}"
                    if v.get("snapshot_file_id")
                    else None
                ),
                "relay_ok": bool(v.get("relay", {}).get("ok", False)),
                "relay_err": v.get("relay", {}).get("error", ""),
            }
        )
    return jsonify({"ok": True, "data": rows})


# ────────────────────────────────────────────────────────────────────────────────
# Manual pulse test
# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.post("/api/turnstiles/<tid>/pulse")
@_require_login
def api_turnstiles_pulse(tid):
    where = (
        (request.args.get("where") or "").strip().lower()
        or (request.get_json(silent=True) or {}).get("where")
        or "entry"
    )
    if where not in ("entry", "exit"):
        return jsonify({"ok": False, "error": "where must be entry|exit"}), 400
    try:
        dev = _turns().find_one({"_id": ObjectId(tid)})
    except Exception:
        return jsonify({"ok": False, "error": "bad id"}), 400
    if not dev:
        return jsonify({"ok": False, "error": "device not found"}), 404
    ok, err, pin, sec, _ = _relay_pulse_for_device(dev, where)
    return jsonify(
        {
            "ok": bool(ok),
            "pin": pin,
            "seconds": sec,
            "error": "" if ok else (err or "relay error"),
        }
    )


# Back-compat route if an old front-end calls it
@turn_bp.post("/api/turnstiles/trigger")
@_require_login
def api_turnstiles_trigger():
    js = request.get_json(force=True, silent=True) or {}
    tid = js.get("turnstile_id")
    mode = (js.get("mode") or "entry").lower()
    if mode not in ("entry", "exit"):
        return jsonify({"ok": False, "error": "mode must be entry|exit"}), 400
    try:
        dev = _turns().find_one({"_id": ObjectId(tid)})
    except Exception:
        return jsonify({"ok": False, "error": "bad id"}), 400
    if not dev:
        return jsonify({"ok": False, "error": "device not found"}), 404
    ok, err, pin, sec, _ = _relay_pulse_for_device(dev, mode)
    return jsonify(
        {
            "ok": bool(ok),
            "pin": pin,
            "seconds": sec,
            "error": "" if ok else (err or "relay error"),
        }
    )


def _log_qr_event(
    person: dict,
    pid: ObjectId,
    mode: str,
    dev: Optional[dict],
    sim: float,
    qr_value: str,
    relay: dict,
    error_code: Optional[str] = None,
):
    now_ist = _now_ist_dt()
    _c()["t_logs"].insert_one(
        {
            "timestamp": _now_iso(),
            "ts_utc": datetime.datetime.utcnow(),
            "date_ist": now_ist.date().isoformat(),
            "hour_ist": now_ist.hour,
            "verified": True,
            "mode": mode,
            "device_id": dev.get("_id") if dev else None,
            "device_name": dev.get("name") if dev else None,
            "person_id": pid,
            "name": person.get("name"),
            "contact": person.get("contact"),
            "company": person.get("company"),
            "similarity": float(sim),
            "scan_source": "qr",
            "scan_payload": qr_value,
            "captured_urls": {},
            "snapshot_file_id": None,
            "relay": relay,
            "error_code": error_code,
        }
    )

# ────────────────────────────────────────────────────────────────────────────────
@turn_bp.post("/api/gate/qr_open")
@_require_login
def api_gate_qr_open():
    js = request.get_json(force=True, silent=True) or {}

    # ---- RAW QR STRING FROM FRONTEND ----
    qr_raw = (js.get("qr") or "").strip()
    mode = (js.get("mode") or "entry").lower()
    if mode not in ("entry", "exit"):
        mode = "entry"

    raw_tid = (js.get("turnstile_id") or js.get("device_id") or "").strip()

    # Basic presence check
    if not qr_raw or not raw_tid:
        return jsonify({"ok": False, "error": "qr and turnstile_id required"}), 400

    # ---- NORMALISE QR EXACTLY LIKE /operator/api/qr_lookup ----
    # QR payload is multiline; the real code is the last non-empty line.
    lines = [
        s.strip()
        for s in qr_raw.replace("\r\n", "\n").split("\n")
        if s.strip()
    ]
    if not lines:
        return jsonify({"ok": False, "error": "QR code empty"}), 400

    qr = lines[-1]  # e.g. "APTPL26081"

    # ---- RESOLVE DEVICE (BY id / slug / name) ----
    dev = None

    # 1) Try as ObjectId
    try:
        if len(raw_tid) == 24:
            dev = _turns().find_one({"_id": ObjectId(raw_tid), "enabled": True})
    except Exception:
        dev = None

    # 2) Fallback: slug / name
    if dev is None:
        dev = _turns().find_one(
            {
                "enabled": True,
                "$or": [
                    {"slug": raw_tid},
                    {"name": raw_tid},
                ],
            }
        )

    if not dev:
        return jsonify({"ok": False, "error": "Turnstile not found or disabled"}), 404

    # ---- PERMISSIONS: operator / turnstile / admins only ----
    mods = session.get("modules") or []
    role = (session.get("role") or "").lower()
    if (
        "operator" not in mods
        and "turnstile" not in mods
        and role not in ("superadmin", "admin")
    ):
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    # ---- LOOKUP PERSON BY NORMALISED QR ----
    person = _c()["people"].find_one({"qr_code": qr})
    if not person:
        return jsonify({"ok": False, "error": "QR not registered"}), 404

    pid = person["_id"]
    meta = {
        "name": person.get("name"),
        "email": person.get("email"),
        "contact": person.get("contact"),
        "company": person.get("company"),
        "qr_code": person.get("qr_code"),
    }

    pres = _presence_get(pid)
    inside = bool(pres.get("inside")) if pres else False

    now_ist = _now_ist_dt()
    now_iso = _now_iso()
    now_utc = datetime.datetime.utcnow()

    # ---- MOVEMENT SANITY: IMPOSSIBLE STATES ----
    if mode == "entry" and inside:
        _c()["t_logs"].insert_one(
            {
                "timestamp": now_iso,
                "ts_utc": now_utc,
                "date_ist": now_ist.date().isoformat(),
                "hour_ist": now_ist.hour,
                "verified": True,  # authorised movement
                "method": "qr",
                "mode": mode,
                "device_id": dev["_id"],
                "device_name": dev.get("name"),
                "person_id": pid,
                "name": meta["name"],
                "company": meta["company"],
                "contact": meta["contact"],
                "similarity": 0.0,
                "qr_code": qr,
                "relay": {
                    "base_url": dev.get("base_url"),
                    "pin": 0,
                    "toggle_period": 0,
                    "ok": False,
                    "error": "blocked_already_inside",
                },
            }
        )
        return (
            jsonify(
                {
                    "ok": False,
                    "opened": False,
                    "error": "Person is already marked as inside",
                }
            ),
            400,
        )

    if mode == "exit" and not inside:
        _c()["t_logs"].insert_one(
            {
                "timestamp": now_iso,
                "ts_utc": now_utc,
                "date_ist": now_ist.date().isoformat(),
                "hour_ist": now_ist.hour,
                "verified": True,
                "method": "qr",
                "mode": mode,
                "device_id": dev["_id"],
                "device_name": dev.get("name"),
                "person_id": pid,
                "name": meta["name"],
                "company": meta["company"],
                "contact": meta["contact"],
                "similarity": 0.0,
                "qr_code": qr,
                "relay": {
                    "base_url": dev.get("base_url"),
                    "pin": 0,
                    "toggle_period": 0,
                    "ok": False,
                    "error": "blocked_already_outside",
                },
            }
        )
        return (
            jsonify(
                {
                    "ok": False,
                    "opened": False,
                    "error": "Person is already outside / no active entry",
                }
            ),
            400,
        )

    # ---- PULSE RELAY ----
    ok, err, pin, sec, base = _relay_pulse_for_device(dev, mode)
    sim = 0.0  # for QR we keep similarity 0; it's ID-based, not face-sim-based

    # ---- UPDATE PASSAGES + PRESENCE WHEN GATE ACTUALLY OPENS ----
    if ok:
        if mode == "entry":
            entry_id = _passages_insert(
                "entry",
                pid,
                meta,
                dev,
                sim,
                scan_source="qr",
                scan_payload=qr,
            )
            _presence_set_entry(pid, meta, dev, entry_id, sim)
        else:
            entry_ref = pres.get("last_entry_id") if pres else None
            _passages_insert(
                "exit",
                pid,
                meta,
                dev,
                sim,
                entry_ref=entry_ref,
                scan_source="qr",
                scan_payload=qr,
            )
            _presence_set_exit(pid, meta, dev, entry_ref, sim)

    # ---- LEGACY LOG SHAPE FOR t_logs ----
    _c()["t_logs"].insert_one(
        {
            "timestamp": now_iso,
            "ts_utc": now_utc,
            "date_ist": now_ist.date().isoformat(),
            "hour_ist": now_ist.hour,
            "verified": True,
            "method": "qr",
            "mode": mode,
            "device_id": dev["_id"],
            "device_name": dev.get("name"),
            "person_id": pid,
            "name": meta["name"],
            "company": meta["company"],
            "contact": meta["contact"],
            "similarity": sim,
            "qr_code": qr,
            "relay": {
                "base_url": base,
                "pin": pin,
                "toggle_period": sec,
                "ok": bool(ok),
                "error": err or "",
            },
        }
    )

    return jsonify(
        {
            "ok": True,
            "opened": bool(ok),
            "person": {
                "id": str(pid),
                "name": meta["name"],
                "company": meta["company"],
                "contact": meta["contact"],
                "email": meta["email"],
            },
            "turnstile": {
                "id": str(dev["_id"]),
                "name": dev.get("name"),
                "mode": mode,
                "gate_opened": bool(ok),
                "error": "" if ok else (err or "Relay error"),
            },
        }
    )


# ----- END OF FILE -----#

# operator_dash.py
# -*- coding: utf-8 -*-
# Operator dashboard (role/module-aware)
from flask import (
    Blueprint,
    render_template,
    jsonify,
    current_app,
    session,
    redirect,
    url_for,
    request,
)

operator_bp = Blueprint("operator", __name__)


# ---- small helpers ----
def _require_login(fn):
    from functools import wraps

    @wraps(fn)
    def wrap(*a, **k):
        if not session.get("logged_in"):
            return redirect(url_for("options_page"))
        return fn(*a, **k)

    return wrap


def _has_module(mod: str) -> bool:
    mods = session.get("modules") or []
    return bool(session.get("logged_in") and mod in mods)


def _now_ist_dt():
    # app.config provides a callable set in app.py
    return current_app.config["now_ist_dt"]()


def _c():
    # quick alias to all collections (see app.config in app.py)
    return current_app.config["COLLECTIONS"]


# ---- pages ----
@operator_bp.get("/operator/dashboard")
@_require_login
def dashboard():
    # hard-enforce module permission to prevent deep-linking
    if not _has_module("operator"):
        from flask import abort

        return abort(403)
    return render_template("operator.html", title="Operator Dashboard")


# ---- API ----
@operator_bp.get("/operator/api/analytics/today")
@_require_login
def api_analytics_today():
    if not _has_module("operator"):
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    now = _now_ist_dt()
    today = now.date().isoformat()
    hour_now = now.hour
    hours_elapsed = max(1, hour_now + 1)

    # ─────────────────────────────────────────────
    # 1) Aggregate from t_logs (single pass)
    # ─────────────────────────────────────────────
    entries_hour = [0] * 24
    exits_hour = [0] * 24
    per_dev_raw = {}  # key = str(device_id), value = {"entry": int, "exit": int}

    cur = _c()["t_logs"].find(
        {"date_ist": today, "verified": True},
        {"hour_ist": 1, "mode": 1, "device_id": 1},
    )
    for v in cur:
        mode = (v.get("mode") or "").lower()

        # hourly series
        try:
            h = int(v.get("hour_ist", 0))
        except Exception:
            h = None
        if h is not None and 0 <= h <= 23:
            if mode == "entry":
                entries_hour[h] += 1
            elif mode == "exit":
                exits_hour[h] += 1

        # per-device counts
        did = v.get("device_id")
        if did is not None:
            key = str(did)
            rec = per_dev_raw.setdefault(key, {"entry": 0, "exit": 0})
            if mode == "entry":
                rec["entry"] += 1
            elif mode == "exit":
                rec["exit"] += 1

    # totals from per-device aggregation
    entry_total = sum(r["entry"] for r in per_dev_raw.values())
    exit_total = sum(r["exit"] for r in per_dev_raw.values())

    # ─────────────────────────────────────────────
    # 2) Join with enabled turnstiles
    #    → this guarantees rows + Scan buttons
    # ─────────────────────────────────────────────
    per_device_counts = []
    for dev in _c()["t_turnstiles"].find({"enabled": True}).sort([("name", 1)]):
        key = str(dev["_id"])
        stats = per_dev_raw.get(key, {"entry": 0, "exit": 0})
        e = int(stats["entry"])
        x = int(stats["exit"])
        per_device_counts.append(
            {
                "device_id": key,
                "device_name": dev.get("name", "Device"),
                "entry": e,
                "exit": x,
                "total": e + x,
            }
        )

    labels = [f"{i:02d}:00" for i in range(hour_now + 1)]
    data = {
        "ok": True,
        "date": today,
        "summary": {
            "total_turnstiles": _c()["t_turnstiles"].count_documents({"enabled": True}),
            "devices_connected": 0,  # hook up live presence later if needed
            "entry_total": entry_total,
            "exit_total": exit_total,
            "avg_entry_per_hour": round(entry_total / hours_elapsed, 2),
            "avg_exit_per_hour": round(exit_total / hours_elapsed, 2),
        },
        "hourly": {
            "labels": labels,
            "entries": entries_hour[: hour_now + 1],
            "exits": exits_hour[: hour_now + 1],
        },
        # sort by total so "busy" devices float to top
        "per_device": sorted(per_device_counts, key=lambda d: d["total"], reverse=True),
    }
    return jsonify(data)


import re


@operator_bp.post("/operator/api/qr_lookup")
@_require_login
def api_qr_lookup():
    # hard-enforce module permission
    if not _has_module("operator"):
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    js = request.get_json(force=True, silent=True) or {}
    qr_raw = (js.get("qr") or "").strip()

    current_app.logger.info("QR_LOOKUP raw=%r", qr_raw)

    if not qr_raw:
        return jsonify({"ok": False, "error": "QR code required"}), 400

    # --- NORMALISE ---
    # Your QR payload is: "Name\nCompany\nEmail\nPhone\nAddress\nPurpose\nCODE"
    # We treat the last non-empty line as the actual code.
    lines = [s.strip() for s in qr_raw.replace("\r\n", "\n").split("\n") if s.strip()]
    if not lines:
        return jsonify({"ok": False, "error": "QR code empty"}), 400

    qr_code = lines[-1]  # e.g. "APTPL26081"
    current_app.logger.info("QR_LOOKUP normalized code=%r", qr_code)

    people = _c()["people"]

    p = people.find_one({"qr_code": qr_code})

    if not p:
        sample = list(
            people.find(
                {"qr_code": {"$regex": re.escape(qr_code), "$options": "i"}},
                {"qr_code": 1},
            ).limit(5)
        )
        current_app.logger.warning(
            "QR_LOOKUP not found. code=%r sample_candidates=%r",
            qr_code,
            sample,
        )
        return jsonify({"ok": False, "error": "QR not found"}), 404

    photo_id = p.get("photo_file_id")

    person = {
        "id": str(p["_id"]),
        "name": p.get("name"),
        "company": p.get("company"),
        "email": p.get("email"),
        "contact": p.get("contact"),
        "photo": f"/img/{photo_id}" if photo_id else None,
    }
    return jsonify({"ok": True, "person": person})


# end of operator_dash.py

# live_api.py — unified analytics API + device/session helpers + FRS feeds
from __future__ import annotations

import os
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

from flask import Blueprint, jsonify, request, current_app

try:
    from pymongo import MongoClient, ASCENDING, DESCENDING
except Exception as e:
    raise RuntimeError("pymongo is required: pip install pymongo") from e

try:
    from bson import ObjectId
except Exception:

    class ObjectId(str):  # shim for tests
        pass


bp = Blueprint("live_api", __name__, url_prefix="/api")

# ─────────────────────────────── DB helpers ───────────────────────────────


def _mongo_client():
    url = os.getenv("MONGO_URL", os.getenv("MONGO_URI", "mongodb://localhost:27017"))
    return MongoClient(url, serverSelectionTimeoutMS=3000)


def _main_db():
    """
    Primary app DB (FRS people/users). Prefer handle injected by Flask app:
      current_app.config["DB"] = mongo_client["SailNextFRS"]
    Fallback to env:
      MONGO_DB_MAIN or MONGO_DB (default: SailNextFRS)
    """
    db = current_app.config.get("DB") if current_app else None
    if db is not None:
        return db
    name = os.getenv("MONGO_DB_MAIN", os.getenv("MONGO_DB", "SailNextFRS"))
    return _mongo_client()[name]


def _turn_db():
    """
    Turnstile DB (counts/logs/turnstiles). Prefer handle injected by Flask app:
      current_app.config["TURN_DB"] = mongo_client["SailNextTurnstile"]
    Fallback to env:
      MONGO_DB_TURN (default: SailNextTurnstile)
    """
    db = current_app.config.get("TURN_DB") if current_app else None
    if db is not None:
        return db
    name = os.getenv("MONGO_DB_TURN", "SailNextTurnstile")
    return _mongo_client()[name]


def _existing_col(db, candidates: List[str]) -> str:
    """
    Pick the first existing collection from candidates to tolerate legacy names.
    """
    try:
        existing = set(db.list_collection_names())
    except Exception:
        existing = set()
    for c in candidates:
        if c in existing:
            return c
    return candidates[-1]


def tcol(name: str):
    """
    Robust collection picker that works with either naming scheme:
      logs / t_logs
      counts / t_counts
      turnstiles / t_turnstiles
      presence / t_presence
      groups
      live_sessions
    """
    db = _turn_db()
    table = {
        "logs": ["logs", "t_logs"],
        "counts": ["counts", "t_counts"],
        "devices": ["turnstiles", "t_turnstiles"],
        "presence": ["t_presence", "presence"],
        "groups": ["groups"],
        "live_sessions": ["live_sessions"],
        # Fallback: raw name
    }.get(name, [name])
    return db[_existing_col(db, table)]


def mcol(name: str):
    return _main_db()[name]


def oid(val: Any):
    try:
        return val if isinstance(val, ObjectId) else ObjectId(str(val))
    except Exception:
        return None


def sx(o: Any) -> Any:
    """Serialize ObjectId / datetime recursively to API-friendly forms."""
    if isinstance(o, ObjectId):
        return str(o)
    if isinstance(o, datetime):
        return o.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(o, list):
        return [sx(i) for i in o]
    if isinstance(o, dict):
        return {k: sx(v) for k, v in o.items()}
    return o


def _make_etag(*parts: str) -> str:
    """Weak ETag generator from a few stable parts."""
    h = hashlib.sha1()
    for p in parts:
        if p:
            h.update(str(p).encode("utf-8", "ignore"))
    return f'W/"{h.hexdigest()}"'


# ───────────────────────────── Time helpers (IST) ──────────────────────────

IST = timezone(timedelta(hours=5, minutes=30))


def today_ist_str() -> str:
    return datetime.now(IST).date().isoformat()


def each_day_ist(f: str, t: str) -> List[str]:
    d0 = datetime.fromisoformat(f).date()
    d1 = datetime.fromisoformat(t).date()
    if d1 < d0:
        d0, d1 = d1, d0
    out = []
    cur = d0
    while cur <= d1:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


# ───────────────────────────── Device helpers ──────────────────────────────


def _device_index() -> Dict[str, Dict[str, str]]:
    """Return a map for device id/slug/external id → {name, base_url}."""
    idx: Dict[str, Dict[str, str]] = {}
    try:
        for d in tcol("devices").find({}):
            did = str(d.get("_id"))
            name = d.get("name") or d.get("title") or "Device"
            base_url = d.get("base_url") or d.get("url") or ""
            idx[did] = {"name": name, "base_url": base_url}
            if d.get("slug"):
                idx[str(d["slug"])] = {"name": name, "base_url": base_url}
            if d.get("device_id"):
                idx[str(d["device_id"])] = {"name": name, "base_url": base_url}
    except Exception:
        pass
    return idx


def _name_for_device(dev_id: Any, device_map: Dict[str, Dict[str, str]]) -> str:
    if dev_id is None:
        return "Device"
    s = str(dev_id)
    return (device_map.get(s) or {}).get("name") or "Device"


def _snapshot_url(doc: dict) -> str:
    """Try common fields for snapshot image id and return /turn_img/..."""
    fid = (
        doc.get("snapshot_id")
        or doc.get("img_id")
        or doc.get("frame_id")
        or doc.get("snapshot")
    )
    if fid:
        try:
            fid = str(fid)
            return f"/turn_img/{fid}"
        except Exception:
            pass
    # raw URL already present
    if isinstance(doc.get("snapshot"), str) and doc["snapshot"].startswith(
        ("/", "http")
    ):
        return doc["snapshot"]
    return ""


# ───────────────────────────── Aggregators ─────────────────────────────────


def _per_device_from_counts(date_str: str, device_whitelist: List[str] | None):
    """
    Fast daily totals from counts docs:
      { date, device_id, device_name?, entry_count, exit_count }
    Joins with turnstiles for names if needed.
    """
    rows = []
    device_map = _device_index()
    q: Dict[str, Any] = {"date": date_str}
    for d in tcol("counts").find(q):
        did_raw = d.get("device_id")
        did = str(did_raw) if did_raw is not None else ""
        if device_whitelist and did not in device_whitelist:
            continue
        e = int(d.get("entry_count", 0))
        x = int(d.get("exit_count", 0))
        name = d.get("device_name") or _name_for_device(did_raw, device_map)
        rows.append(
            {
                "device_id": did or None,
                "device_name": name,
                "entry": e,
                "exit": x,
                "total": e + x,
            }
        )
    rows.sort(key=lambda r: (-r["total"], r["device_name"]))
    return rows


def _per_device_from_logs(date_str: str, device_whitelist: List[str] | None):
    """Fallback when counts are empty: aggregate logs into per-device totals."""
    devmap = _device_index()
    wl = set(device_whitelist or [])
    totals: Dict[str, Dict[str, int | str]] = {}

    q: Dict[str, Any] = {
        "date_ist": date_str,
        "verified": True,
        "relay.ok": True,  # only real gate opens
    }

    cur = tcol("logs").find(q, {"device_id": 1, "mode": 1})
    for v in cur:
        did = v.get("device_id")
        if did is None:
            continue
        s = str(did)
        if wl and (s not in wl and did not in wl):
            continue
        bucket = totals.setdefault(
            s,
            {
                "device_id": s,
                "device_name": _name_for_device(did, devmap),
                "entry": 0,
                "exit": 0,
                "total": 0,
            },
        )
        m = (v.get("mode") or "").lower()
        if m == "entry":
            bucket["entry"] += 1
        elif m == "exit":
            bucket["exit"] += 1
        bucket["total"] = bucket["entry"] + bucket["exit"]
    rows = list(totals.values())
    rows.sort(key=lambda r: (-int(r["total"]), r["device_name"]))
    return rows


def _hourly_from_logs(date_str: str, device_whitelist: List[str] | None):
    """
    Hourly series from verified logs:
      { date_ist, hour_ist, mode: entry/exit, verified, device_id }
    """
    entries = [0] * 24
    exits = [0] * 24
    q: Dict[str, Any] = {
        "date_ist": date_str,
        "verified": True,
        "relay.ok": True,  # only successful passes
    }
    cur = tcol("logs").find(q, {"hour_ist": 1, "mode": 1, "device_id": 1})
    wl = set(device_whitelist or [])
    for v in cur:
        if wl:
            did = v.get("device_id")
            if did is not None and str(did) not in wl and did not in wl:
                continue
        try:
            h = int(v.get("hour_ist", 0))
        except Exception:
            continue
        if 0 <= h <= 23:
            m = (v.get("mode") or "").lower()
            if m == "entry":
                entries[h] += 1
            elif m == "exit":
                exits[h] += 1
    labels = [f"{i:02d}:00" for i in range(24)]
    return labels, entries, exits


def _daily_totals(date_str: str, device_whitelist: List[str] | None):
    """
    Get per-device rows + daily totals for a date.

    Prefer fast daily counts from t_counts:
      { date, device_id, entry_count, exit_count }

    Fallback to aggregating t_logs when counts are missing.
    """
    # 1) try counts
    per_dev = _per_device_from_counts(date_str, device_whitelist=device_whitelist)
    used_counts = bool(per_dev)

    # 2) fallback to logs if no counts
    if not per_dev:
        per_dev = _per_device_from_logs(date_str, device_whitelist=device_whitelist)

    # 3) totals from the per-device rows we are actually showing
    entry_total = sum(int(r.get("entry", 0)) for r in per_dev)
    exit_total = sum(int(r.get("exit", 0)) for r in per_dev)

    return per_dev, entry_total, exit_total, used_counts


def _summary_from_series(
    entries: List[int], exits: List[int], extras: Dict[str, int] | None = None
):
    e_total = sum(entries)
    x_total = sum(exits)
    return {
        "entry_total": e_total,
        "exit_total": x_total,
        "avg_entry_per_hour": round(e_total / 24.0, 2),
        "avg_exit_per_hour": round(x_total / 24.0, 2),
        **(extras or {}),
    }


def _group_device_ids(gid: str | None) -> List[str] | None:
    if not gid:
        return None
    g = tcol("groups").find_one({"_id": oid(gid)})
    if not g:
        return None
    mem = g.get("members") or []
    return [str(x) for x in mem if x]


def _devices_connected_estimate() -> int:
    """Best-effort 'connected' counter."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(seconds=90)

    # 1) presence-style heartbeat
    try:
        col = tcol("presence")
        q = {
            "$or": [
                {"last_seen": {"$gte": since}},
                {"updated_at": {"$gte": since}},
                {"ts_utc": {"$gte": since}},
                {"heartbeat_at": {"$gte": since}},
            ]
        }
        n = int(col.count_documents(q))
        if n > 0:
            return n
    except Exception:
        pass

    # 2) live_sessions (written by gate client)
    try:
        ls = tcol("live_sessions")
        return int(ls.count_documents({"expireAt": {"$gte": now}}))
    except Exception:
        return 0


def _qr_hourly_from_logs(date_str: str, device_whitelist: List[str] | None):
    """
    Hourly series for QR-based movements only.
    Uses method='qr' OR scan_source='qr' and only successful relay.ok=True events.
    """
    scanned_entries = [0] * 24
    scanned_exits = [0] * 24

    q: Dict[str, Any] = {
        "date_ist": date_str,
        "verified": True,
        "relay.ok": True,
        "$or": [
            {"method": "qr"},
            {"scan_source": "qr"},
        ],
    }

    cur = tcol("logs").find(q, {"hour_ist": 1, "mode": 1, "device_id": 1})
    wl = set(device_whitelist or [])

    for v in cur:
        if wl:
            did = v.get("device_id")
            if did is not None and str(did) not in wl and did not in wl:
                continue
        try:
            h = int(v.get("hour_ist", 0))
        except Exception:
            continue
        if 0 <= h <= 23:
            m = (v.get("mode") or "").lower()
            if m == "entry":
                scanned_entries[h] += 1
            elif m == "exit":
                scanned_exits[h] += 1

    return scanned_entries, scanned_exits


# ───────────────────────────── Public device list ───────────────────────────


@bp.get("/turnstiles_public")
def turnstiles_public():
    """Public list for pickers/grouping."""
    out = []
    try:
        for d in tcol("devices").find({}).sort([("name", ASCENDING)]):
            out.append(
                {
                    "_id": sx(d.get("_id")),
                    "name": d.get("name") or d.get("title") or "Device",
                    "slug": d.get("slug") or "",
                    "base_url": d.get("base_url") or d.get("url") or "",
                    "enabled": d.get("enabled", True),
                }
            )
        return jsonify({"ok": True, "data": out})
    except Exception as e:
        return jsonify({"ok": False, "error": f"turnstiles_public failed: {e}"}), 500


# ───────────────────────────── Groups CRUD (minimal) ───────────────────────


@bp.get("/groups")
def groups_list():
    q: Dict[str, Any] = {}
    typ = (request.args.get("type") or "").strip()
    if typ:
        q["type"] = typ
    out = []
    try:
        for g in tcol("groups").find(q).sort([("updated_at", -1)]):
            out.append(
                {
                    "_id": sx(g.get("_id")),
                    "name": g.get("name") or g.get("title") or "Unnamed",
                    "type": g.get("type") or "",
                    "status": g.get("status") or "active",
                    "device_count": g.get("device_count")
                    or len(g.get("members") or []),
                    "updated_at": sx(g.get("updated_at")),
                }
            )
        return jsonify({"ok": True, "data": out})
    except Exception as e:
        return jsonify({"ok": False, "error": f"groups_list failed: {e}"}), 500


@bp.post("/groups")
def groups_create():
    try:
        js = request.get_json(force=True) or {}
        name = (js.get("name") or "").strip()
        gtype = (js.get("type") or "").strip() or "turnstile"
        members = js.get("members") or []
        if not name or not isinstance(members, list) or not members:
            return jsonify({"ok": False, "error": "name and members[] required"}), 400
        doc = {
            "name": name,
            "type": gtype,
            "members": [str(m) for m in members],
            "updated_at": datetime.now(timezone.utc),
        }
        ins = tcol("groups").insert_one(doc)
        return jsonify({"ok": True, "id": sx(ins.inserted_id)})
    except Exception as e:
        return jsonify({"ok": False, "error": f"groups_create failed: {e}"}), 500


# ───────────────────────────── Analytics (today/range) ─────────────────────


@bp.get("/analytics/today")
def analytics_today():
    try:
        today = today_ist_str()

        # Hourly series from logs (all sources)
        labels, ent, exi = _hourly_from_logs(today, device_whitelist=None)

        # Hourly QR-only series
        qr_ent_hourly, qr_exi_hourly = _qr_hourly_from_logs(
            today, device_whitelist=None
        )

        # Per-device + totals (from counts / logs)
        per_dev, entry_total, exit_total, _ = _daily_totals(
            today, device_whitelist=None
        )

        # QR totals from hourly QR series
        scanned_entry_total = sum(qr_ent_hourly)
        scanned_exit_total = sum(qr_exi_hourly)

        devices = tcol("devices")
        total = int(devices.count_documents({}))
        enabled = int(devices.count_documents({"enabled": True}))

        extras = {
            "total_turnstiles": enabled or total,
            "devices_connected": _devices_connected_estimate(),
        }

        # Start from hourly summary, then override totals and add QR stats
        summary = _summary_from_series(ent, exi, extras)
        summary.update(
            entry_total=entry_total,
            exit_total=exit_total,
            avg_entry_per_hour=round(entry_total / 24.0, 2),
            avg_exit_per_hour=round(exit_total / 24.0, 2),
            scanned_entry_total=scanned_entry_total,
            scanned_exit_total=scanned_exit_total,
            # aliases for older clients if any
            qr_entry_total=scanned_entry_total,
            qr_exit_total=scanned_exit_total,
        )

        etag = _make_etag(
            "today",
            today,
            summary.get("entry_total"),
            summary.get("exit_total"),
            summary.get("devices_connected"),
            summary.get("total_turnstiles"),
            summary.get("scanned_entry_total"),
            summary.get("scanned_exit_total"),
            (labels[0] if labels else ""),
            (labels[-1] if labels else ""),
        )
        inm = request.headers.get("If-None-Match") or ""
        if inm and inm == etag:
            return ("", 304, {"ETag": etag})

        payload = {
            "ok": True,
            "date": today,
            "summary": summary,
            "hourly": {
                "labels": labels,
                "entries": ent,
                "exits": exi,
                "scanned_entries": qr_ent_hourly,
                "scanned_exits": qr_exi_hourly,
            },
            "per_device": per_dev,
        }
        return jsonify(sx(payload)), 200, {"ETag": etag}
    except Exception as e:
        return jsonify({"ok": False, "error": f"analytics_today failed: {e}"}), 500


@bp.get("/operator/analytics/today")
def operator_analytics_today_alias():
    return analytics_today()


@bp.get("/analytics/groups/today")
def analytics_group_today():
    gid = request.args.get("group_id") or request.args.get("gid")
    try:
        members = _group_device_ids(gid) or []
        today = today_ist_str()

        labels, ent, exi = _hourly_from_logs(today, device_whitelist=members)
        qr_ent_hourly, qr_exi_hourly = _qr_hourly_from_logs(
            today, device_whitelist=members
        )

        per_dev, entry_total, exit_total, _ = _daily_totals(
            today, device_whitelist=members
        )

        scanned_entry_total = sum(qr_ent_hourly)
        scanned_exit_total = sum(qr_exi_hourly)

        devices = tcol("devices")
        total = int(devices.count_documents({}))
        enabled = int(devices.count_documents({"enabled": True}))

        extras = {
            "total_turnstiles": enabled or total,
            "devices_connected": _devices_connected_estimate(),
        }

        summary = _summary_from_series(ent, exi, extras)
        summary.update(
            entry_total=entry_total,
            exit_total=exit_total,
            avg_entry_per_hour=round(entry_total / 24.0, 2),
            avg_exit_per_hour=round(exit_total / 24.0, 2),
            scanned_entry_total=scanned_entry_total,
            scanned_exit_total=scanned_exit_total,
            qr_entry_total=scanned_entry_total,
            qr_exit_total=scanned_exit_total,
        )

        etag = _make_etag(
            "group",
            gid or "",
            today,
            summary.get("entry_total"),
            summary.get("exit_total"),
            summary.get("scanned_entry_total"),
            summary.get("scanned_exit_total"),
            (labels[0] if labels else ""),
            (labels[-1] if labels else ""),
        )
        inm = request.headers.get("If-None-Match") or ""
        if inm and inm == etag:
            return ("", 304, {"ETag": etag})

        payload = {
            "ok": True,
            "date": today,
            "type": "turnstile",
            "summary": summary,
            "hourly": {
                "labels": labels,
                "entries": ent,
                "exits": exi,
                "scanned_entries": qr_ent_hourly,
                "scanned_exits": qr_exi_hourly,
            },
            "per_device": per_dev,
        }
        return jsonify(sx(payload)), 200, {"ETag": etag}
    except Exception as e:
        return (
            jsonify({"ok": False, "error": f"analytics_group_today failed: {e}"}),
            500,
        )


@bp.get("/analytics/range")
def analytics_range():
    f = (request.args.get("from") or "").strip()
    t = (request.args.get("to") or "").strip() or f
    gid = request.args.get("group_id") or request.args.get("gid")
    if not f:
        return jsonify({"ok": False, "error": "from (YYYY-MM-DD) required"}), 400
    try:
        members = _group_device_ids(gid)
        days = each_day_ist(f, t)

        labels: List[str] = []
        entries: List[int] = []
        exits: List[int] = []

        # For each day, totals come from t_counts (fallback: logs)
        for d in days:
            _, e_total, x_total, _ = _daily_totals(d, device_whitelist=members)
            labels.append(d)
            entries.append(e_total)
            exits.append(x_total)

        extras = {
            "total_turnstiles": int(tcol("devices").count_documents({})),
            "devices_connected": _devices_connected_estimate(),
        }

        summary = _summary_from_series(entries, exits, extras)
        payload = {
            "ok": True,
            "range": {"from": days[0], "to": days[-1]},
            "summary": summary,
            "series": {
                "type": "daily",
                "labels": labels,
                "entries": entries,
                "exits": exits,
            },
            "per_device": [],  # still skipped for speed over long ranges
        }

        etag = _make_etag("range", days[0], days[-1], sum(entries), sum(exits))
        inm = request.headers.get("If-None-Match") or ""
        if inm and inm == etag:
            return ("", 304, {"ETag": etag})

        return jsonify(sx(payload)), 200, {"ETag": etag}
    except Exception as e:
        return jsonify({"ok": False, "error": f"analytics_range failed: {e}"}), 500


# ───────────────────────────── Directory / FRS views ───────────────────────


@bp.get("/frs/verified")
def frs_verified():
    """
    List of FRS verification events (most recent first) with person info.
    ?q= search across name/email/contact/company/purpose
    ?limit=, ?offset=
    """
    qtext = (request.args.get("q") or "").strip()
    try:
        offset = max(0, int(request.args.get("offset") or 0))
        limit = min(200, max(1, int(request.args.get("limit") or 50)))
    except Exception:
        offset, limit = 0, 50

    ppl = mcol("people")
    ver = mcol("verifications")

    # Optional text search resolves to person ids first
    pid_filter = None
    if qtext:
        match = {
            "$or": [
                {"name": {"$regex": qtext, "$options": "i"}},
                {"email": {"$regex": qtext, "$options": "i"}},
                {"contact": {"$regex": qtext, "$options": "i"}},
                {"company": {"$regex": qtext, "$options": "i"}},
                {"purpose": {"$regex": qtext, "$options": "i"}},
            ]
        }
        pid_filter = {"_id": {"$in": [p["_id"] for p in ppl.find(match, {"_id": 1})]}}
        if not pid_filter["_id"]["$in"]:
            return jsonify(
                {"ok": True, "data": [], "total": 0, "offset": offset, "limit": limit}
            )

    vq = {}
    if pid_filter:
        vq["person_id"] = {"$in": pid_filter["_id"]["$in"]}

    cur = ver.find(vq).sort([("_id", -1)]).skip(offset).limit(limit)
    out, total = [], int(ver.count_documents(vq))

    for v in cur:
        pid = v.get("person_id")
        p = ppl.find_one({"_id": oid(pid)}) if pid else None

        # front image → /img/<id> if stored in gridfs
        front = ""
        # 1) legacy direct url/id
        if isinstance(v.get("front"), str) and v["front"].startswith(("/", "http")):
            front = v["front"]
        elif v.get("front_id"):
            front = f"/img/{v['front_id']}"
        # 2) NEW schema: captured_urls.front
        if not front:
            cu = v.get("captured_urls") or {}
            if isinstance(cu.get("front"), str) and cu["front"].startswith(
                ("/", "http")
            ):
                front = cu["front"]

        out.append(
            {
                "_id": sx(v.get("_id")),
                "verified_at": sx(v.get("created_at") or v.get("timestamp")),
                "similarity": float(v.get("similarity", 0.0)),
                "person_id": sx(pid) if pid else "",
                "name": (p or {}).get("name") or "",
                "email": (p or {}).get("email") or "",
                "contact": (p or {}).get("contact") or (p or {}).get("phone") or "",
                "company": (p or {}).get("company") or "",
                "purpose": (p or {}).get("purpose") or "",
                "photo": (p or {}).get("photo_url") or (p or {}).get("photo") or "",
                "front": front,
            }
        )
    return jsonify(
        {"ok": True, "data": sx(out), "total": total, "offset": offset, "limit": limit}
    )


@bp.get("/people")
def people_list():
    search = (request.args.get("search") or request.args.get("q") or "").strip()
    try:
        offset = max(0, int(request.args.get("offset") or 0))
        limit = min(200, max(1, int(request.args.get("limit") or 50)))
    except Exception:
        offset, limit = 0, 50

    q: Dict[str, Any] = {}
    if search:
        q = {
            "$or": [
                {"name": {"$regex": search, "$options": "i"}},
                {"email": {"$regex": search, "$options": "i"}},
                {"phone": {"$regex": search, "$options": "i"}},
                {"contact": {"$regex": search, "$options": "i"}},
                {"company": {"$regex": search, "$options": "i"}},
                {"purpose": {"$regex": search, "$options": "i"}},
            ]
        }
    try:
        ppl = mcol("people")
        total = ppl.count_documents(q)
        data = []
        for p in (
            ppl.find(q)
            .sort([("updated_at", -1), ("_id", -1)])
            .skip(offset)
            .limit(limit)
        ):
            data.append(
                {
                    "_id": sx(p.get("_id")),
                    "name": p.get("name") or "",
                    "email": p.get("email") or "",
                    "phone": p.get("phone") or p.get("contact") or "",
                    "contact": p.get("contact") or "",
                    "company": p.get("company") or "",
                    "purpose": p.get("purpose") or "",
                    "photo": p.get("photo_url") or p.get("photo") or "",
                    "address": p.get("address") or p.get("address_line") or "",
                    "updated_at": sx(p.get("updated_at")),
                }
            )
        return jsonify(
            {
                "ok": True,
                "data": data,
                "total": int(total),
                "offset": offset,
                "limit": limit,
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"people list failed: {e}"}), 500


# ───────────────────────────── Verified / Non-verified feeds ───────────────


@bp.get("/verified_recent")
def verified_recent():
    """
    Recent verified events across all devices, joined with person names.
    Supports incremental reads with:
      - ?limit=40 (default)
      - ?after=<ISO timestamp>  (returns rows with ts_utc/timestamp > after)
    Uses ETag; responds 304 when not changed.
    """
    try:
        logs = tcol("logs")
        ppl = mcol("people")
        devmap = _device_index()

        limit = int(request.args.get("limit") or 40)
        after_iso = (request.args.get("after") or "").strip()

        q: Dict[str, Any] = {
            "verified": True,
            "relay.ok": True,  # only when gate actually opened
        }
        if after_iso:
            try:
                after_dt = datetime.fromisoformat(after_iso.replace("Z", "+00:00"))
                q["$or"] = [
                    {"ts_utc": {"$gt": after_dt}},
                    {"timestamp": {"$gt": after_dt}},
                ]
            except Exception:
                pass

        cur = logs.find(q).sort([("ts_utc", -1), ("_id", -1)]).limit(limit)

        out = []
        last_ts = ""
        last_id = ""
        for v in cur:
            pid = v.get("person_id") or v.get("person") or v.get("pid")
            person = ppl.find_one({"_id": oid(pid)}) if pid else None

            snapshot = _snapshot_url(v)
            ts = v.get("ts_utc") or v.get("timestamp")
            tsx = sx(ts)
            out.append(
                {
                    "_id": sx(v.get("_id")),
                    "person_id": sx(pid) if pid else "",
                    "name": (person or {}).get("name") or v.get("name") or "Person",
                    "similarity": float(v.get("similarity", 0)),
                    "mode": (v.get("mode") or "").lower(),
                    "device_id": sx(v.get("device_id")),
                    "device_name": _name_for_device(v.get("device_id"), devmap),
                    "timestamp": tsx,
                    "snapshot": snapshot,
                    "source": v.get("source") or "turnstile",
                    "email": (person or {}).get("email") or "",
                    "contact": (person or {}).get("contact")
                    or (person or {}).get("phone")
                    or "",
                    "company": (person or {}).get("company") or "",
                }
            )
            if not last_ts or (tsx and str(tsx) > str(last_ts)):
                last_ts = tsx
            if not last_id:
                last_id = str(v.get("_id") or "")

        etag = _make_etag(last_id, str(len(out)), last_ts)
        inm = request.headers.get("If-None-Match") or ""
        if inm and inm == etag:
            return ("", 304, {"ETag": etag})

        return (
            jsonify(
                {
                    "ok": True,
                    "data": out,
                    "cursor": {"last_id": last_id, "last_ts": last_ts},
                }
            ),
            200,
            {"ETag": etag},
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"verified_recent failed: {e}"}), 500


@bp.get("/alerts/nonverified_recent")
def nonverified_recent():
    """Recent non-verified attempts (for the bell panel)."""
    try:
        logs = tcol("logs")
        devmap = _device_index()
        cur = (
            logs.find({"verified": {"$ne": True}})
            .sort([("ts_utc", -1)])
            .limit(int(request.args.get("limit") or 20))
        )
        out = []
        for v in cur:
            out.append(
                {
                    "_id": sx(v.get("_id")),
                    "reason": v.get("reason") or v.get("error") or "Not verified",
                    "device_name": _name_for_device(v.get("device_id"), devmap),
                    "timestamp": sx(v.get("ts_utc") or v.get("timestamp")),
                    "snapshot": _snapshot_url(v),
                    "source": v.get("source") or "turnstile",
                }
            )
        return jsonify({"ok": True, "data": out})
    except Exception as e:
        return jsonify({"ok": False, "error": f"nonverified_recent failed: {e}"}), 500


@bp.get("/notifications/summary")
def notif_summary():
    """Tiny summary for the bell badge (last 2 hours)."""
    try:
        logs = tcol("logs")
        cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
        nonver = logs.count_documents(
            {"verified": {"$ne": True}, "ts_utc": {"$gte": cutoff}}
        )
        # we don't persist operator login logs here; approximate from users who logged in recently
        users = _main_db()["users"]
        logins = users.count_documents({"last_login_at": {"$exists": True}})
        return jsonify(
            {
                "ok": True,
                "nonverified_last2h": int(nonver),
                "logins_last2h": int(logins),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"notif_summary failed: {e}"}), 500


@bp.get("/operators/logins_recent")
def operators_logins_recent():
    """Approximate operator/superadmin recent logins from users collection."""
    try:
        users = _main_db()["users"]
        cur = (
            users.find({"last_login_at": {"$ne": None}})
            .sort([("last_login_at", -1)])
            .limit(int(request.args.get("limit") or 20))
        )
        out = []
        for u in cur:
            out.append(
                {
                    "username": u.get("username") or "",
                    "role": u.get("role") or "",
                    "module": "control",
                    "ip": "",
                    "ok": True,
                    "timestamp": u.get("last_login_at") or "",
                }
            )
        return jsonify({"ok": True, "data": out})
    except Exception as e:
        return (
            jsonify({"ok": False, "error": f"operators_logins_recent failed: {e}"}),
            500,
        )


# ───────────────────────────── Person timeline (single route) ──────────────


@bp.get("/person/<pid>/timeline")
def person_timeline(pid: str):
    """
    Return person info + recent entry/exit timeline + last FRS verification.
    Includes: name, email, contact, company, purpose, address, photo, last front.
    """
    try:
        ppl = mcol("people")
        ver = mcol("verifications")
        logs = tcol("logs")
        devmap = _device_index()

        person = ppl.find_one({"_id": oid(pid)})
        if not person:
            return jsonify({"ok": False, "error": "Person not found"}), 404

        # timeline from turnstile logs (verified only)
        tl = []
        cur = (
            logs.find(
                {
                    "person_id": oid(pid),
                    "verified": True,
                    "relay.ok": True,  # ignore blocked / no-gate events
                }
            )
            .sort([("ts_utc", -1)])
            .limit(50)
        )

        for v in cur:
            tl.append(
                {
                    "type": (v.get("mode") or "").lower() or "entry",
                    "device_id": sx(v.get("device_id")),
                    "device_name": _name_for_device(v.get("device_id"), devmap),
                    "timestamp": sx(v.get("ts_utc") or v.get("timestamp")),
                    "similarity": float(v.get("similarity", 0.0)),
                }
            )

            # latest FRS verification snapshot (front) + time
        vdoc = ver.find_one({"person_id": oid(pid)}, sort=[("_id", -1)])
        front, verified_at = "", ""
        captured = {}  # pass-through of any available angles (strings only)
        if vdoc:
            # legacy fields
            if isinstance(vdoc.get("front"), str) and vdoc["front"].startswith(
                ("/", "http")
            ):
                front = vdoc["front"]
            elif vdoc.get("front_id"):
                front = f"/img/{vdoc['front_id']}"
            # NEW schema: captured_urls.{front,left,right}
            cu = vdoc.get("captured_urls") or {}
            if not front and isinstance(cu.get("front"), str):
                front = cu["front"]
            # keep angles for clients that want them
            for k in ("front", "left", "right"):
                if isinstance(cu.get(k), str):
                    captured[k] = cu[k]
            verified_at = sx(vdoc.get("created_at") or vdoc.get("timestamp"))

        data = {
            "ok": True,
            "person": {
                "_id": sx(person.get("_id")),
                "name": person.get("name") or "",
                "email": person.get("email") or "",
                "contact": person.get("contact") or person.get("phone") or "",
                "company": person.get("company") or "",
                "purpose": person.get("purpose") or "",
                "address": person.get("address") or person.get("address_line") or "",
                "photo": person.get("photo_url") or person.get("photo") or "",
            },
            "timeline": tl,
            "last_verification": (
                {"front": front, "captured_urls": captured, "verified_at": verified_at}
                if (front or captured or verified_at)
                else {}
            ),
        }
        return jsonify(sx(data))
    except Exception as e:
        return jsonify({"ok": False, "error": f"person_timeline failed: {e}"}), 500


# ───────────────────────────── Gate/Operator session ───────────────────────

SESSION_TTL_SEC = 75  # must be > client heartbeat interval


def _save_session(turnstile_id: str, mode: str):
    col = tcol("live_sessions")
    now = datetime.now(timezone.utc)
    expire = now + timedelta(seconds=SESSION_TTL_SEC)
    doc = {
        "device_id": str(turnstile_id),
        "mode": (mode or "entry").lower(),
        "updated_at": now,
        "expireAt": expire,
    }
    col.update_one(
        {"device_id": doc["device_id"], "mode": doc["mode"]}, {"$set": doc}, upsert=True
    )
    return doc


@bp.get("/gate/session")
def gate_session_get():
    """Return current session if any (best-effort; not user-scoped)."""
    try:
        col = tcol("live_sessions")
        now = datetime.now(timezone.utc)
        cur = col.find({"expireAt": {"$gte": now}}).sort([("updated_at", -1)]).limit(1)
        s = next(cur, None)
        if not s:
            return jsonify({"ok": True, "turnstile_id": None, "mode": None})
        return jsonify(
            {"ok": True, "turnstile_id": s.get("device_id"), "mode": s.get("mode")}
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"gate_session_get failed: {e}"}), 500


@bp.post("/gate/session")
def gate_session_post():
    try:
        js = request.get_json(force=True) or {}
        tid = (js.get("turnstile_id") or js.get("device_id") or "").strip()
        mode = (js.get("mode") or "entry").strip().lower()
        if not tid:
            return jsonify({"ok": False, "error": "turnstile_id required"}), 400
        s = _save_session(tid, mode)
        return jsonify({"ok": True, "turnstile_id": s["device_id"], "mode": s["mode"]})
    except Exception as e:
        return jsonify({"ok": False, "error": f"gate_session_post failed: {e}"}), 500


@bp.post("/session/heartbeat")
def session_heartbeat():
    try:
        js = request.get_json(force=True) or {}
        tid = (js.get("turnstile_id") or js.get("device_id") or "").strip()
        mode = (js.get("mode") or "entry").strip().lower()
        if not tid:
            return jsonify({"ok": False, "error": "turnstile_id required"}), 400
        _save_session(tid, mode)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": f"session_heartbeat failed: {e}"}), 500


@bp.post("/session/release")
def session_release():
    try:
        js = request.get_json(force=True) or {}
        tid = (js.get("turnstile_id") or js.get("device_id") or "").strip()
        mode = (js.get("mode") or "entry").strip().lower()
        if not tid:
            return jsonify({"ok": False, "error": "turnstile_id required"}), 400
        tcol("live_sessions").delete_one({"device_id": tid, "mode": mode})
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": f"session_release failed: {e}"}), 500


# ───────────────────────────── End of file ────────────────────────────────

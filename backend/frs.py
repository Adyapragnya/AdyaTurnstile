# frs.py — FRS blueprint: registry page, bulk template, verify, list people, bulk upload
from __future__ import annotations

import io
import os
import re
import csv
import time
import zipfile
from typing import Dict, Any, List, Tuple, Optional

import numpy as np
import cv2
from flask import (
    Blueprint,
    current_app,
    jsonify,
    render_template,
    send_file,
    request,
    session,
    url_for,
    redirect,
)

# Optional readers for XLSX
try:
    import pandas as pd  # type: ignore
except Exception:
    pd = None

try:
    import openpyxl  # type: ignore
except Exception:
    openpyxl = None


frs_bp = Blueprint("frs", __name__)  # blueprint name MUST be "frs"


# ───────────────── helpers ─────────────────
def _c() -> dict:
    return current_app.config["COLLECTIONS"]


def _fs():
    return current_app.config["FS"]


def _fa():
    return current_app.config["FACE_APP"]


def _threshold() -> float:
    return float(current_app.config.get("FACE_THRESHOLD", 0.35))


def _now_iso() -> str:
    return current_app.config["now_ist_iso"]()


def _require_login(fn):
    # local copy to avoid importing app helpers
    from functools import wraps

    @wraps(fn)
    def wrap(*a, **k):
        if not session.get("logged_in"):
            return redirect(url_for("options_page"))
        return fn(*a, **k)

    return wrap


# in-memory gallery cache
_gallery = {"vecs": None, "meta": None, "ts": 0}


def _load_gallery() -> Tuple[Optional[np.ndarray], Optional[List[Dict[str, Any]]]]:
    vecs: List[np.ndarray] = []
    meta: List[Dict[str, Any]] = []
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
        },
    ):
        v = np.asarray(doc.get("embedding", []), dtype=np.float32)
        if v.size:
            v = v / (np.linalg.norm(v) + 1e-9)
            vecs.append(v)
            meta.append(
                {
                    "_id": doc["_id"],
                    "name": doc.get("name"),
                    "company": doc.get("company"),
                    "email": doc.get("email"),
                    "contact": doc.get("contact"),
                    "photo_file_id": doc.get("photo_file_id"),
                }
            )
    if not vecs:
        return None, None
    return np.vstack(vecs).astype(np.float32), meta


def _get_gallery(force: bool = False):
    now = int(time.time())
    if force or (_gallery["vecs"] is None) or (now - _gallery["ts"] > 30):
        _gallery["vecs"], _gallery["meta"] = _load_gallery()
        _gallery["ts"] = now
    return _gallery["vecs"], _gallery["meta"]


def _best_match(emb: np.ndarray) -> Tuple[Optional[Dict[str, Any]], float]:
    G, meta = _get_gallery()
    if G is None:
        return None, 0.0
    e = emb.astype(np.float32)
    e = e / (np.linalg.norm(e) + 1e-9)
    sims = np.dot(G, e)
    i = int(np.argmax(sims))
    return meta[i], float(sims[i])


def _image_bytes_to_bgr(data: bytes):
    arr = np.frombuffer(data, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    return bgr


def _largest_face_embedding(bgr) -> Optional[np.ndarray]:
    faces = _fa().get(bgr)
    if not faces:
        return None
    faces.sort(
        key=lambda x: max(1, int((x.bbox[2] - x.bbox[0]) * (x.bbox[3] - x.bbox[1]))),
        reverse=True,
    )
    emb = np.asarray(faces[0].normed_embedding, dtype=np.float32)
    return emb


def _guess_mime(name: str) -> str:
    n = (name or "").lower()
    if n.endswith(".jpg") or n.endswith(".jpeg"):
        return "image/jpeg"
    if n.endswith(".png"):
        return "image/png"
    if n.endswith(".webp"):
        return "image/webp"
    return "application/octet-stream"


def _canon_key(s: str) -> str:
    return (s or "").strip().lower().replace(" ", "").replace("_", "")


def _norm_row_keys(row: Dict[str, Any]) -> Dict[str, Any]:
    """Map flexible headers to canonical ones (no photo_filename column)."""
    keymap = {
        # required
        "name": "name",
        # preferred labels
        "companyname": "company",
        "purposeofvisit": "purpose",
        # common variants
        "company": "company",
        "purpose": "purpose",
        "address": "address",
        "email": "email",
        "contact": "contact",
        "phone": "contact",
        "mobile": "contact",
        # NEW: QR column
        "qr": "qr",          # header: "QR"
        "qrcode": "qr",      # header: "QR Code" or "qr_code"
    }
    out: Dict[str, Any] = {}
    for k, v in row.items():
        ck = _canon_key(k)
        if ck in keymap:
            out[keymap[ck]] = v
    return out


# Read rows from CSV or XLSX inside a ZIP file
def _read_rows_from_zip(
    zf: zipfile.ZipFile,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    namelist = zf.namelist()
    ctx = {
        "namelist": namelist,
        "name_map": {os.path.basename(n).lower(): n for n in namelist},
    }

    # Prefer CSV
    csv_path = next((n for n in namelist if n.lower().endswith(".csv")), None)
    if csv_path:
        with zf.open(csv_path) as f:
            text = io.TextIOWrapper(f, encoding="utf-8")
            rdr = csv.DictReader(text)
            rows = [_norm_row_keys(dict(r)) for r in rdr]
            return rows, ctx

    # XLSX path
    xlsx_path = next(
        (n for n in namelist if n.lower().endswith((".xlsx", ".xls"))), None
    )
    if not xlsx_path:
        raise ValueError("No CSV/XLSX found in ZIP")

    data = zf.read(xlsx_path)

    # Use pandas if available
    if pd is not None:
        df = pd.read_excel(io.BytesIO(data))
        records = df.to_dict(orient="records")
        rows = [_norm_row_keys(dict(r)) for r in records]
        return rows, ctx

    # Fallback: openpyxl only
    if openpyxl is not None:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(v or "").strip() for v in next(rows_iter)]
        recs = []
        for r in rows_iter:
            item = {
                headers[i]: (r[i] if i < len(r) and r[i] is not None else "")
                for i in range(len(headers))
            }
            recs.append(item)
        rows = [_norm_row_keys(x) for x in recs]
        return rows, ctx

    # Neither reader is installed
    raise RuntimeError("xlsx_reader_missing")


# Build an index of image basenames (normalized) → zip path
_IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


def _norm_token(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _build_image_index(namelist: List[str]) -> Dict[str, str]:
    idx: Dict[str, str] = {}
    for n in namelist:
        base = os.path.basename(n)
        low = base.lower()
        if any(low.endswith(ext) for ext in _IMG_EXTS):
            root, _ = os.path.splitext(low)
            key = _norm_token(root)
            if key and key not in idx:
                idx[key] = n
    return idx


def _tokens_for_person(name: str, email: str, contact: str) -> List[str]:
    tokens: List[str] = []
    if name:
        tokens.append(_norm_token(name))
    if email:
        local = email.split("@", 1)[0]
        tokens.append(_norm_token(local))
        tokens.append(_norm_token(email))
    if contact:
        tokens.append(_norm_token(contact))
    # remove dups preserving order
    seen = set()
    out = []
    for t in tokens:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _find_photo_for_person(
    img_index: Dict[str, str], zf: zipfile.ZipFile, name: str, email: str, contact: str
) -> Optional[Tuple[str, bytes]]:
    for tok in _tokens_for_person(name, email, contact):
        path = img_index.get(tok)
        if path:
            with zf.open(path) as f:
                return path, f.read()
    return None


# ───────────────── pages ─────────────────
@frs_bp.get("/frs/reg")
@_require_login
def reg():
    # You already have templates/frs-reg.html + static/js/frs-reg.js
    return render_template("frs-reg.html", title="FRS Registry")


@frs_bp.get("/api/bulk/template")
@_require_login
def api_bulk_template():
    # CSV template with required "Name" and optional QR column.
    header = "Name,Company Name,Purpose of Visit,Contact,QR,Address,Email\n"
    sample = "Jane Doe,Acme Ltd,Employee,9000000000,EMP123QR,Somewhere,jane@example.com\n"
    data = (header + sample).encode("utf-8")
    return send_file(
        io.BytesIO(data),
        as_attachment=True,
        download_name="people_template.csv",
        mimetype="text/csv",
    )


# ───────────────── APIs for frs-reg.js ─────────────────
@frs_bp.get("/api/people")
@_require_login
def api_people():
    rows = []
    for p in (
        _c()["people"]
        .find(
            {},
            {
                "name": 1,
                "company": 1,
                "email": 1,
                "contact": 1,
                "address": 1,
                "photo_file_id": 1,
            },
        )
        .sort([("name", 1)])
    ):
        rows.append(
            {
                "name": p.get("name"),
                "company": p.get("company"),
                "email": p.get("email"),
                "contact": p.get("contact"),
                "address": p.get("address"),
                "photo": (
                    f"/img/{str(p.get('photo_file_id'))}"
                    if p.get("photo_file_id")
                    else None
                ),
            }
        )
    return jsonify({"ok": True, "data": rows})


@frs_bp.post("/api/verify")
@_require_login
def api_verify():
    """
    Accepts images named left/right/front; computes per-angle embeddings;
    returns per-angle similarities + fused score vs gallery.
    """
    files = {
        k: v
        for k, v in request.files.items()
        if k in ("left", "right", "front") and v and v.filename
    }
    if not files:
        return jsonify({"ok": False, "error": "No images uploaded"}), 400

    fa = _fa()
    per: Dict[str, float] = {}
    best_meta, best_sim = None, 0.0

    for name, f in files.items():
        buf = f.read()
        bgr = _image_bytes_to_bgr(buf)
        if bgr is None:
            per[name] = 0.0
            continue
        faces = fa.get(bgr)
        if not faces:
            per[name] = 0.0
            continue
        # choose largest face
        faces.sort(
            key=lambda x: (x.bbox[2] - x.bbox[0]) * (x.bbox[3] - x.bbox[1]),
            reverse=True,
        )
        emb = np.asarray(faces[0].normed_embedding, dtype=np.float32)
        meta, sim = _best_match(emb)
        per[name] = float(max(0.0, sim))
        if sim > best_sim:
            best_sim, best_meta = sim, meta

    fused = float(max(per.values()) if per else 0.0)  # simple/robust fuse
    th = _threshold()
    verified = bool(best_meta and fused >= th)

    person = {}
    if verified and best_meta:
        person = {
            "name": best_meta.get("name"),
            "company": best_meta.get("company"),
            "email": best_meta.get("email"),
            "contact": best_meta.get("contact"),
            "photo": (
                f"/img/{str(best_meta.get('photo_file_id'))}"
                if best_meta.get("photo_file_id")
                else None
            ),
        }

    return jsonify(
        {
            "ok": True,
            "verified": verified,
            "similarity": fused,
            "threshold": th,
            "per_angle_similarity": per,
            "person": person,
        }
    )


# ───────────────── Bulk upload (.zip with CSV/XLSX + photos) ─────────────────
@frs_bp.post("/api/bulk_upload")
@_require_login
def api_bulk_upload():
    f = request.files.get("file") or request.files.get("zip") or None
    if not f or not f.filename or not f.filename.lower().endswith(".zip"):
        return jsonify({"ok": False, "error": "Upload a .zip file"}), 400

    try:
        zf = zipfile.ZipFile(f.stream)
    except Exception:
        return jsonify({"ok": False, "error": "Bad ZIP file"}), 400

    # read rows
    try:
        rows, ctx = _read_rows_from_zip(zf)
    except RuntimeError as e:
        if str(e) == "xlsx_reader_missing":
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "XLSX found but pandas/openpyxl not installed. Use CSV template or install pandas+openpyxl.",
                    }
                ),
                400,
            )
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"Failed to read sheet: {e}"}), 400

    # Build image index for quick name/email/contact → photo match
    img_index = _build_image_index(ctx["namelist"])

    fa = _fa()
    fs = _fs()
    people = _c()["people"]

    processed: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    def _as_str(v):
        return "" if v is None else str(v).strip()

    for idx, raw in enumerate(rows, start=2):  # header = row 1
        r = {
            "name": _as_str(raw.get("name")),
            "company": _as_str(raw.get("company")),
            "email": _as_str(raw.get("email")),
            "contact": _as_str(raw.get("contact")),
            "purpose": _as_str(raw.get("purpose")),
            "address": _as_str(raw.get("address")),
            "qr": _as_str(raw.get("qr")),   # NEW
        }


        who = r.get("name") or r.get("contact") or r.get("email") or f"row {idx}"

        # Required: Name
        if not r["name"]:
            errors.append({"row": idx, "name": who, "error": "Missing Name (required)"})
            continue

        # Find photo based on name/email/contact
        found = _find_photo_for_person(
            img_index, zf, r["name"], r["email"], r["contact"]
        )
        if not found:
            errors.append(
                {
                    "row": idx,
                    "name": who,
                    "error": "Photo not found in ZIP (match by Name / Email / Contact)",
                }
            )
            continue
        photo_path, img_bytes = found

        # Face embedding
        bgr = _image_bytes_to_bgr(img_bytes)
        if bgr is None:
            errors.append({"row": idx, "name": who, "error": "Invalid image"})
            continue

        faces = fa.get(bgr)
        if not faces:
            errors.append({"row": idx, "name": who, "error": "No face detected"})
            continue

        faces.sort(
            key=lambda x: max(
                1, int((x.bbox[2] - x.bbox[0]) * (x.bbox[3] - x.bbox[1]))
            ),
            reverse=True,
        )
        emb = np.asarray(faces[0].normed_embedding, dtype=np.float32)
        emb_list = [float(x) for x in emb.tolist()]

        # Store original photo in GridFS
        try:
            file_id = fs.put(
                img_bytes,
                filename=os.path.basename(photo_path),
                content_type=_guess_mime(photo_path),
            )
        except Exception as e:
            errors.append(
                {"row": idx, "name": who, "error": f"Failed to store photo: {e}"}
            )
            continue

        # Upsert logic: prefer email/contact; fallback to name
        q = {}
        if r["email"]:
            q["email"] = r["email"]
        if r["contact"]:
            q["contact"] = r["contact"]
        if not q:
            q["name"] = r["name"]

        doc = {
            "name": r["name"],
            "company": r["company"] or None,
            "email": r["email"] or None,
            "contact": r["contact"] or None,
            "purpose": r["purpose"] or None,
            "address": r["address"] or None,
            "photo_file_id": file_id,
            "embedding": emb_list,
            "updated_at": _now_iso(),
        }

        # NEW: save QR text as qr_code if present
        if r["qr"]:
            doc["qr_code"] = r["qr"]


        try:
            existing = people.find_one(q)
            if existing:
                people.update_one({"_id": existing["_id"]}, {"$set": doc})
                pid = existing["_id"]
                action = "updated"
            else:
                doc["created_at"] = _now_iso()
                pid = people.insert_one(doc).inserted_id
                action = "inserted"
            processed.append(
                {"row": idx, "name": r["name"], "id": str(pid), "action": action}
            )
        except Exception as e:
            errors.append({"row": idx, "name": who, "error": f"DB error: {e}"})
            continue

    # refresh gallery cache for immediate availability
    _get_gallery(force=True)

    return jsonify({"ok": True, "processed": processed, "errors": errors})
# ----- END OF FILE ----- #
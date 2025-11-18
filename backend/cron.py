#!/usr/bin/env python3
"""
SailNext — Event-centric FRS / Turnstile cron
- Loads .env (or --env <path>)
- Connects to MongoDB (VPS/local)
- Ensures indexes for your *existing* collections (per your screenshot)

Success prints one JSON line: {"ok": true, ...}
Failure prints one JSON line: {"ok": false, "error": "...", "traceback": "..."}
"""

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Iterable, Tuple, Optional

from pymongo import MongoClient, ASCENDING, DESCENDING, TEXT
from pymongo.errors import (
    OperationFailure,
    DuplicateKeyError,
    ServerSelectionTimeoutError,
)


# ---------------- JSON exits ----------------
def _json_ok(message: str, **kv):
    out = {"ok": True, "message": message}
    out.update(kv)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)


def _json_die(
    message: str, extra: Optional[dict] = None, exc: Optional[BaseException] = None
):
    tb = ""
    if exc is None and sys.exc_info()[0]:
        exc = sys.exc_info()[1]
    if exc is not None:
        tb = traceback.format_exc()
    out = {"ok": False, "error": message}
    if tb:
        tb_clean = "".join(s for s in tb if 31 < ord(s) < 126 or s in "\n\r\t")
        out["traceback"] = tb_clean
    if extra:
        out.update(extra)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(1)


# ---------------- .env loading ----------------
def _load_env(env_arg: Optional[str] = None) -> Path:
    try:
        from dotenv import load_dotenv  # type: ignore
    except Exception:
        _json_die(
            "python-dotenv not installed; pip install python-dotenv",
            extra={"hint": "pip install python-dotenv"},
        )
    candidates = []
    if env_arg:
        candidates.append(Path(env_arg).expanduser().resolve())
    here = Path(__file__).resolve().parent
    candidates += [
        here / ".env",
        here.parent / ".env",
        here.parent.parent / ".env",
        Path.cwd() / ".env",
    ]
    for p in candidates:
        if p.is_file():
            load_dotenv(p, override=False)  # keep OS env values if already present
            return p
    _json_die(
        "Could not find a .env file and MONGO_* variables are not set.",
        extra={
            "tried": [str(p) for p in candidates],
            "hint": "Place .env next to cron.py or pass --env path\\to\\.env",
        },
    )
    raise RuntimeError("unreachable")


# ---------------- Mongo helpers ----------------
def _redact_uri(uri: str) -> str:
    try:
        if "@" in uri and "://" in uri:
            scheme, rest = uri.split("://", 1)
            creds_host = rest.split("@", 1)
            if len(creds_host) == 2:
                creds, hostpart = creds_host
                user = creds.split(":", 1)[0]
                return f"{scheme}://{user}:***@{hostpart}"
    except Exception:
        pass
    return uri


def _connect_client() -> Tuple[MongoClient, str, str]:
    uri = os.getenv("MONGO_URI")
    mongo_db = os.getenv("MONGO_DB", "SailNextFRS")
    turn_db = os.getenv("TURN_DB", "SailNextTurnstile")
    if not uri:
        _json_die(
            "MONGO_URI missing after .env load.",
            extra={
                "env_seen": {
                    "MONGO_URI": False,
                    "MONGO_DB": mongo_db,
                    "TURN_DB": turn_db,
                },
                "hint": "Ensure .env contains MONGO_URI / MONGO_DB / TURN_DB",
            },
        )
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=8000)
        client.admin.command("ping")
        return client, mongo_db, turn_db
    except ServerSelectionTimeoutError as e:
        _json_die(
            "Cannot reach MongoDB (ServerSelectionTimeout).",
            extra={"uri": _redact_uri(uri)},
            exc=e,
        )
    except OperationFailure as e:
        _json_die(
            "MongoDB authentication/operation failure.",
            extra={"uri": _redact_uri(uri)},
            exc=e,
        )
    except Exception as e:
        _json_die("Unexpected MongoDB error.", extra={"uri": _redact_uri(uri)}, exc=e)
    raise RuntimeError("unreachable")


def _ensure_index(coll, keys: Iterable[Tuple[str, int]], **kwargs):
    name_hint = kwargs.get("name")
    try:
        return coll.create_index(list(keys), **kwargs)
    except DuplicateKeyError as e:
        _json_die(
            f"Duplicate docs prevent creating unique index on {coll.full_name}.",
            extra={
                "index": name_hint or list(keys),
                "hint": "Clean duplicates then re-run.",
            },
            exc=e,
        )
    except OperationFailure as e:
        msg = str(e).lower()
        if "already exists" in msg:
            return name_hint or list(keys)
        _json_die(
            f"OperationFailure creating index on {coll.full_name}.",
            extra={"index": name_hint or list(keys)},
            exc=e,
        )
    except Exception as e:
        _json_die(
            f"Unexpected error creating index on {coll.full_name}.",
            extra={"index": name_hint or list(keys)},
            exc=e,
        )


# ---------------- GridFS helpers ----------------
def ensure_gridfs_indexes(db, prefix: str = "fs"):
    files = db[f"{prefix}.files"]
    chunks = db[f"{prefix}.chunks"]
    # Recommended by GridFS spec:
    _ensure_index(
        chunks,
        [("files_id", ASCENDING), ("n", ASCENDING)],
        name=f"{prefix}_chunks_filesid_n",
        unique=True,
    )
    _ensure_index(
        files, [("uploadDate", DESCENDING)], name=f"{prefix}_files_uploaddate"
    )
    _ensure_index(files, [("filename", ASCENDING)], name=f"{prefix}_files_filename")


# ---------------- FRS DB indexes ----------------
def ensure_sailnextfrs_indexes(db):
    # gallery — people registry (some projects use both 'gallery' and 'people')
    gallery = db["gallery"]
    _ensure_index(
        gallery,
        [("person_id", ASCENDING)],
        unique=True,
        sparse=True,
        name="gal_uniq_person_id",
    )
    _ensure_index(
        gallery,
        [("external_id", ASCENDING)],
        unique=True,
        sparse=True,
        name="gal_uniq_external_id",
    )
    _ensure_index(
        gallery,
        [("org_id", ASCENDING), ("person_id", ASCENDING)],
        name="gal_org_person",
    )
    _ensure_index(gallery, [("updated_at", DESCENDING)], name="gal_updated")

    # optional text search for admin UI (safe even if field absent)
    _ensure_index(gallery, [("name", TEXT)], name="gal_text_name")

    # people — alternative people store; keep light but useful
    people = db["people"]
    _ensure_index(
        people,
        [("person_id", ASCENDING)],
        unique=True,
        sparse=True,
        name="peo_uniq_person_id",
    )
    _ensure_index(
        people,
        [("external_id", ASCENDING)],
        unique=True,
        sparse=True,
        name="peo_uniq_external_id",
    )
    _ensure_index(people, [("org_id", ASCENDING)], name="peo_org")
    _ensure_index(people, [("name", TEXT)], name="peo_text_name")

    # faces — snapshots
    faces = db["faces"]
    _ensure_index(
        faces,
        [("person_id", ASCENDING), ("created_at", DESCENDING)],
        name="fac_person_created",
    )
    _ensure_index(
        faces,
        [("camera_id", ASCENDING), ("created_at", DESCENDING)],
        name="fac_cam_created",
    )
    _ensure_index(faces, [("embedding_version", ASCENDING)], name="fac_embed_ver")

    # detections — raw FRS hits
    det = db["detections"]
    _ensure_index(det, [("ts", DESCENDING)], name="det_ts")
    _ensure_index(
        det, [("camera_id", ASCENDING), ("ts", DESCENDING)], name="det_cam_ts"
    )
    _ensure_index(
        det, [("event_id", ASCENDING), ("ts", DESCENDING)], name="det_event_ts"
    )

    # verifications — pass/fail checks produced by FRS
    ver = db["verifications"]
    _ensure_index(ver, [("ts", DESCENDING)], name="ver_ts")
    _ensure_index(
        ver, [("person_id", ASCENDING), ("ts", DESCENDING)], name="ver_person_ts"
    )
    _ensure_index(
        ver, [("event_id", ASCENDING), ("ts", DESCENDING)], name="ver_event_ts"
    )
    _ensure_index(
        ver, [("camera_id", ASCENDING), ("ts", DESCENDING)], name="ver_cam_ts"
    )
    _ensure_index(
        ver, [("status", ASCENDING), ("ts", DESCENDING)], name="ver_status_ts"
    )  # e.g., matched/unknown

    # FrsLive — ephemeral stream markers
    frs_live = db["FrsLive"]
    _ensure_index(frs_live, [("ts", DESCENDING)], name="live_ts")
    _ensure_index(
        frs_live, [("camera_id", ASCENDING), ("ts", DESCENDING)], name="live_cam_ts"
    )

    # frs_videos — video references (not GridFS chunks)
    vids = db["frs_videos"]
    _ensure_index(vids, [("created_at", DESCENDING)], name="vid_created")
    _ensure_index(
        vids,
        [("camera_id", ASCENDING), ("created_at", DESCENDING)],
        name="vid_cam_created",
    )
    _ensure_index(
        vids,
        [("event_id", ASCENDING), ("created_at", DESCENDING)],
        name="vid_event_created",
    )

    # archives — historical rollups
    arch = db["archives"]
    _ensure_index(arch, [("day", ASCENDING)], name="arch_day")
    _ensure_index(
        arch, [("event_id", ASCENDING), ("day", ASCENDING)], name="arch_event_day"
    )

    # users — admin/operator accounts for the FRS app (if used)
    users = db["users"]
    _ensure_index(
        users, [("email", ASCENDING)], unique=True, sparse=True, name="usr_email"
    )
    _ensure_index(users, [("created_at", DESCENDING)], name="usr_created")

    # GridFS (fs.*)
    ensure_gridfs_indexes(db, prefix="fs")


# ---------------- Turnstile DB indexes ----------------
def ensure_sailnextturnstile_indexes(db):
    # gate_sessions — your canonical entry/exit log
    gate = db["gate_sessions"]
    _ensure_index(
        gate,
        [("event_id", ASCENDING), ("created_at", DESCENDING)],
        name="gate_event_created",
    )
    _ensure_index(
        gate,
        [("person_id", ASCENDING), ("created_at", DESCENDING)],
        name="gate_person_created",
    )
    _ensure_index(
        gate,
        [("camera_id", ASCENDING), ("created_at", DESCENDING)],
        name="gate_cam_created",
    )
    _ensure_index(
        gate,
        [("gate_id", ASCENDING), ("created_at", DESCENDING)],
        name="gate_gate_created",
    )
    _ensure_index(
        gate,
        [("direction", ASCENDING), ("created_at", DESCENDING)],
        name="gate_dir_created",
    )  # IN/OUT
    _ensure_index(
        gate, [("day", ASCENDING), ("event_id", ASCENDING)], name="gate_day_event"
    )  # reporting bucket

    # generated_alerts — operator/guard alerts
    alerts = db["generated_alerts"]
    _ensure_index(
        alerts,
        [("event_id", ASCENDING), ("created_at", DESCENDING)],
        name="al_event_created",
    )
    _ensure_index(
        alerts,
        [("guard_id", ASCENDING), ("created_at", DESCENDING)],
        name="al_guard_created",
    )
    _ensure_index(
        alerts,
        [("status", ASCENDING), ("created_at", DESCENDING)],
        name="al_status_created",
    )

    # live_sessions — per-device or per-operator live session trackers
    live = db["live_sessions"]
    _ensure_index(live, [("event_id", ASCENDING)], name="live_event")
    _ensure_index(live, [("camera_id", ASCENDING)], name="live_camera")
    _ensure_index(live, [("updated_at", DESCENDING)], name="live_updated")

    # logs — generic app logs
    logs = db["logs"]
    _ensure_index(logs, [("ts", DESCENDING)], name="logs_ts")
    _ensure_index(
        logs, [("level", ASCENDING), ("ts", DESCENDING)], name="logs_level_ts"
    )
    _ensure_index(
        logs, [("scope", ASCENDING), ("ts", DESCENDING)], name="logs_scope_ts"
    )

    # turnstiles — hardware/relay configs
    t = db["turnstiles"]
    _ensure_index(
        t, [("turnstile_id", ASCENDING)], unique=True, sparse=True, name="tur_uniq_id"
    )
    _ensure_index(t, [("event_id", ASCENDING)], name="tur_event")
    _ensure_index(t, [("ip", ASCENDING)], sparse=True, name="tur_ip")

    # counts — report caches / rollups
    cnt = db["counts"]
    _ensure_index(
        cnt, [("event_id", ASCENDING), ("day", ASCENDING)], name="cnt_event_day"
    )
    _ensure_index(
        cnt, [("bucket", ASCENDING)], name="cnt_bucket"
    )  # e.g., hourly/daily key

    # event_dedupe — protection against duplicate writes (generic)
    ded = db["event_dedupe"]
    _ensure_index(
        ded, [("event_id", ASCENDING), ("ts", DESCENDING)], name="ded_event_ts"
    )
    _ensure_index(
        ded, [("key", ASCENDING)], unique=True, sparse=True, name="ded_uniq_key"
    )  # if you store a unique key

    # GridFS (fs.*)
    ensure_gridfs_indexes(db, prefix="fs")


# ---------------- main ----------------
def main():
    env_path = None
    if len(sys.argv) >= 3 and sys.argv[1] in ("--env", "-e"):
        env_path = sys.argv[2]
    loaded_from = _load_env(env_path)

    client, mongo_db_name, turn_db_name = _connect_client()
    db_frs = client[mongo_db_name]  # e.g., sailnextFRS
    db_turn = client[turn_db_name]  # e.g., sailnextTurnstile

    ensure_sailnextfrs_indexes(db_frs)
    ensure_sailnextturnstile_indexes(db_turn)

    _json_ok(
        "Cron completed (indexes ensured).",
        loaded_env=str(loaded_from),
        frs_db=mongo_db_name,
        turnstile_db=turn_db_name,
        server=str(client.address),
    )


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as ex:
        _json_die("Fatal error in cron.", exc=ex)

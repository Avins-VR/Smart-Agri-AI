# backend/services/pest_history_service.py
"""
Rolling 14-day pest detection history.

Rules
-----
* Exactly one record per land per calendar date (unique index land_id + date).
* A new prediction always overwrites that day's record.
* Days without an upload are filled with the most recent earlier record
  (record_type = "carried_forward"). The ML model is never run for these.
* Only the latest 14 calendar days are kept.
"""

import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pymongo.errors import DuplicateKeyError

from config import get_config
from db import get_db

COLLECTION_NAME = "pest_detection_history"
RETENTION_DAYS = 14


# ── Date helpers (project timezone) ──────────────────────────────────────────

def get_timezone():
    name = get_config().APP_TIMEZONE
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=5, minutes=30))


def get_today() -> date:
    return datetime.now(get_timezone()).date()


def _window_start(today: date) -> date:
    return today - timedelta(days=RETENTION_DAYS - 1)


def _col():
    return get_db()[COLLECTION_NAME]


# ── Content helpers ──────────────────────────────────────────────────────────

def _recommendation(classification: str) -> str:
    if classification == "Healthy":
        return "No pest treatment required. Continue standard care."
    return "Apply targeted pesticide immediately. Inspect field zones."


def _serialize(rec: dict) -> dict:
    out = dict(rec)
    out["_id"] = str(out["_id"])
    created = out.get("created_at")
    if isinstance(created, datetime):
        out["created_at"] = created.isoformat()
    return out


# ── Image storage (kept; never deleted by the retention policy) ──────────────

def save_pest_image(image, land_id: str, today: date | None = None) -> str:
    today = today or get_today()
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    rel_path = os.path.join("uploads", "pest", f"{land_id}_{today.isoformat()}.jpg")
    abs_path = os.path.join(backend_dir, rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    image.convert("RGB").save(abs_path, "JPEG", quality=90)
    return rel_path.replace(os.sep, "/")


# ── Carry-forward / backfill ─────────────────────────────────────────────────

def carry_forward_land(land_id: str, user_id: str, today: date | None = None) -> int:
    """
    Make sure every calendar day in the 14-day window (up to `today`) has a
    record for this land. Missing days are created from the most recent
    earlier record. Existing records are never overwritten.
    Returns the number of records created.
    """
    today = today or get_today()
    col = _col()
    start = _window_start(today)
    start_s = start.isoformat()
    today_s = today.isoformat()

    in_window = {
        r["date"]: r
        for r in col.find({
            "land_id": land_id,
            "date": {"$gte": start_s, "$lte": today_s},
        })
    }

    # Seed: latest record before the window (if any)
    last = col.find_one(
        {"land_id": land_id, "date": {"$lt": start_s}},
        sort=[("date", -1)],
    )

    created = 0
    for offset in range(RETENTION_DAYS):
        day_s = (start + timedelta(days=offset)).isoformat()

        existing = in_window.get(day_s)
        if existing is not None:
            last = existing
            continue

        if last is None:
            # No earlier status for this land — nothing to carry forward
            continue

        fields = {
            "user_id": user_id if user_id is not None else last.get("user_id"),
            "prediction": last["prediction"],
            "image_path": None,
            "original_prediction_date": last.get("original_prediction_date") or last["date"],
            "record_type": "carried_forward",
            "created_at": datetime.now(timezone.utc),
        }

        try:
            col.update_one(
                {"land_id": land_id, "date": day_s},
                {"$setOnInsert": fields},
                upsert=True,
            )
            created += 1
        except DuplicateKeyError:
            pass

        last = {**fields, "land_id": land_id, "date": day_s}

    return created


# ── Retention ────────────────────────────────────────────────────────────────

def cleanup_old_records(today: date | None = None, land_id: str | None = None) -> int:
    """Delete records older than the 14-day window. Returns deleted count."""
    today = today or get_today()
    query = {"date": {"$lt": _window_start(today).isoformat()}}
    if land_id is not None:
        query["land_id"] = land_id
    return _col().delete_many(query).deleted_count


# ── Save a new prediction ────────────────────────────────────────────────────

def save_prediction(
    user_id: str,
    land_id: str,
    classification: str,
    confidence: float,
    health_score=None,
    health_category=None,
    image_path: str | None = None,
    today: date | None = None,
) -> dict:
    """
    Store a new prediction for today. If a record already exists for today
    (carried-forward or an earlier upload), it is replaced by this one.
    """
    today = today or get_today()
    today_s = today.isoformat()
    col = _col()

    # Fill earlier missing days with the previous status first
    carry_forward_land(land_id, user_id, today)

    fields = {
        "user_id": user_id,
        "prediction": {
            "classification": classification,
            "confidence": float(confidence),
            "pest_status": "Not Detected" if classification == "Healthy" else "Detected",
            "health_score": health_score,
            "health_category": health_category,
            "recommendation": _recommendation(classification),
        },
        "image_path": image_path,
        "original_prediction_date": today_s,
        "record_type": "new_prediction",
        "created_at": datetime.now(timezone.utc),
    }

    col.update_one(
        {"land_id": land_id, "date": today_s},
        {"$set": fields},
        upsert=True,
    )

    cleanup_old_records(today, land_id=land_id)

    return _serialize(col.find_one({"land_id": land_id, "date": today_s}))


# ── Read history ─────────────────────────────────────────────────────────────

def get_history(land_id: str, user_id: str, today: date | None = None) -> list[dict]:
    """
    Return exactly 14 entries (oldest → newest), one per calendar date.
    Days with no data (land has no prediction yet) have record_type "no_data"
    and prediction None.
    """
    today = today or get_today()

    carry_forward_land(land_id, user_id, today)
    cleanup_old_records(today, land_id=land_id)

    start = _window_start(today)
    by_date = {
        r["date"]: r
        for r in _col().find({
            "land_id": land_id,
            "date": {"$gte": start.isoformat(), "$lte": today.isoformat()},
        })
    }

    days = []
    for offset in range(RETENTION_DAYS):
        day_s = (start + timedelta(days=offset)).isoformat()
        rec = by_date.get(day_s)
        if rec is None:
            days.append({
                "date": day_s,
                "record_type": "no_data",
                "prediction": None,
                "image_path": None,
                "original_prediction_date": None,
            })
        else:
            days.append(_serialize(rec))
    return days


# ── Daily job ────────────────────────────────────────────────────────────────

def run_daily_job(today: date | None = None) -> dict:
    """
    For every registered land: create today's (and any missed) records from
    the latest prediction, then apply the 14-day retention. Safe to run
    multiple times.
    """
    today = today or get_today()
    db = get_db()

    lands_processed = 0
    created_total = 0

    for land in db["lands"].find({}, {"user_id": 1}):
        try:
            created_total += carry_forward_land(
                str(land["_id"]), land.get("user_id"), today
            )
            lands_processed += 1
        except Exception as exc:
            print(f"[PEST-HISTORY] Failed for land {land.get('_id')}: {exc}")

    removed = cleanup_old_records(today)

    summary = {
        "date": today.isoformat(),
        "lands_processed": lands_processed,
        "records_created": created_total,
        "records_removed": removed,
    }
    print(f"[PEST-HISTORY] Daily job done: {summary}")
    return summary
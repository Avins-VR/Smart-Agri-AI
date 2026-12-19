# backend/services/npk_history_service.py
"""
Rolling NPK prediction history.

* One record per land per calendar date (unique index land_id + date).
* The existing NPK Random Forest (predict_npk) is reused unchanged.
* The database holds today + the 14 days before it (15 records).
* The history shown to the farmer is the 14 COMPLETED days ending yesterday.
  Today's prediction is stored but appears in the history from tomorrow.
* Records older than the window are deleted.
* Yesterday and today are refreshed on every run (yesterday gets its final
  weather); older records are never overwritten.
"""

import traceback
from datetime import date, datetime, timedelta, timezone

from pymongo.errors import DuplicateKeyError

from db import get_db
from services.constants import CROP_VARIETIES
from services.crop_stage_service import get_stage_for_age
from services.npk_service import predict_npk
from services.pest_history_service import get_today
from services.soil_history_service import _fetch_weather_window
from services.soil_moisture_service import predict_soil_moisture_rf

COLLECTION_NAME = "npk_history"
HISTORY_DAYS = 14                   # completed days shown in the history
STORED_DAYS = HISTORY_DAYS + 1      # + today


# ── Helpers ──────────────────────────────────────────────────────────────────

def _col():
    return get_db()[COLLECTION_NAME]


def _store_start(today: date) -> date:
    return today - timedelta(days=HISTORY_DAYS)


def _show_range(today: date) -> tuple[date, date]:
    end = today - timedelta(days=1)
    start = end - timedelta(days=HISTORY_DAYS - 1)
    return start, end


def _serialize(rec: dict) -> dict:
    out = dict(rec)
    out["_id"] = str(out["_id"])
    for key in ("created_at", "updated_at"):
        value = out.get(key)
        if isinstance(value, datetime):
            out[key] = value.isoformat()
    return out


def _resolve_variety(land: dict) -> str | None:
    variety = land.get("variety")
    if variety:
        return variety
    options = CROP_VARIETIES.get(land.get("crop", ""), [])
    return options[0] if options else None


def _stored_moisture(land_id: str, start: date, end: date) -> dict[str, float]:
    """Soil moisture predictions already stored for this land (if any)."""
    rows = get_db()["soil_moisture_history"].find(
        {
            "land_id": land_id,
            "date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
        },
        {"date": 1, "moisture": 1},
    )
    return {r["date"]: r["moisture"] for r in rows if r.get("moisture") is not None}


# ── Generate predictions for one land ────────────────────────────────────────

def generate_for_land(land: dict, weather: dict[str, dict], today: date) -> int:
    """
    Fill the land's stored window (today-14 … today). Missing days are
    predicted and inserted; yesterday and today are refreshed.
    Returns the number of records written.
    """
    land_id = str(land["_id"])
    user_id = land.get("user_id")
    crop = land.get("crop")
    soil_type = land.get("soil")
    variety = _resolve_variety(land)

    if not crop or not soil_type or not variety or not land.get("planting_date"):
        print(f"[NPK-HISTORY] Skipping land {land_id}: missing crop/soil/variety/planting date")
        return 0

    planting = date.fromisoformat(str(land["planting_date"]))
    col = _col()
    start = _store_start(today)
    refresh_from = today - timedelta(days=1)

    existing = {
        r["date"]
        for r in col.find(
            {
                "land_id": land_id,
                "date": {"$gte": start.isoformat(), "$lte": today.isoformat()},
            },
            {"date": 1},
        )
    }

    moisture_map = _stored_moisture(land_id, start, today)

    written = 0
    for offset in range(STORED_DAYS):
        day = start + timedelta(days=offset)
        day_s = day.isoformat()

        if day_s in existing and day < refresh_from:
            continue

        w = weather.get(day_s)
        if w is None:
            continue

        offset_days = max(0, (day - planting).days)
        stage = get_stage_for_age(planting, variety, offset_days)

        moisture = moisture_map.get(day_s)
        if moisture is None:
            moisture, _ = predict_soil_moisture_rf(
                temp=w["temp"],
                humidity=w["humidity"],
                rain_str=w["rain"],
                sunlight=w["sunlight"],
                crop=crop,
                stage=stage,
            )

        npk = predict_npk(
            temperature=w["temp"],
            humidity=w["humidity"],
            rainfall=10 if w["rain"] == "Yes" else 0,
            crop=crop,
            soil_type=soil_type,
            variety=variety,
            soil_moisture=moisture,
        )

        now = datetime.now(timezone.utc)
        fields = {
            "user_id": user_id,
            "n": float(npk["n"]),
            "p": float(npk["p"]),
            "k": float(npk["k"]),
            "crop": crop,
            "variety": variety,
            "soil_type": soil_type,
            "soil_moisture": float(moisture),
            "weather": w,
            "updated_at": now,
        }

        try:
            col.update_one(
                {"land_id": land_id, "date": day_s},
                {"$set": fields, "$setOnInsert": {"created_at": now}},
                upsert=True,
            )
            written += 1
        except DuplicateKeyError:
            pass

    return written


# ── Retention ────────────────────────────────────────────────────────────────

def cleanup_old_records(today: date | None = None, land_id: str | None = None) -> int:
    today = today or get_today()
    query = {"date": {"$lt": _store_start(today).isoformat()}}
    if land_id is not None:
        query["land_id"] = land_id
    return _col().delete_many(query).deleted_count


# ── Daily job ────────────────────────────────────────────────────────────────

def run_daily_job(today: date | None = None) -> dict:
    """
    For every registered land: predict and store missing days (including
    today), refresh yesterday and today, then delete older records.
    Safe to run multiple times.
    """
    today = today or get_today()
    db = get_db()

    try:
        weather = _fetch_weather_window(_store_start(today), today)
    except Exception as exc:
        print(f"[NPK-HISTORY] Daily job aborted: {exc}")
        return {"date": today.isoformat(), "error": str(exc)}

    lands_processed = 0
    written_total = 0

    for land in db["lands"].find({}):
        try:
            written_total += generate_for_land(land, weather, today)
            lands_processed += 1
        except Exception:
            print(f"[NPK-HISTORY] Failed for land {land.get('_id')}:")
            traceback.print_exc()

    removed = cleanup_old_records(today)

    summary = {
        "date": today.isoformat(),
        "lands_processed": lands_processed,
        "records_written": written_total,
        "records_removed": removed,
    }
    print(f"[NPK-HISTORY] Daily job done: {summary}")
    return summary


# ── Read history (excludes today) ────────────────────────────────────────────

def get_history(land: dict, today: date | None = None) -> list[dict]:
    """
    Return exactly 14 entries (oldest → newest) ending YESTERDAY. Today's
    record is never returned. If the window is incomplete (new land, server
    was down), it is filled on demand first.
    """
    today = today or get_today()
    land_id = str(land["_id"])
    show_start, show_end = _show_range(today)

    count = _col().count_documents({
        "land_id": land_id,
        "date": {"$gte": show_start.isoformat(), "$lte": show_end.isoformat()},
    })

    if count < HISTORY_DAYS:
        try:
            weather = _fetch_weather_window(_store_start(today), today)
            generate_for_land(land, weather, today)
        except Exception:
            print(f"[NPK-HISTORY] On-demand fill failed for land {land_id}:")
            traceback.print_exc()

    cleanup_old_records(today, land_id=land_id)

    by_date = {
        r["date"]: r
        for r in _col().find({
            "land_id": land_id,
            "date": {"$gte": show_start.isoformat(), "$lte": show_end.isoformat()},
        })
    }

    days = []
    for offset in range(HISTORY_DAYS):
        day_s = (show_start + timedelta(days=offset)).isoformat()
        rec = by_date.get(day_s)
        if rec is None:
            days.append({"date": day_s, "n": None, "p": None, "k": None})
        else:
            days.append(_serialize(rec))
    return days
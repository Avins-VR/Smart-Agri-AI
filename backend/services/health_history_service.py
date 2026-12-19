# backend/services/health_history_service.py
"""
Rolling 14-day crop health score history.

Only the RESULT is stored here (score, category, status). The inputs are read
from their own sources at calculation time, matched by date and land:
  * pest prediction      -> pest_detection_history
  * soil moisture        -> soil_moisture_history
  * N, P, K              -> npk_history
  * temperature/humidity -> weather API (Open-Meteo), for that date

The existing compute_health_score() / get_health_status() are reused unchanged.
If any input is missing for a date, nothing is substituted: the record is
saved as status="incomplete" with health_score=None and missing_fields
(names only). A day that already has a complete score is never overwritten by
an incomplete recalculation.

Window: the 14 completed days ending yesterday.
"""

import traceback
from datetime import date, datetime, timedelta, timezone

from pymongo.errors import DuplicateKeyError

from db import get_db
from services.health_service import compute_health_score, get_health_status
from services.pest_history_service import get_today, get_history as get_pest_history
from services.soil_history_service import (
    get_history as get_soil_history,
    _fetch_weather_window,
)
from services.npk_history_service import get_history as get_npk_history

COLLECTION_NAME = "crop_health_history"
RETENTION_DAYS = 14

REQUIRED_INPUTS = (
    "pest_prediction",
    "soil_moisture",
    "n",
    "p",
    "k",
    "temperature",
    "humidity",
)

# Input fields that older versions copied into this collection; removed on update
LEGACY_FIELDS = {
    "pest_prediction": "",
    "pest_record_type": "",
    "soil_moisture": "",
    "n": "",
    "p": "",
    "k": "",
    "temperature": "",
    "humidity": "",
}


# ── Helpers ──────────────────────────────────────────────────────────────────

def _col():
    return get_db()[COLLECTION_NAME]


def _window(today: date) -> tuple[date, date]:
    end = today - timedelta(days=1)
    start = end - timedelta(days=RETENTION_DAYS - 1)
    return start, end


def _serialize(rec: dict) -> dict:
    out = dict(rec)
    out["_id"] = str(out["_id"])
    for key in ("created_at", "updated_at"):
        value = out.get(key)
        if isinstance(value, datetime):
            out[key] = value.isoformat()
    return out


def _by_date(collection: str, land_id: str, start: date, end: date) -> dict[str, dict]:
    rows = get_db()[collection].find({
        "land_id": land_id,
        "date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    })
    return {r["date"]: r for r in rows}


def _ensure_dependencies(land: dict) -> None:
    """
    Make sure the pest / soil moisture / NPK histories exist for this land
    (each fills its own missing days on demand). Used only when the health
    window is incomplete, e.g. for a brand-new land.
    """
    land_id = str(land["_id"])

    try:
        get_pest_history(land_id, land.get("user_id"))
    except Exception:
        print(f"[HEALTH-HISTORY] Pest history fill failed for land {land_id}")
        traceback.print_exc()

    try:
        get_soil_history(land)
    except Exception:
        print(f"[HEALTH-HISTORY] Soil history fill failed for land {land_id}")
        traceback.print_exc()

    try:
        get_npk_history(land)
    except Exception:
        print(f"[HEALTH-HISTORY] NPK history fill failed for land {land_id}")
        traceback.print_exc()


# ── Generate the window for one land ─────────────────────────────────────────

def generate_for_land(land: dict, weather: dict[str, dict], today: date) -> int:
    """
    Calculate and upsert the 14 daily health results for one land.
    `weather` is {"YYYY-MM-DD": {"temp", "humidity", ...}} from the weather API.
    Only the result is stored. Returns the number of records written.
    """
    land_id = str(land["_id"])
    user_id = land.get("user_id")
    start, end = _window(today)

    pest = _by_date("pest_detection_history", land_id, start, end)
    soil = _by_date("soil_moisture_history", land_id, start, end)
    npk = _by_date("npk_history", land_id, start, end)
    existing = _by_date(COLLECTION_NAME, land_id, start, end)

    col = _col()
    written = 0

    for offset in range(RETENTION_DAYS):
        day_s = (start + timedelta(days=offset)).isoformat()

        prediction = (pest.get(day_s) or {}).get("prediction") or {}
        w = weather.get(day_s) or {}

        inputs = {
            "pest_prediction": prediction.get("classification"),
            "soil_moisture":   (soil.get(day_s) or {}).get("moisture"),
            "n":               (npk.get(day_s) or {}).get("n"),
            "p":               (npk.get(day_s) or {}).get("p"),
            "k":               (npk.get(day_s) or {}).get("k"),
            "temperature":     w.get("temp"),
            "humidity":        w.get("humidity"),
        }

        missing = [key for key in REQUIRED_INPUTS if inputs[key] is None]

        if missing:
            # Never replace a good score with an incomplete recalculation
            if (existing.get(day_s) or {}).get("status") == "complete":
                continue
            score = None
            category = None
            status = "incomplete"
        else:
            score = compute_health_score(
                pest_prediction=inputs["pest_prediction"],
                moisture_numeric=float(inputs["soil_moisture"]),
                temp=float(inputs["temperature"]),
                humidity=float(inputs["humidity"]),
                n=float(inputs["n"]),
                p=float(inputs["p"]),
                k=float(inputs["k"]),
            )
            category = get_health_status(score)["label"]
            status = "complete"

        now = datetime.now(timezone.utc)
        fields = {
            "user_id":         user_id,
            "health_score":    score,
            "health_category": category,
            "status":          status,
            "missing_fields":  missing,
            "updated_at":      now,
        }

        try:
            col.update_one(
                {"land_id": land_id, "date": day_s},
                {
                    "$set": fields,
                    "$unset": LEGACY_FIELDS,
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )
            written += 1
        except DuplicateKeyError:
            pass

    return written


# ── Retention ────────────────────────────────────────────────────────────────

def cleanup_old_records(today: date | None = None, land_id: str | None = None) -> int:
    today = today or get_today()
    start, _ = _window(today)
    query = {"date": {"$lt": start.isoformat()}}
    if land_id is not None:
        query["land_id"] = land_id
    return _col().delete_many(query).deleted_count


# ── Daily job ────────────────────────────────────────────────────────────────

def run_daily_job(today: date | None = None) -> dict:
    """
    For every registered land: calculate the 14-day health results from the
    stored pest / soil moisture / NPK data and the weather API, then delete
    older records. Safe to run multiple times.
    """
    today = today or get_today()
    start, end = _window(today)
    db = get_db()

    try:
        weather = _fetch_weather_window(start, end)
    except Exception as exc:
        print(f"[HEALTH-HISTORY] Daily job aborted: {exc}")
        return {"date": today.isoformat(), "error": str(exc)}

    lands_processed = 0
    written_total = 0

    for land in db["lands"].find({}):
        try:
            written_total += generate_for_land(land, weather, today)
            lands_processed += 1
        except Exception:
            print(f"[HEALTH-HISTORY] Failed for land {land.get('_id')}:")
            traceback.print_exc()

    removed = cleanup_old_records(today)

    summary = {
        "date": today.isoformat(),
        "lands_processed": lands_processed,
        "records_written": written_total,
        "records_removed": removed,
    }
    print(f"[HEALTH-HISTORY] Daily job done: {summary}")
    return summary


# ── Read history ─────────────────────────────────────────────────────────────

def get_history(land: dict, today: date | None = None) -> list[dict]:
    """
    Return exactly 14 entries (oldest -> newest) ending yesterday. If the
    window has not been created yet (new land, server was down), the
    dependency histories and the health window are filled on demand first.
    """
    today = today or get_today()
    land_id = str(land["_id"])
    start, end = _window(today)

    count = _col().count_documents({
        "land_id": land_id,
        "date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    })

    if count < RETENTION_DAYS:
        try:
            _ensure_dependencies(land)
            weather = _fetch_weather_window(start, end)
            generate_for_land(land, weather, today)
        except Exception:
            print(f"[HEALTH-HISTORY] On-demand fill failed for land {land_id}:")
            traceback.print_exc()

    cleanup_old_records(today, land_id=land_id)

    by_date = _by_date(COLLECTION_NAME, land_id, start, end)

    days = []
    for offset in range(RETENTION_DAYS):
        day_s = (start + timedelta(days=offset)).isoformat()
        rec = by_date.get(day_s)
        if rec is None:
            days.append({
                "date": day_s,
                "health_score": None,
                "health_category": None,
                "status": "no_data",
                "missing_fields": [],
            })
        else:
            days.append(_serialize(rec))
    return days
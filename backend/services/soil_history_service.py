# backend/services/soil_history_service.py
"""
Rolling 14-day soil moisture prediction history.

* One record per land per calendar date (unique index land_id + date).
* The existing Random Forest model (predict_soil_moisture_rf) is reused unchanged.
* A daily scheduler job fills every land's window, even if nobody logs in.
* The window is the 14 days ending YESTERDAY. Today's value appears on the
  chart tomorrow.
* Records older than the 14-day window are deleted.
"""

import time
import traceback
from datetime import date, datetime, timedelta, timezone

import requests
from pymongo.errors import DuplicateKeyError

from config import get_config
from db import get_db
from services.constants import CROP_VARIETIES, WEATHER_LAT, WEATHER_LON
from services.crop_stage_service import get_stage_for_age
from services.soil_moisture_service import predict_soil_moisture_rf
from services.pest_history_service import get_today

COLLECTION_NAME = "soil_moisture_history"
RETENTION_DAYS = 14


# ── Helpers ──────────────────────────────────────────────────────────────────

def _col():
    return get_db()[COLLECTION_NAME]


def _default_end() -> date:
    """Last day of the window: yesterday in the project timezone."""
    return get_today() - timedelta(days=1)


def _window_start(end: date) -> date:
    return end - timedelta(days=RETENTION_DAYS - 1)


def _serialize(rec: dict) -> dict:
    out = dict(rec)
    out["_id"] = str(out["_id"])
    created = out.get("created_at")
    if isinstance(created, datetime):
        out["created_at"] = created.isoformat()
    return out


def _resolve_variety(land: dict) -> str | None:
    variety = land.get("variety")
    if variety:
        return variety
    options = CROP_VARIETIES.get(land.get("crop", ""), [])
    return options[0] if options else None


# ── Weather (one call covers the whole 14-day window) ────────────────────────

def _fetch_weather_window(start: date, end: date) -> dict[str, dict]:
    """
    Return {"YYYY-MM-DD": {"temp", "humidity", "rain", "sunlight"}} for every
    day in [start, end]. Same Yes/No and Low/Moderate/High rules as the
    frontend's fetch14DayWeather().
    """
    tz = get_config().APP_TIMEZONE
    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={WEATHER_LAT}&longitude={WEATHER_LON}"
        f"&start_date={start.isoformat()}&end_date={end.isoformat()}"
        f"&daily=temperature_2m_max,precipitation_sum,"
        f"relative_humidity_2m_mean,sunshine_duration"
        f"&timezone={tz}"
    )

    last_exc = None
    for _ in range(3):
        try:
            resp = requests.get(url, timeout=20)
            resp.raise_for_status()
            daily = resp.json()["daily"]

            result = {}
            for i, day_s in enumerate(daily["time"]):
                temp = daily["temperature_2m_max"][i]
                humidity = daily["relative_humidity_2m_mean"][i]
                precip = daily["precipitation_sum"][i]
                sunshine = daily["sunshine_duration"][i]

                if temp is None or humidity is None:
                    continue

                precip = precip or 0
                sunshine = sunshine or 0

                result[day_s] = {
                    "temp": float(temp),
                    "humidity": float(humidity),
                    "rain": "Yes" if precip > 0 else "No",
                    "sunlight": (
                        "High" if sunshine > 25000
                        else "Moderate" if sunshine > 12000
                        else "Low"
                    ),
                }
            return result
        except Exception as exc:
            last_exc = exc
            time.sleep(1)

    raise RuntimeError(f"Weather fetch failed after 3 attempts: {last_exc}")


# ── Generate predictions for one land ────────────────────────────────────────

def generate_for_land(land: dict, weather: dict[str, dict], end: date) -> int:
    """
    Fill the land's 14-day window ending at `end`. Missing days are predicted
    and inserted. The last day of the window is refreshed on every run; older
    stored records are never overwritten.
    Returns the number of records written.
    """
    land_id = str(land["_id"])
    user_id = land.get("user_id")
    crop = land.get("crop")
    variety = _resolve_variety(land)

    if not crop or not variety or not land.get("planting_date"):
        print(f"[SOIL-HISTORY] Skipping land {land_id}: missing crop/variety/planting date")
        return 0

    planting = date.fromisoformat(str(land["planting_date"]))
    col = _col()
    start = _window_start(end)
    end_s = end.isoformat()

    existing = {
        r["date"]
        for r in col.find(
            {
                "land_id": land_id,
                "date": {"$gte": start.isoformat(), "$lte": end_s},
            },
            {"date": 1},
        )
    }

    written = 0
    for offset in range(RETENTION_DAYS):
        day = start + timedelta(days=offset)
        day_s = day.isoformat()

        if day_s in existing and day_s != end_s:
            continue

        w = weather.get(day_s)
        if w is None:
            continue

        offset_days = max(0, (day - planting).days)
        stage = get_stage_for_age(planting, variety, offset_days)

        moisture, label = predict_soil_moisture_rf(
            temp=w["temp"],
            humidity=w["humidity"],
            rain_str=w["rain"],
            sunlight=w["sunlight"],
            crop=crop,
            stage=stage,
        )

        fields = {
            "user_id": user_id,
            "moisture": float(moisture),
            "label": label,
            "crop": crop,
            "variety": variety,
            "stage": stage,
            "weather": w,
        }

        try:
            col.update_one(
                {"land_id": land_id, "date": day_s},
                {
                    "$set": fields,
                    "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
                },
                upsert=True,
            )
            written += 1
        except DuplicateKeyError:
            pass

    return written


# ── Retention ────────────────────────────────────────────────────────────────

def cleanup_old_records(end: date | None = None, land_id: str | None = None) -> int:
    end = end or _default_end()
    query = {"date": {"$lt": _window_start(end).isoformat()}}
    if land_id is not None:
        query["land_id"] = land_id
    return _col().delete_many(query).deleted_count


# ── Daily job ────────────────────────────────────────────────────────────────

def run_daily_job(today: date | None = None) -> dict:
    """
    For every registered land: predict and store the missing days of the
    14-day window ending yesterday, then delete older records.
    Safe to run multiple times.

    `today` (optional) is treated as the LAST day of the window, which keeps
    the tests explicit about dates.
    """
    end = today or _default_end()
    db = get_db()

    try:
        weather = _fetch_weather_window(_window_start(end), end)
    except Exception as exc:
        print(f"[SOIL-HISTORY] Daily job aborted: {exc}")
        return {"date": end.isoformat(), "error": str(exc)}

    lands_processed = 0
    written_total = 0

    for land in db["lands"].find({}):
        try:
            written_total += generate_for_land(land, weather, end)
            lands_processed += 1
        except Exception:
            print(f"[SOIL-HISTORY] Failed for land {land.get('_id')}:")
            traceback.print_exc()

    removed = cleanup_old_records(end)

    summary = {
        "date": end.isoformat(),
        "lands_processed": lands_processed,
        "records_written": written_total,
        "records_removed": removed,
    }
    print(f"[SOIL-HISTORY] Daily job done: {summary}")
    return summary


# ── Read history ─────────────────────────────────────────────────────────────

def get_history(land: dict, today: date | None = None) -> list[dict]:
    """
    Return exactly 14 entries (oldest → newest) ending yesterday. If the
    window is incomplete (new land, server was down), it is filled on demand
    first.
    """
    end = today or _default_end()
    land_id = str(land["_id"])
    start = _window_start(end)

    count = _col().count_documents({
        "land_id": land_id,
        "date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    })

    if count < RETENTION_DAYS:
        try:
            weather = _fetch_weather_window(start, end)
            generate_for_land(land, weather, end)
        except Exception:
            print(f"[SOIL-HISTORY] On-demand fill failed for land {land_id}:")
            traceback.print_exc()

    cleanup_old_records(end, land_id=land_id)

    by_date = {
        r["date"]: r
        for r in _col().find({
            "land_id": land_id,
            "date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
        })
    }

    days = []
    for offset in range(RETENTION_DAYS):
        day_s = (start + timedelta(days=offset)).isoformat()
        rec = by_date.get(day_s)
        if rec is None:
            days.append({"date": day_s, "moisture": None, "label": None})
        else:
            days.append(_serialize(rec))
    return days
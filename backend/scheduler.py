# backend/scheduler.py
"""
Daily schedulers for the rolling histories.

Pest history   : 00:05 in APP_TIMEZONE
Soil moisture  : 00:10 in APP_TIMEZONE
NPK            : 00:15 in APP_TIMEZONE

At startup one catch-up job runs all four IN ORDER to fill days missed while
the server was down. Jobs are idempotent, so repeated or parallel runs never
create duplicate records.
"""

import traceback

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from config import get_config
from services.pest_history_service import run_daily_job as run_pest_job
from services.soil_history_service import run_daily_job as run_soil_job
from services.npk_history_service import run_daily_job as run_npk_job

_scheduler: BackgroundScheduler | None = None


def _safe_run_pest():
    try:
        run_pest_job()
    except Exception:
        print("[PEST-HISTORY] Daily job failed:")
        traceback.print_exc()


def _safe_run_soil():
    try:
        run_soil_job()
    except Exception:
        print("[SOIL-HISTORY] Daily job failed:")
        traceback.print_exc()


def _safe_run_npk():
    try:
        run_npk_job()
    except Exception:
        print("[NPK-HISTORY] Daily job failed:")
        traceback.print_exc()


def _startup_catchup():
    """Run all history jobs in dependency order."""
    _safe_run_pest()
    _safe_run_soil()
    _safe_run_npk()


def start_scheduler() -> BackgroundScheduler:
    global _scheduler

    if _scheduler is not None:
        return _scheduler

    tz_name = get_config().APP_TIMEZONE

    scheduler = BackgroundScheduler(timezone=tz_name)

    scheduler.add_job(
        _safe_run_pest,
        CronTrigger(hour=0, minute=5, timezone=tz_name),
        id="pest_history_daily",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _safe_run_soil,
        CronTrigger(hour=0, minute=10, timezone=tz_name),
        id="soil_history_daily",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _safe_run_npk,
        CronTrigger(hour=0, minute=15, timezone=tz_name),
        id="npk_history_daily",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )

    # One-time ordered catch-up right after startup
    scheduler.add_job(_startup_catchup, id="history_startup_catchup")

    scheduler.start()
    _scheduler = scheduler
    print(
        f"[SCHEDULER] Started (pest 00:05, soil 00:10, NPK 00:15, "
        f"health 00:20, {tz_name})."
    )
    return _scheduler
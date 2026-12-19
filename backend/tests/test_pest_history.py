# backend/tests/test_pest_history.py
import os
import sys

os.environ["DB_NAME"] = "smart_agri_ai_test"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import date, timedelta

from pymongo.errors import DuplicateKeyError

from db import get_db
from services import pest_history_service as svc

PASSED = 0
FAILED = 0


def check(name, condition):
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED += 1
        print(f"  FAIL  {name}")


db = get_db()
col = db[svc.COLLECTION_NAME]
col.delete_many({})
db["lands"].delete_many({})

USER_1, USER_2, USER_3 = "user_1", "user_2", "user_3"
LAND_A = str(db["lands"].insert_one({"user_id": USER_1, "name": "A"}).inserted_id)
LAND_B = str(db["lands"].insert_one({"user_id": USER_2, "name": "B"}).inserted_id)
LAND_C = str(db["lands"].insert_one({"user_id": USER_3, "name": "C"}).inserted_id)

D1 = date(2026, 12, 1)


def day(n):
    return D1 + timedelta(days=n - 1)


def rec(land, d):
    return col.find_one({"land_id": land, "date": d.isoformat()})


def status(land, d):
    r = rec(land, d)
    return r["prediction"]["pest_status"] if r else None


def rtype(land, d):
    r = rec(land, d)
    return r["record_type"] if r else None


def count(land):
    return col.count_documents({"land_id": land})


def upload(land, user, cls, d, conf=80.0):
    svc.save_prediction(user, land, cls, conf, health_score=60,
                        health_category="Moderate", today=d)


print("\n── Timeline for land A ──")

# Day 1: upload → Pest
svc.run_daily_job(today=day(1))
upload(LAND_A, USER_1, "Pest Attack", day(1))
check("1. New pest prediction stored", status(LAND_A, day(1)) == "Detected"
      and rtype(LAND_A, day(1)) == "new_prediction")

# Day 2: no upload → carried forward
svc.run_daily_job(today=day(2))
check("2. Next day without upload creates carried-forward record",
      rtype(LAND_A, day(2)) == "carried_forward"
      and status(LAND_A, day(2)) == "Detected"
      and rec(LAND_A, day(2))["original_prediction_date"] == day(1).isoformat()
      and rec(LAND_A, day(2))["image_path"] is None)

# Day 3: no upload
svc.run_daily_job(today=day(3))
check("3. Multiple days without upload keep latest prediction",
      status(LAND_A, day(3)) == "Detected")

# Day 4: Healthy upload replaces carried-forward Pest
svc.run_daily_job(today=day(4))
upload(LAND_A, USER_1, "Healthy", day(4), conf=92.0)
svc.run_daily_job(today=day(5))
svc.run_daily_job(today=day(6))
check("4. New Healthy replaces carried-forward Pest",
      status(LAND_A, day(4)) == "Not Detected"
      and rtype(LAND_A, day(4)) == "new_prediction"
      and status(LAND_A, day(5)) == "Not Detected"
      and status(LAND_A, day(6)) == "Not Detected"
      and status(LAND_A, day(2)) == "Detected")

# Day 7: Pest upload replaces carried-forward Healthy
svc.run_daily_job(today=day(7))
upload(LAND_A, USER_1, "Pest Attack", day(7))
svc.run_daily_job(today=day(8))
check("5. New Pest replaces carried-forward Healthy",
      status(LAND_A, day(7)) == "Detected"
      and rtype(LAND_A, day(7)) == "new_prediction"
      and status(LAND_A, day(8)) == "Detected"
      and rtype(LAND_A, day(8)) == "carried_forward")

# Day 9: two uploads on the same day → one record, latest wins
svc.run_daily_job(today=day(9))
upload(LAND_A, USER_1, "Healthy", day(9), conf=70.0)
upload(LAND_A, USER_1, "Pest Attack", day(9), conf=88.0)
same_day = col.count_documents({"land_id": LAND_A, "date": day(9).isoformat()})
check("6. Multiple uploads on same day update the same record",
      same_day == 1
      and status(LAND_A, day(9)) == "Detected"
      and rec(LAND_A, day(9))["prediction"]["confidence"] == 88.0)

# Land B: independent history
upload(LAND_B, USER_2, "Healthy", day(9))
check("8. Different lands keep independent histories",
      status(LAND_B, day(9)) == "Not Detected"
      and status(LAND_A, day(9)) == "Detected"
      and rec(LAND_B, day(8)) is None)

for n in range(10, 15):
    svc.run_daily_job(today=day(n))

check("   Land A has 14 days (Dec 1–14) before rollover",
      count(LAND_A) == 14 and rec(LAND_A, day(1)) is not None)
check("   Land B only carries from its own first prediction",
      count(LAND_B) == 6
      and all(status(LAND_B, day(n)) == "Not Detected" for n in range(9, 15)))

# Day 15 rollover
svc.run_daily_job(today=day(15))
dates_a = sorted(r["date"] for r in col.find({"land_id": LAND_A}))
expected = [day(n).isoformat() for n in range(2, 16)]
check("7. Dec 15 removes Dec 1 and keeps Dec 2–15",
      dates_a == expected and rec(LAND_A, day(1)) is None)

# Idempotency
before = col.count_documents({})
svc.run_daily_job(today=day(15))
svc.run_daily_job(today=day(15))
check("9. Running the scheduler multiple times creates no duplicates",
      col.count_documents({}) == before)

try:
    col.insert_one({"land_id": LAND_A, "date": day(15).isoformat()})
    dup_blocked = False
except DuplicateKeyError:
    dup_blocked = True
check("   Unique index (land_id, date) blocks duplicates", dup_blocked)

# History endpoint helper returns exactly 14 ordered entries
hist = svc.get_history(LAND_A, USER_1, today=day(15))
check("   get_history returns 14 ordered days",
      len(hist) == 14
      and [h["date"] for h in hist] == expected)

# No login / no scheduler for several days → backfill on the next run
print("\n── Land C: farmer inactive, scheduler ran only once ──")
cu = date(2026, 12, 20)
upload(LAND_C, USER_3, "Pest Attack", cu)
svc.carry_forward_land(LAND_C, USER_3, today=cu + timedelta(days=5))
check("10. Missed days are backfilled from the latest prediction",
      count(LAND_C) == 6
      and all(status(LAND_C, cu + timedelta(days=i)) == "Detected" for i in range(6)))

print(f"\nResult: {PASSED} passed, {FAILED} failed")
col.delete_many({})
db["lands"].delete_many({})
sys.exit(1 if FAILED else 0)
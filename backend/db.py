# backend/db.py
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError
from config import get_config

_client: MongoClient | None = None
_db: Database | None = None


def get_db() -> Database:
    """
    Return a singleton MongoDB database instance.
    Raises RuntimeError if the connection cannot be established.
    """
    global _client, _db

    if _db is not None:
        return _db

    cfg = get_config()
    try:
        _client = MongoClient(cfg.MONGO_URI, serverSelectionTimeoutMS=5000)
        # Ping to verify the connection is alive
        _client.admin.command("ping")
        _db = _client[cfg.DB_NAME]
        print(f"[DB] Connected to MongoDB — database: '{cfg.DB_NAME}'")
        _ensure_indexes(_db)
        return _db
    except (ConnectionFailure, ServerSelectionTimeoutError) as exc:
        raise RuntimeError(f"[DB] Could not connect to MongoDB: {exc}") from exc


def _ensure_indexes(db: Database) -> None:
    """Create indexes once at startup so lookups are always fast."""
    db["users"].create_index("email", unique=True)
    db["users"].create_index("phone")
    db["lands"].create_index("user_id")
    db["lands"].create_index("created_at")

    # Pest detection history: exactly one record per land per calendar date
    db["pest_detection_history"].create_index(
        [("land_id", 1), ("date", 1)],
        unique=True,
        name="uniq_land_date",
    )
    db["pest_detection_history"].create_index("date", name="idx_date")
    db["pest_detection_history"].create_index("user_id", name="idx_user")

    # Soil moisture prediction history: exactly one record per land per date
    db["soil_moisture_history"].create_index(
        [("land_id", 1), ("date", 1)],
        unique=True,
        name="uniq_land_date",
    )
    db["soil_moisture_history"].create_index("date", name="idx_date")
    db["soil_moisture_history"].create_index("user_id", name="idx_user")
    print("[DB] Indexes verified.")

    # NPK prediction history: exactly one record per land per date
    db["npk_history"].create_index(
        [("land_id", 1), ("date", 1)],
        unique=True,
        name="uniq_land_date",
    )
    db["npk_history"].create_index("date", name="idx_date")
    db["npk_history"].create_index("user_id", name="idx_user")

    # Crop health history: exactly one record per land per date
    db["crop_health_history"].create_index(
        [("land_id", 1), ("date", 1)],
        unique=True,
        name="uniq_land_date",
    )
    db["crop_health_history"].create_index("date", name="idx_date")
    db["crop_health_history"].create_index("user_id", name="idx_user")
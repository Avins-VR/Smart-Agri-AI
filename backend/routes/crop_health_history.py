# backend/routes/crop_health_history.py
"""
GET /api/crop-health-history/<land_id>  — latest 14 days of crop health scores
"""

from flask import Blueprint, jsonify, g
from pymongo.errors import PyMongoError

from routes.lands import jwt_required, _get_land_or_404
from services.health_history_service import get_history, RETENTION_DAYS

crop_health_history_bp = Blueprint(
    "crop_health_history", __name__, url_prefix="/api/crop-health-history"
)


@crop_health_history_bp.route("/<land_id>", methods=["GET"])
@jwt_required
def get_crop_health_history(land_id: str):
    land, err = _get_land_or_404(land_id, g.user_id)
    if err:
        return err

    try:
        history = get_history(land)
    except PyMongoError as exc:
        return jsonify({
            "success": False,
            "message": f"Database error while fetching crop health history: {exc}",
        }), 500

    return jsonify({
        "success": True,
        "land_id": str(land["_id"]),
        "days": RETENTION_DAYS,
        "history": history,
    }), 200
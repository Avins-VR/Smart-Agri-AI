# backend/routes/pest_history.py
"""
GET /api/pest-history/<land_id>  — latest 14 days of pest status for a land
"""

from flask import Blueprint, jsonify, g
from pymongo.errors import PyMongoError

from routes.lands import jwt_required, _get_land_or_404
from services.pest_history_service import get_history, RETENTION_DAYS

pest_history_bp = Blueprint("pest_history", __name__, url_prefix="/api/pest-history")


@pest_history_bp.route("/<land_id>", methods=["GET"])
@jwt_required
def get_pest_history(land_id: str):
    land, err = _get_land_or_404(land_id, g.user_id)
    if err:
        return err

    try:
        history = get_history(str(land["_id"]), land["user_id"])
    except PyMongoError as exc:
        return jsonify({
            "success": False,
            "message": f"Database error while fetching pest history: {exc}",
        }), 500

    return jsonify({
        "success": True,
        "land_id": str(land["_id"]),
        "days": RETENTION_DAYS,
        "history": history,
    }), 200
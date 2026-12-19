# backend/routes/soil_history.py
"""
GET /api/soil-history/<land_id>  — latest 14 days of predicted soil moisture
"""

from flask import Blueprint, jsonify, g
from pymongo.errors import PyMongoError

from routes.lands import jwt_required, _get_land_or_404
from services.soil_history_service import get_history, RETENTION_DAYS

soil_history_bp = Blueprint("soil_history", __name__, url_prefix="/api/soil-history")


@soil_history_bp.route("/<land_id>", methods=["GET"])
@jwt_required
def get_soil_history(land_id: str):
    land, err = _get_land_or_404(land_id, g.user_id)
    if err:
        return err

    try:
        history = get_history(land)
    except PyMongoError as exc:
        return jsonify({
            "success": False,
            "message": f"Database error while fetching soil moisture history: {exc}",
        }), 500

    return jsonify({
        "success": True,
        "land_id": str(land["_id"]),
        "days": RETENTION_DAYS,
        "history": history,
    }), 200
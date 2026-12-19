# backend/routes/npk_history.py
"""
GET /api/npk-history/<land_id>  — previous 14 days of predicted NPK
(today's prediction is excluded)
"""

from flask import Blueprint, jsonify, g
from pymongo.errors import PyMongoError

from routes.lands import jwt_required, _get_land_or_404
from services.npk_history_service import get_history, HISTORY_DAYS

npk_history_bp = Blueprint("npk_history", __name__, url_prefix="/api/npk-history")


@npk_history_bp.route("/<land_id>", methods=["GET"])
@jwt_required
def get_npk_history(land_id: str):
    land, err = _get_land_or_404(land_id, g.user_id)
    if err:
        return err

    try:
        history = get_history(land)
    except PyMongoError as exc:
        return jsonify({
            "success": False,
            "message": f"Database error while fetching NPK history: {exc}",
        }), 500

    return jsonify({
        "success": True,
        "land_id": str(land["_id"]),
        "days": HISTORY_DAYS,
        "history": history,
    }), 200
"""Dashboard and air-quality API routes."""

import os

from flask import Blueprint, jsonify, request, send_from_directory
from flask_login import current_user

from airwise_core import (
    fetch_validated_air_quality,
    get_airwise_state,
    search_locations,
)
from models import SENSITIVITY_CATEGORIES, UserProfile

web_routes = Blueprint("web", __name__)
api_routes = Blueprint("api", __name__, url_prefix="/api")


def _air_quality_status_code(payload):
    status = payload.get("status")
    if status in ("available", "stale"):
        return 200
    reason = payload.get("reason")
    if reason == "location_not_selected":
        return 400
    if reason == "location_uncertain":
        return 404
    if reason == "api_timeout":
        return 504
    return 502


@web_routes.get("/")
def home():
    return send_from_directory(os.path.dirname(os.path.abspath(__file__)), "index.html")


@web_routes.get("/health")
def health():
    return jsonify({"status": "ok"})


@web_routes.get("/sw.js")
def service_worker():
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    response = send_from_directory(
        static_dir, "sw.js", mimetype="application/javascript"
    )
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


def _resolve_sensitivity_category():
    requested = (request.args.get("sensitivity") or "").strip()
    if requested in SENSITIVITY_CATEGORIES:
        return requested
    try:
        if current_user.is_authenticated:
            profile = UserProfile.query.filter_by(user_id=current_user.id).first()
            if profile and profile.sensitivity_category in SENSITIVITY_CATEGORIES:
                return profile.sensitivity_category
    except Exception:
        pass
    return None


@api_routes.get("/air-quality")
def api_air_quality():
    requested_city = request.args.get("city")
    sensitivity = _resolve_sensitivity_category()
    kwargs = {"sensitivity_category": sensitivity} if sensitivity else {}
    payload = fetch_validated_air_quality(requested_city, **kwargs)
    return jsonify(payload), _air_quality_status_code(payload)


@api_routes.get("/state")
def api_state():
    requested_city = request.args.get("city")
    force_refresh = request.args.get("refresh", "").lower() in ("1", "true", "yes")
    sensitivity = _resolve_sensitivity_category()
    kwargs = {"sensitivity_category": sensitivity} if sensitivity else {}
    return jsonify(
        get_airwise_state(
            requested_city,
            force_refresh=force_refresh,
            **kwargs,
        )
    )


@api_routes.get("/search")
def api_search():
    query = request.args.get("q", "")
    return jsonify({"results": search_locations(query)})

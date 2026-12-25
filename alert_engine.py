"""Fail-closed AQI alert evaluation and event persistence; never sends push."""

import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from airwise_core import fetch_live_alert_reading
from extensions import db
from models import AlertAudit, AlertHistory, AlertState, PushSubscription, UserProfile


AQI_SCALE = "US EPA AQI Standard (0–500)"
AQI_SOURCE = "Open-Meteo Air Quality API"
DEFAULT_MAX_AGE_SECONDS = int(os.getenv("AIRWISE_ALERT_MAX_AGE_SECONDS", str(90 * 60)))
DEFAULT_COOLDOWN_SECONDS = int(os.getenv("AIRWISE_ALERT_COOLDOWN_SECONDS", str(30 * 60)))

AQI_BANDS = (
    (0, 50, "good", "Good", "Air quality is satisfactory; EPA describes pollution as posing little or no risk."),
    (51, 100, "moderate", "Moderate", "Air quality is acceptable; unusually sensitive people may have risk."),
    (
        101,
        150,
        "unhealthy_for_sensitive_groups",
        "Unhealthy for Sensitive Groups",
        "EPA advises members of sensitive groups to reduce prolonged or heavy outdoor exertion.",
    ),
    (
        151,
        200,
        "unhealthy",
        "Unhealthy",
        "EPA advises sensitive groups to reduce prolonged or heavy outdoor exertion; some of the general public may be affected.",
    ),
    (
        201,
        300,
        "very_unhealthy",
        "Very Unhealthy",
        "EPA describes this as a health alert, with increased risk of health effects for everyone.",
    ),
    (
        301,
        500,
        "hazardous",
        "Hazardous",
        "EPA describes this as an emergency-condition health warning; everyone is more likely to be affected.",
    ),
)
SENSITIVITY_WORDING = {
    "asthma_respiratory": "asthma / respiratory sensitivity",
    "older_adult": "older adult",
    "child": "child",
    "heart_condition": "heart condition",
}


def classify_aqi(aqi):
    """Return the EPA category band for an integer AQI, or None if invalid."""
    if isinstance(aqi, bool) or not isinstance(aqi, int) or not 0 <= aqi <= 500:
        return None
    for lower, upper, key, label, guidance in AQI_BANDS:
        if lower <= aqi <= upper:
            return {
                "lower": lower,
                "upper": upper,
                "key": key,
                "label": label,
                "guidance": guidance,
                "index": next(i for i, band in enumerate(AQI_BANDS) if band[2] == key),
            }
    return None


def _normalized_city(city):
    return " ".join(city.casefold().split()) if isinstance(city, str) else ""


def _parse_aware_datetime(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _finite_nonnegative(value):
    if isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number >= 0


def validate_live_reading(reading, expected_city, now=None, max_age_seconds=None):
    """Validate provenance, location, required values, and observation freshness."""
    if not isinstance(reading, dict) or reading.get("status") != "available":
        reason = reading.get("reason", "live_reading_unavailable") if isinstance(reading, dict) else "live_reading_unavailable"
        return None, reason
    if not expected_city or _normalized_city(reading.get("requested_city")) != _normalized_city(expected_city):
        return None, "location_mismatch"
    if not reading.get("location_confirmed"):
        return None, "location_uncertain"
    if reading.get("is_live") is not True:
        return None, "not_live"
    if reading.get("source") != AQI_SOURCE or reading.get("scale") != AQI_SCALE:
        return None, "untrusted_provenance"
    city = reading.get("city")
    if not isinstance(city, str) or not city.strip():
        return None, "location_uncertain"
    latitude = reading.get("latitude")
    longitude = reading.get("longitude")
    if not _finite_coordinate(latitude, -90, 90) or not _finite_coordinate(longitude, -180, 180):
        return None, "location_coordinates_invalid"

    aqi = reading.get("aqi")
    band = classify_aqi(aqi)
    if band is None:
        return None, "aqi_invalid"
    if not _finite_nonnegative(reading.get("pm25")) or not _finite_nonnegative(reading.get("pm10")):
        return None, "pollutant_readings_invalid"

    observed_at = _parse_aware_datetime(reading.get("timestamp"))
    if observed_at is None:
        return None, "reading_timestamp_unavailable"
    checked_at = _as_utc(now or datetime.now(timezone.utc))
    max_age = DEFAULT_MAX_AGE_SECONDS if max_age_seconds is None else max_age_seconds
    if observed_at > checked_at + timedelta(minutes=2):
        return None, "reading_timestamp_in_future"
    if checked_at - observed_at > timedelta(seconds=max_age):
        return None, "reading_stale"

    validated = dict(reading)
    validated.update(
        {
            "timestamp_utc": observed_at,
            "band": band,
            "pm25": float(reading["pm25"]),
            "pm10": float(reading["pm10"]),
        }
    )
    validated["fingerprint"] = _reading_fingerprint(validated)
    return validated, None


def _finite_coordinate(value, minimum, maximum):
    if isinstance(value, bool):
        return False
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(coordinate) and minimum <= coordinate <= maximum


def _as_utc(value):
    parsed = _parse_aware_datetime(value)
    if parsed is None:
        raise ValueError("now must be timezone-aware")
    return parsed


def _reading_fingerprint(reading):
    source_values = {
        "city": _normalized_city(reading["requested_city"]),
        "timestamp": reading["timestamp_utc"].isoformat(),
        "aqi": reading["aqi"],
        "pm25": reading["pm25"],
        "pm10": reading["pm10"],
        "scale": reading["scale"],
    }
    encoded = json.dumps(source_values, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _preference_context(sensitivity_category):
    label = SENSITIVITY_WORDING.get(sensitivity_category)
    if label:
        return "elevated", f" Saved preference: {label}; this is a user-selected preference, not a diagnosis."
    return "standard", ""


def _event_message(event_type, band, aqi, sensitivity_category):
    priority, preference = _preference_context(sensitivity_category)
    if event_type == "improvement":
        lead = f"Air quality improved to {band['label']}."
    elif event_type == "worsening":
        lead = f"Air quality worsened to {band['label']}."
    else:
        lead = f"Air quality is {band['label']}."
    message = (
        f"{lead} U.S. EPA AQI {aqi} ({band['lower']}–{band['upper']}). "
        f"{band['guidance']}{preference}"
    )
    return message[:500], priority


def _audit(user_id, location_key, city, outcome, reason=None, event_type=None, reading=None, band=None):
    db.session.add(
        AlertAudit(
            user_id=user_id,
            location_key=location_key,
            city=city,
            outcome=outcome,
            reason=reason,
            event_type=event_type,
            category=band["key"] if band else None,
            aqi=reading.get("aqi") if reading else None,
            pm25=reading.get("pm25") if reading else None,
            pm10=reading.get("pm10") if reading else None,
            scale=reading.get("scale") if reading else None,
            source=reading.get("source") if reading else None,
            reading_fingerprint=reading.get("fingerprint") if reading else None,
            reading_timestamp=reading.get("timestamp_utc") if reading else None,
        )
    )


def _state_for(user_id, location_key, city):
    state = AlertState.query.filter_by(
        user_id=user_id,
        location_key=location_key,
    ).first()
    if state is None:
        state = AlertState(
            user_id=user_id,
            location_key=location_key,
            city=city,
            status="data_unavailable",
        )
        db.session.add(state)
    return state


def evaluate_user_reading(
    user_id,
    expected_city,
    reading,
    now=None,
    cooldown_seconds=None,
    max_age_seconds=None,
):
    """Persist one user's evaluated reading, state transition, event, and audit."""
    checked_at = _as_utc(now or datetime.now(timezone.utc))
    location_key = _normalized_city(expected_city)
    if not location_key:
        raise ValueError("expected_city is required")
    profile = db.session.get(UserProfile, user_id)
    subscribed = PushSubscription.query.filter_by(user_id=user_id).first() is not None
    if (
        profile is None
        or not profile.notifications_enabled
        or not subscribed
        or _normalized_city(profile.city) != location_key
    ):
        return {"status": "not_subscribed", "event_id": None}
    cooldown = (
        DEFAULT_COOLDOWN_SECONDS
        if cooldown_seconds is None
        else max(0, int(cooldown_seconds))
    )
    validated, invalid_reason = validate_live_reading(
        reading,
        expected_city,
        now=checked_at,
        max_age_seconds=max_age_seconds,
    )
    resolved_city = validated["city"] if validated else expected_city.strip()
    state = _state_for(user_id, location_key, resolved_city)

    if validated is None:
        state.status = "data_unavailable"
        state.city = resolved_city
        _audit(
            user_id,
            location_key,
            resolved_city,
            "data_unavailable",
            reason=invalid_reason,
        )
        db.session.commit()
        return {"status": "data_unavailable", "reason": invalid_reason, "event_id": None}

    band = validated["band"]
    state.status = "available"
    state.city = validated["city"]
    state.current_aqi = validated["aqi"]
    state.last_reading_timestamp = validated["timestamp_utc"]
    if state.last_reading_fingerprint == validated["fingerprint"]:
        _audit(user_id, location_key, state.city, "duplicate_suppressed", reading=validated, band=band)
        db.session.commit()
        return {"status": "duplicate_suppressed", "event_id": None}

    previous_category = state.current_category
    previous_index = None
    if previous_category:
        previous_index = next(i for i, item in enumerate(AQI_BANDS) if item[2] == previous_category)

    event_type = None
    if previous_index is None:
        if band["index"] >= 2:
            event_type = "condition"
    elif band["index"] > previous_index:
        event_type = "worsening"
    elif band["index"] < previous_index:
        event_type = "improvement"

    state.current_category = band["key"]
    state.last_reading_fingerprint = validated["fingerprint"]

    if event_type is None:
        _audit(user_id, location_key, state.city, "state_updated", reading=validated, band=band)
        db.session.commit()
        return {"status": "state_updated", "event_id": None}

    if event_type == "improvement" and not profile.notify_on_improvement:
        _audit(
            user_id,
            location_key,
            state.city,
            "improvement_suppressed",
            reason="user_preference",
            event_type=event_type,
            reading=validated,
            band=band,
        )
        db.session.commit()
        return {"status": "improvement_suppressed", "event_id": None}

    last_event_at = _stored_datetime_utc(state.last_event_at)
    if last_event_at and checked_at - last_event_at < timedelta(seconds=cooldown):
        _audit(
            user_id,
            location_key,
            state.city,
            "cooldown_suppressed",
            reason="cooldown_active",
            event_type=event_type,
            reading=validated,
            band=band,
        )
        db.session.commit()
        return {"status": "cooldown_suppressed", "event_id": None}

    message, priority = _event_message(
        event_type,
        band,
        validated["aqi"],
        profile.sensitivity_category,
    )
    event = AlertHistory(
        user_id=user_id,
        city=state.city,
        category=band["key"],
        aqi=validated["aqi"],
        message=message,
        event_type=event_type,
        previous_category=previous_category,
        priority=priority,
        location_key=location_key,
        reading_fingerprint=validated["fingerprint"],
        pm25=validated["pm25"],
        pm10=validated["pm10"],
        scale=validated["scale"],
        source=validated["source"],
        reading_timestamp=validated["timestamp_utc"],
    )
    db.session.add(event)
    _audit(
        user_id,
        location_key,
        state.city,
        "event_created",
        event_type=event_type,
        reading=validated,
        band=band,
    )
    state.last_event_at = checked_at
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        _audit(
            user_id,
            location_key,
            resolved_city,
            "duplicate_suppressed",
            reason="event_already_recorded",
            event_type=event_type,
            reading=validated,
            band=band,
        )
        db.session.commit()
        return {"status": "duplicate_suppressed", "event_id": None}
    return {"status": "event_created", "event_id": event.id, "event_type": event_type}


def _stored_datetime_utc(value):
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def evaluate_subscribed_users(
    now=None,
    cooldown_seconds=None,
    max_age_seconds=None,
    aqi_standard_confirmation=None,
    reading_provider=None,
):
    """Fetch strict live data once per subscribed city and persist user events."""
    confirmation = (
        aqi_standard_confirmation
        if aqi_standard_confirmation is not None
        else os.getenv("AIRWISE_ALERT_AQI_STANDARD", "")
    )
    if confirmation.strip().casefold() != "us_epa":
        raise RuntimeError(
            "Alert evaluation is disabled until AIRWISE_ALERT_AQI_STANDARD=us_epa "
            "is explicitly confirmed for the deployment country. This engine does "
            "not implement India's CPCB AQI."
        )
    configured_cooldown = cooldown_seconds
    if configured_cooldown is None:
        try:
            configured_cooldown = int(
                os.getenv("AIRWISE_ALERT_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS)
            )
        except ValueError as exc:
            raise RuntimeError("AIRWISE_ALERT_COOLDOWN_SECONDS must be an integer.") from exc
    if configured_cooldown < 0:
        raise ValueError("cooldown_seconds cannot be negative")
    get_reading = reading_provider or fetch_live_alert_reading
    subscribed_profiles = (
        db.session.query(
            UserProfile.user_id,
            UserProfile.city,
        )
        .join(PushSubscription, PushSubscription.user_id == UserProfile.user_id)
        .filter(
            UserProfile.city.isnot(None),
            UserProfile.city != "",
            UserProfile.notifications_enabled.is_(True),
        )
        .distinct()
        .all()
    )
    readings_by_city = {}
    results = []
    for user_id, city in subscribed_profiles:
        normalized_city = _normalized_city(city)
        if normalized_city not in readings_by_city:
            readings_by_city[normalized_city] = get_reading(city)
        results.append(
            {
                "user_id": user_id,
                "city": city,
                **evaluate_user_reading(
                    user_id,
                    city,
                    readings_by_city[normalized_city],
                    now=now,
                    cooldown_seconds=configured_cooldown,
                    max_age_seconds=max_age_seconds,
                ),
            }
        )
    return {
        "evaluated": len(results),
        "events_created": sum(result["status"] == "event_created" for result in results),
        "data_unavailable": sum(result["status"] == "data_unavailable" for result in results),
        "results": results,
    }

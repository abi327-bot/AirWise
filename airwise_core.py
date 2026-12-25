"""
airwise_core.py
Centralized backend coordinator for the AirWise project (Stage 6).

Single source of truth used by BOTH:
- Flask Web Application (app.py)
- Tkinter Desktop Application (airwise.py)

Responsibilities:
- Live data retrieval from Open-Meteo environmental monitors
- 24-Hour short-term forecast generation
- Dynamic activity recommendations & forward planning advisor
- Synchronized graph generation (historical trend & forecast curve)
- Shared persistent cache ensuring cross-interface synchronization
"""

import os
import json
import datetime
import math
import socket
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

# Safe import for requests with built-in standard library urllib fallback
try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False
    import urllib.request

# Safe import for Matplotlib
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    MATPLOTLIB_AVAILABLE = True
except ImportError:
    MATPLOTLIB_AVAILABLE = False

# ==========================================
# 1. DIRECTORIES & CONSTANTS
# ==========================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_FILE_PATH = os.path.join(DATA_DIR, "cached_aqi.json")
CACHE_TTL_SECONDS = int(os.getenv("AIRWISE_CACHE_TTL_SECONDS", "300"))
API_TIMEOUT_SECONDS = int(os.getenv("AIRWISE_API_TIMEOUT", "10"))

DEFAULT_CITY = os.getenv("AIRWISE_CITY", "New Delhi")
API_KEY = os.getenv("AIRWISE_API_KEY", "")

AQI_SCALE_NAME = "US EPA AQI Standard (0–500)"
API_PROVIDER_NAME = "Open-Meteo Global Environmental Monitors"
MODEL_AQI_STANDARD = "Model-based US EPA AQI (0–500)"
MODEL_AQI_SOURCE = "Open-Meteo Air Quality API (Model-based)"
CPCB_DISCLAIMER = (
    "Model-based US EPA AQI from Open-Meteo; not a CPCB station measurement."
)
POLLUTANT_UNITS = {
    "aqi": "US EPA AQI (0–500)",
    "pm25": "µg/m³",
    "pm10": "µg/m³",
}
DEFAULT_FRESHNESS_MAX_AGE_SECONDS = int(
    os.getenv("AIRWISE_MAX_AGE_SECONDS", str(90 * 60))
)

ACTIVITIES = [
    "Walking",
    "Running",
    "Cycling",
    "Gardening",
    "Travelling",
    "Outdoor games"
]

BASE_TREND_AQI = [95, 110, 130, 155, 145, 160]

CITY_COORDINATES = {
    "new delhi": (28.6139, 77.2090, "New Delhi, India"),
    "delhi": (28.6139, 77.2090, "New Delhi, India"),
    "mumbai": (19.0760, 72.8777, "Mumbai, India"),
    "bengaluru": (12.9716, 77.5946, "Bengaluru, India"),
    "kolkata": (22.5726, 88.3639, "Kolkata, India"),
    "london": (51.5074, -0.1278, "London, United Kingdom"),
    "new york": (40.7128, -74.0060, "New York, USA"),
    "tokyo": (35.6762, 139.6503, "Tokyo, Japan"),
    "paris": (48.8566, 2.3522, "Paris, France"),
    "sydney": (-33.8688, 151.2093, "Sydney, Australia"),
}

# ==========================================
# 2. CATEGORY CALCULATION (US EPA)
# ==========================================
def get_aqi_category(aqi_val):
    """Returns standardized US EPA air quality category and health descriptor."""
    if aqi_val <= 50:
        return "Good", "badge-favourable", "#2d5542", "Air quality is satisfactory with minimal exposure risk for general outdoor movement."
    elif aqi_val <= 100:
        return "Moderate", "badge-caution", "#8c6020", "Air quality is acceptable. Moderate particulate levels may affect highly sensitive individuals."
    elif aqi_val <= 150:
        return "Unhealthy for Sensitive Groups", "badge-warning", "#9e3939", "Members of sensitive groups may experience minor irritation. General public is less affected."
    elif aqi_val <= 200:
        return "Unhealthy", "badge-warning", "#9e3939", "Everyone may begin to experience health effects; high-intensity cardio outdoor should be reduced."
    elif aqi_val <= 300:
        return "Very Unhealthy", "badge-warning", "#7a2222", "Health alert: risk of respiratory effects is substantially increased for all groups."
    else:
        return "Hazardous", "badge-warning", "#5c1313", "Emergency health warning: avoid all strenuous outdoor activities."

# ==========================================
# 3. GEOCODING & API RETRIEVAL
# ==========================================
_GEOCODE_CACHE = {}

_COUNTRY_ALIASES = {
    "usa": "united states",
    "us": "united states",
    "u.s.": "united states",
    "u.s.a.": "united states",
    "uk": "united kingdom",
    "u.k.": "united kingdom",
    "uae": "united arab emirates",
}


_HTTP_SESSION_LOCAL = threading.local()


def _get_http_session():
    if not HAS_REQUESTS:
        return None
    session = getattr(_HTTP_SESSION_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _HTTP_SESSION_LOCAL.session = session
    return session


def _http_get_json(url, timeout=6, headers=None):
    """Fetches JSON over HTTP using a thread-local requests.Session if available, else urllib."""
    req_headers = {"User-Agent": "AirWise/1.0 (Environmental Dashboard)"}
    if headers:
        req_headers.update(headers)
    session = _get_http_session()
    if session is not None:
        r = session.get(url, timeout=timeout, headers=req_headers)
        r.raise_for_status()
        return r.json()
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _format_open_meteo_display(res, fallback_name=""):
    """Formats an Open-Meteo geocoding result into a clean display label."""
    name = res.get("name") or fallback_name
    admin1 = res.get("admin1")
    country = res.get("country")
    parts = [name]
    if admin1 and admin1.lower() != name.lower():
        parts.append(admin1)
    if country:
        parts.append(country)
    return ", ".join(parts)


def _pick_best_geocode_result(results, hint_tokens):
    """Picks the best matching geocoding result given optional state/country hints."""
    if not results:
        return None
    if not hint_tokens:
        return results[0]

    normalized_hints = [_COUNTRY_ALIASES.get(t, t) for t in hint_tokens]
    best_res = results[0]
    best_score = -1
    for res in results:
        haystack = " ".join(
            str(res.get(k, "")).lower()
            for k in ("name", "admin1", "admin2", "country", "country_code")
        )
        score = sum(1 for h in normalized_hints if h and h in haystack)
        if score > best_score:
            best_score = score
            best_res = res
    return best_res


def _query_open_meteo_geocode(query, count=5):
    url = (
        f"https://geocoding-api.open-meteo.com/v1/search?"
        f"name={urllib.parse.quote(query)}&count={count}&language=en&format=json"
    )
    data = _http_get_json(url, timeout=6)
    return data.get("results") or []


def _nominatim_geocode(query):
    """Fallback geocoder via OpenStreetMap Nominatim for addresses, postcodes, and localities."""
    url = (
        f"https://nominatim.openstreetmap.org/search?"
        f"q={urllib.parse.quote(query)}&format=json&limit=1&addressdetails=1"
    )
    results = _http_get_json(url, timeout=6)
    if results:
        res = results[0]
        lat = float(res["lat"])
        lon = float(res["lon"])
        addr = res.get("address", {})
        place = (
            addr.get("city")
            or addr.get("town")
            or addr.get("village")
            or addr.get("suburb")
            or res.get("name")
            or query.strip().title()
        )
        country = addr.get("country", "")
        display = f"{place}, {country}" if country else place
        return lat, lon, display
    return None


def geocode_location(city_name):
    """
    Finds (latitude, longitude, display_name, found) for any city, town, or locality.
    Handles comma-separated queries (e.g. 'New York, USA'), country aliases,
    and falls back to OpenStreetMap Nominatim if Open-Meteo returns no match.
    """
    raw = (city_name or "").strip()
    if not raw:
        lat, lon, display = CITY_COORDINATES["new delhi"]
        return lat, lon, display, True

    clean = raw.lower()
    if clean in _GEOCODE_CACHE:
        return _GEOCODE_CACHE[clean]

    if clean in CITY_COORDINATES:
        lat, lon, display = CITY_COORDINATES[clean]
        result = (lat, lon, display, True)
        _GEOCODE_CACHE[clean] = result
        return result

    parts = [p.strip() for p in raw.split(",") if p.strip()]
    primary = parts[0] if parts else raw
    hint_tokens = [p.lower() for p in parts[1:]]

    try:
        results = _query_open_meteo_geocode(raw, count=5)
        if not results and len(parts) > 1:
            results = _query_open_meteo_geocode(primary, count=8)

        if results:
            best = _pick_best_geocode_result(results, hint_tokens)
            lat = float(best["latitude"])
            lon = float(best["longitude"])
            display = _format_open_meteo_display(best, primary)
            result = (lat, lon, display, True)
            _GEOCODE_CACHE[clean] = result
            return result
    except Exception:
        pass

    try:
        nom = _nominatim_geocode(raw)
        if nom:
            lat, lon, display = nom
            result = (lat, lon, display, True)
            _GEOCODE_CACHE[clean] = result
            return result
    except Exception:
        pass

    return 28.6139, 77.2090, f"{raw.title()} (Location Not Found)", False


def geocode_city(city_name):
    """Backwards-compatible wrapper returning (lat, lon, display_name)."""
    lat, lon, display, _ = geocode_location(city_name)
    return lat, lon, display


def search_locations(query, limit=6):
    """Returns a list of matching location suggestions for autocomplete."""
    raw = (query or "").strip()
    if len(raw) < 2:
        return []
    try:
        results = _query_open_meteo_geocode(raw, count=limit)
        if not results and "," in raw:
            results = _query_open_meteo_geocode(raw.split(",")[0].strip(), count=limit)
        suggestions = []
        seen = set()
        for res in results:
            label = _format_open_meteo_display(res)
            if label not in seen:
                seen.add(label)
                suggestions.append({
                    "label": label,
                    "lat": res.get("latitude"),
                    "lon": res.get("longitude"),
                })
        return suggestions
    except Exception:
        return []

def compute_statistical_forecast(current_aqi):
    """
    Computes a beginner-friendly statistical forecast for upcoming hours
    based on established environmental diurnal curves.
    Used as an explainable fallback when live API forecast streams are offline.
    """
    now = datetime.datetime.now()
    time_steps = [
        {"hours_ahead": 3, "factor": 0.92, "label": "In 3 Hours"},
        {"hours_ahead": 6, "factor": 1.15, "label": "In 6 Hours (Eve Peak)"},
        {"hours_ahead": 9, "factor": 1.05, "label": "In 9 Hours (Night)"},
        {"hours_ahead": 12, "factor": 0.88, "label": "In 12 Hours (Early Morning)"},
        {"hours_ahead": 18, "factor": 0.95, "label": "In 18 Hours (Mid-Morning)"},
        {"hours_ahead": 24, "factor": 1.00, "label": "In 24 Hours (Same Time)"}
    ]

    points = []
    for step in time_steps:
        target_time = now + datetime.timedelta(hours=step["hours_ahead"])
        est_aqi = max(20, int(current_aqi * step["factor"]))
        cat, badge, _, _ = get_aqi_category(est_aqi)
        points.append({
            "step_label": step["label"],
            "time_str": target_time.strftime("%I:%M %p"),
            "aqi": est_aqi,
            "category": cat,
            "badge_class": badge,
            "hours_ahead": step["hours_ahead"]
        })

    return {
        "points": points,
        "source": "Statistical Diurnal Projection (Historical Pattern - Offline)",
        "is_forecast_live": False,
        "summary": "Projected using diurnal atmospheric variation: air is estimated to improve during early morning thermal dispersion, but peak during evening traffic commute."
    }

def extract_api_forecast(aq_data, current_aqi):
    """Extracts numerical forecast from Open-Meteo with statistical fallback."""
    try:
        hourly = aq_data.get("hourly", {})
        times = hourly.get("time", [])
        aqis = hourly.get("us_aqi", [])

        if not times or not aqis:
            return compute_statistical_forecast(current_aqi)

        current_time = aq_data.get("current", {}).get("time")
        if current_time:
            now_iso = current_time[:13] + ":00"
        else:
            now_iso = datetime.datetime.now().strftime("%Y-%m-%dT%H:00")

        start_idx = 0
        for i, t in enumerate(times):
            if t >= now_iso:
                start_idx = i
                break

        checkpoints = [3, 6, 9, 12, 18, 24]
        points = []

        for offset in checkpoints:
            idx = start_idx + offset
            if idx < len(times) and aqis[idx] is not None:
                val = int(aqis[idx])
                dt = datetime.datetime.fromisoformat(times[idx])
                cat, badge, _, _ = get_aqi_category(val)
                label = f"In {offset} Hours"
                if offset == 6:
                    label += " (Evening)"
                elif offset == 12:
                    label += " (Morning)"

                points.append({
                    "step_label": label,
                    "time_str": dt.strftime("%a %I:%M %p"),
                    "aqi": val,
                    "category": cat,
                    "badge_class": badge,
                    "hours_ahead": offset
                })

        if len(points) >= 4:
            min_point = min(points, key=lambda p: p["aqi"])
            max_point = max(points, key=lambda p: p["aqi"])

            trend_msg = (
                f"Air quality is forecast to reach a comparatively cleaner window of ~{min_point['aqi']} AQI ({min_point['time_str']}), "
                f"with higher pollution peaks expected around {max_point['time_str']} (~{max_point['aqi']} AQI)."
            )

            return {
                "points": points,
                "source": "Open-Meteo CAMS Atmospheric Chemistry Numerical Forecast",
                "is_forecast_live": True,
                "summary": trend_msg
            }
    except Exception as e:
        print(f"Forecast parsing note: {e}")

    return compute_statistical_forecast(current_aqi)

def fetch_live_aqi(city=None, force_refresh=False):
    """
    Retrieves live air quality, weather, and forecast from Open-Meteo.
    Includes caching and transparent provenance tracking.
    """
    target_city = city if city and city.strip() else DEFAULT_CITY
    cached = load_cache()
    if not force_refresh and _is_recent_cache_for_city(cached, target_city):
        cached["status_type"] = "cached"
        cached["status_label"] = "🟡 Cached / Recently Updated"
        cached["is_live"] = False
        return cached

    lat, lon, display_name, location_found = geocode_location(target_city)

    api_url = (
        f"https://air-quality-api.open-meteo.com/v1/air-quality?"
        f"latitude={lat}&longitude={lon}&current=us_aqi,pm10,pm2_5&hourly=us_aqi,pm2_5,pm10&forecast_days=2&timezone=auto"
    )
    weather_url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m&timezone=auto"
    )

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    try:
        aq_data = _http_get_json(api_url, timeout=10)
        w_data = _http_get_json(weather_url, timeout=10)

        current_aq = aq_data.get("current", {})
        current_w = w_data.get("current", {})

        raw_aqi = current_aq.get("us_aqi")
        raw_pm25 = current_aq.get("pm2_5")
        raw_pm10 = current_aq.get("pm10")
        raw_temp = current_w.get("temperature_2m")
        raw_hum = current_w.get("relative_humidity_2m")

        aqi_val = int(raw_aqi if raw_aqi is not None else 145)
        pm25_val = round(float(raw_pm25 if raw_pm25 is not None else 52.4), 1)
        pm10_val = round(float(raw_pm10 if raw_pm10 is not None else 94.0), 1)
        temp_val = round(float(raw_temp if raw_temp is not None else 26.5), 1)
        hum_val = round(float(raw_hum if raw_hum is not None else 54), 0)

        category, badge_class, color, desc = get_aqi_category(aqi_val)
        forecast_info = extract_api_forecast(aq_data, aqi_val)

        live_result = {
            "city": display_name,
            "raw_city_input": target_city,
            "aqi": aqi_val,
            "category": category,
            "category_badge": badge_class,
            "category_desc": desc,
            "pm25": pm25_val,
            "pm10": pm10_val,
            "temperature": temp_val,
            "humidity": int(hum_val),
            "timestamp": now_str,
            "scale": AQI_SCALE_NAME,
            "source": API_PROVIDER_NAME,
            "status_type": "live" if location_found else "sample",
            "status_label": "🟢 Live Data" if location_found else "⚠️ Location Not Found",
            "is_live": location_found,
            "error_message": None if location_found else f"Could not find '{target_city}'. Showing fallback coordinates.",
            "forecast": forecast_info
        }

        if location_found:
            save_cache(live_result)
        return live_result

    except Exception as err:
        print(f"[AirWise Core] Live API error: {err}")
        if _cache_matches_city(cached, target_city):
            cached["status_type"] = "cached"
            cached["status_label"] = "🟡 Cached / Offline"
            cached["is_live"] = False
            cached["error_message"] = f"Network unavailable ({err.__class__.__name__}). Displaying last recorded reading."
            if "forecast" not in cached:
                cached["forecast"] = compute_statistical_forecast(cached.get("aqi", 145))
            return cached

        # Fallback demonstration data
        category, badge_class, color, desc = get_aqi_category(145)
        stat_forecast = compute_statistical_forecast(145)
        return {
            "city": f"{target_city.title()} (Demonstration)",
            "raw_city_input": target_city,
            "aqi": 145,
            "category": category,
            "category_badge": badge_class,
            "category_desc": desc,
            "pm25": 52.4,
            "pm10": 94.0,
            "temperature": 26.5,
            "humidity": 55,
            "timestamp": now_str,
            "scale": AQI_SCALE_NAME,
            "source": f"{API_PROVIDER_NAME} (Demonstration)",
            "status_type": "sample",
            "status_label": "⚪ Demonstration Data",
            "is_live": False,
            "error_message": "Network connection unavailable. Showing sample demonstration data for school presentation.",
            "forecast": stat_forecast
        }


def fetch_live_alert_reading(city):
    """Fetch an alert-safe reading without cache, demo, or guessed-location fallbacks."""
    requested_city = city.strip() if isinstance(city, str) else ""
    unavailable = {
        "status": "data_unavailable",
        "requested_city": requested_city,
        "reason": "live_reading_unavailable",
    }
    if not requested_city:
        unavailable["reason"] = "location_not_selected"
        return unavailable

    try:
        candidates = _query_open_meteo_geocode(requested_city, count=100)
    except (TimeoutError, socket.timeout) as exc:
        unavailable["reason"] = "api_timeout"
        return unavailable
    except Exception as exc:
        if HAS_REQUESTS and isinstance(exc, requests.exceptions.Timeout):
            unavailable["reason"] = "api_timeout"
        else:
            unavailable["reason"] = "location_lookup_failed"
        return unavailable

    normalized_query = " ".join(requested_city.casefold().split())
    exact_matches = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        name = " ".join(str(candidate.get("name", "")).casefold().split())
        display = " ".join(
            _format_open_meteo_display(candidate).casefold().split()
        )
        if normalized_query in (name, display):
            exact_matches.append(candidate)

    if len(exact_matches) != 1:
        unavailable["reason"] = "location_uncertain"
        return unavailable

    selected = exact_matches[0]
    try:
        latitude = float(selected["latitude"])
        longitude = float(selected["longitude"])
    except (KeyError, TypeError, ValueError):
        unavailable["reason"] = "location_coordinates_unavailable"
        return unavailable
    resolved_city = _format_open_meteo_display(selected)
    return _fetch_and_validate_aq_at_coords(
        requested_city, resolved_city, latitude, longitude
    )


def _fetch_and_validate_aq_at_coords(
    requested_city, resolved_city, latitude, longitude
):
    """Fetches and strictly validates live Open-Meteo AQI/PM2.5/PM10 at known coordinates."""
    unavailable = {
        "status": "data_unavailable",
        "requested_city": requested_city,
        "reason": "live_reading_unavailable",
    }
    if not (
        math.isfinite(latitude)
        and math.isfinite(longitude)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    ):
        unavailable["reason"] = "location_coordinates_invalid"
        return unavailable

    query = urllib.parse.urlencode(
        {
            "latitude": latitude,
            "longitude": longitude,
            "current": "us_aqi,pm2_5,pm10",
            "timezone": "UTC",
        }
    )
    try:
        payload = _http_get_json(
            f"https://air-quality-api.open-meteo.com/v1/air-quality?{query}",
            timeout=API_TIMEOUT_SECONDS,
        )
    except (TimeoutError, socket.timeout):
        unavailable["reason"] = "api_timeout"
        return unavailable
    except Exception as exc:
        if HAS_REQUESTS and isinstance(exc, requests.exceptions.Timeout):
            unavailable["reason"] = "api_timeout"
        else:
            unavailable["reason"] = "live_reading_unavailable"
        return unavailable

    if not isinstance(payload, dict):
        unavailable["reason"] = "required_readings_missing"
        return unavailable
    current = payload.get("current")
    if not isinstance(current, dict):
        unavailable["reason"] = "required_readings_missing"
        return unavailable

    try:
        observed_latitude = float(payload["latitude"])
        observed_longitude = float(payload["longitude"])
    except (KeyError, TypeError, ValueError):
        unavailable["reason"] = "reading_location_unavailable"
        return unavailable
    if not (
        math.isfinite(observed_latitude)
        and math.isfinite(observed_longitude)
        and -90 <= observed_latitude <= 90
        and -180 <= observed_longitude <= 180
    ):
        unavailable["reason"] = "reading_location_invalid"
        return unavailable

    distance_km = _haversine_distance_km(
        latitude,
        longitude,
        observed_latitude,
        observed_longitude,
    )
    if distance_km > 25:
        unavailable["reason"] = "reading_location_mismatch"
        return unavailable

    try:
        timestamp = datetime.datetime.fromisoformat(
            str(current["time"]).replace("Z", "+00:00")
        )
    except (KeyError, TypeError, ValueError):
        unavailable["reason"] = "reading_timestamp_unavailable"
        return unavailable
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)

    try:
        aqi = _finite_number(current["us_aqi"])
        pm25 = _finite_number(current["pm2_5"])
        pm10 = _finite_number(current["pm10"])
    except (KeyError, TypeError, ValueError):
        unavailable["reason"] = "required_readings_missing"
        return unavailable
    if aqi is None or not aqi.is_integer() or not 0 <= aqi <= 500:
        unavailable["reason"] = "aqi_invalid"
        return unavailable
    if pm25 is None or pm25 < 0 or pm10 is None or pm10 < 0:
        unavailable["reason"] = "pollutant_readings_invalid"
        return unavailable

    return {
        "status": "available",
        "requested_city": requested_city,
        "city": resolved_city,
        "raw_city_input": requested_city,
        "location_confirmed": True,
        "latitude": observed_latitude,
        "longitude": observed_longitude,
        "aqi": int(aqi),
        "pm25": pm25,
        "pm10": pm10,
        "timestamp": timestamp.astimezone(datetime.timezone.utc).isoformat(),
        "scale": AQI_SCALE_NAME,
        "source": "Open-Meteo Air Quality API",
        "is_live": True,
    }


_UNAVAILABLE_REASON_MESSAGES = {
    "location_not_selected": "Please enter a city or location name.",
    "location_uncertain": "Could not match that location unambiguously. Please enter a more specific city name.",
    "location_lookup_failed": "Location lookup service failed. Please try again shortly.",
    "location_coordinates_unavailable": "Location coordinates are unavailable.",
    "location_coordinates_invalid": "Location coordinates are invalid.",
    "api_timeout": "Air-quality service timed out. Please try again.",
    "live_reading_unavailable": "Live air-quality service is temporarily unavailable.",
    "required_readings_missing": "Upstream air-quality response is missing required pollutant readings.",
    "reading_location_unavailable": "Upstream reading did not include coordinates.",
    "reading_location_invalid": "Upstream reading coordinates were invalid.",
    "reading_location_mismatch": "Upstream reading coordinates did not match the requested location.",
    "reading_timestamp_unavailable": "Upstream reading did not include a valid timestamp.",
    "aqi_invalid": "Upstream AQI value was outside the valid 0–500 range.",
    "pollutant_readings_invalid": "Upstream PM2.5 or PM10 values were invalid.",
}


def fetch_validated_air_quality(
    city=None,
    max_age_seconds=DEFAULT_FRESHNESS_MAX_AGE_SECONDS,
    now=None,
    sensitivity_category=None,
):
    """
    Validated air-quality service shared by the web API and cloud monitoring.
    Never substitutes cached or demonstration readings when live data is unavailable.
    Clearly labels Open-Meteo US AQI as model-based (not CPCB station data).
    """
    target_city = city.strip() if isinstance(city, str) and city.strip() else DEFAULT_CITY
    lat, lon, display_name, location_found = geocode_location(target_city)
    if not location_found:
        reading = {
            "status": "data_unavailable",
            "requested_city": target_city,
            "reason": "location_uncertain",
        }
    else:
        w_url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m&timezone=auto"
        )
        fc_url = (
            f"https://air-quality-api.open-meteo.com/v1/air-quality?"
            f"latitude={lat}&longitude={lon}&hourly=us_aqi&forecast_days=2&timezone=auto"
        )

        def _safe_get(url):
            try:
                return _http_get_json(url, timeout=6)
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=3) as pool:
            aq_future = pool.submit(
                _fetch_and_validate_aq_at_coords, target_city, display_name, lat, lon
            )
            w_future = pool.submit(_safe_get, w_url)
            fc_future = pool.submit(_safe_get, fc_url)
            reading = aq_future.result()
            w_data = w_future.result()
            fc_data = fc_future.result()

    if reading.get("status") != "available":
        reason = reading.get("reason", "live_reading_unavailable")
        return {
            "status": "unavailable",
            "reason": reason,
            "error": _UNAVAILABLE_REASON_MESSAGES.get(
                reason, "Air-quality data is currently unavailable."
            ),
            "requested_city": target_city,
            "location": target_city,
            "aqi": None,
            "pm25": None,
            "pm10": None,
            "temperature": None,
            "humidity": None,
            "units": dict(POLLUTANT_UNITS),
            "timestamp": None,
            "aqi_standard": MODEL_AQI_STANDARD,
            "scale": AQI_SCALE_NAME,
            "source": MODEL_AQI_SOURCE,
            "is_model_based": True,
            "cpcb_disclaimer": CPCB_DISCLAIMER,
            "freshness_status": "unavailable",
            "age_seconds": None,
            "is_live": False,
        }

    checked_at = now or datetime.datetime.now(datetime.timezone.utc)
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=datetime.timezone.utc)
    observed_at = datetime.datetime.fromisoformat(reading["timestamp"])
    age_seconds = max(0, int((checked_at - observed_at).total_seconds()))
    is_stale = age_seconds > max_age_seconds
    freshness_status = "stale" if is_stale else "fresh"

    aqi_val = reading["aqi"]
    pm25_val = reading["pm25"]
    pm10_val = reading["pm10"]
    category, badge_class, _, desc = get_aqi_category(aqi_val)

    temp_val = None
    hum_val = None
    if isinstance(w_data, dict):
        current_w = w_data.get("current", {})
        if current_w.get("temperature_2m") is not None:
            temp_val = round(float(current_w["temperature_2m"]), 1)
        if current_w.get("relative_humidity_2m") is not None:
            hum_val = int(round(float(current_w["relative_humidity_2m"]), 0))

    forecast_info = (
        extract_api_forecast(fc_data, aqi_val)
        if isinstance(fc_data, dict)
        else compute_statistical_forecast(aqi_val)
    )

    return {
        "status": "stale" if is_stale else "available",
        "reason": "reading_stale" if is_stale else None,
        "error": (
            f"Observation is {age_seconds // 60} minutes old and may be stale."
            if is_stale
            else None
        ),
        "requested_city": reading["requested_city"],
        "location": reading["city"],
        "city": reading["city"],
        "latitude": reading["latitude"],
        "longitude": reading["longitude"],
        "aqi": aqi_val,
        "pm25": pm25_val,
        "pm10": pm10_val,
        "temperature": temp_val,
        "humidity": hum_val,
        "units": dict(POLLUTANT_UNITS),
        "category": category,
        "category_badge": badge_class,
        "category_desc": desc,
        "timestamp": reading["timestamp"],
        "aqi_standard": MODEL_AQI_STANDARD,
        "scale": AQI_SCALE_NAME,
        "source": MODEL_AQI_SOURCE,
        "is_model_based": True,
        "cpcb_disclaimer": CPCB_DISCLAIMER,
        "freshness_status": freshness_status,
        "age_seconds": age_seconds,
        "is_live": not is_stale,
        "sensitivity_category": sensitivity_category or "",
        "forecast": forecast_info,
        "current_recommendations": calculate_recommendations(
            aqi_val, pm25_val, sensitivity_category=sensitivity_category
        ),
    }


def _finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _haversine_distance_km(lat1, lon1, lat2, lon2):
    radius_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * radius_km * math.asin(min(1.0, math.sqrt(value)))


def save_cache(data):
    """Saves verified data to disk."""
    try:
        os.makedirs(os.path.dirname(CACHE_FILE_PATH), exist_ok=True)
        with open(CACHE_FILE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"Cache write note: {e}")


def _cache_matches_city(data, city):
    """Checks whether a saved reading belongs to the requested city."""
    cached_city = data.get("raw_city_input") if isinstance(data, dict) else None
    return bool(
        cached_city
        and str(cached_city).strip().casefold() == str(city).strip().casefold()
    )


def _is_recent_cache_for_city(data, city):
    """Checks whether the requested city's saved reading is still fresh."""
    if not _cache_matches_city(data, city):
        return False

    try:
        cached_at = datetime.datetime.strptime(data["timestamp"], "%Y-%m-%d %H:%M")
    except (KeyError, TypeError, ValueError):
        return False

    age = datetime.datetime.now() - cached_at
    return datetime.timedelta(0) <= age <= datetime.timedelta(seconds=CACHE_TTL_SECONDS)


def load_cache():
    """Reads verified data from disk."""
    try:
        if os.path.exists(CACHE_FILE_PATH):
            with open(CACHE_FILE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"Cache read note: {e}")
    return None

# ==========================================
# 4. RECOMMENDATION & ADVISOR CALCULATORS
# ==========================================
_SENSITIVITY_PROFILES = {
    "asthma_respiratory": {
        "buffer": 30,
        "note": "Personalised for asthma / respiratory sensitivity: favour lower exertion and cleaner indoor air when particulates rise.",
    },
    "heart_condition": {
        "buffer": 25,
        "note": "Personalised for heart condition: pace outdoor exertion and avoid traffic-heavy corridors.",
    },
    "older_adult": {
        "buffer": 25,
        "note": "Personalised for older adult: favour gentle pacing and indoor breaks during elevated particulates.",
    },
    "child": {
        "buffer": 25,
        "note": "Personalised for child: favour shorter active play sessions and cleaner diurnal windows.",
    },
}


def calculate_recommendations(aqi, pm25=50.0, sensitivity_category=None):
    """Dynamically generates current recommendations for all 6 activities."""
    profile = _SENSITIVITY_PROFILES.get(sensitivity_category or "")
    effective_aqi = aqi + (profile["buffer"] if profile else 0)
    recs = []

    # Walking
    if effective_aqi <= 50:
        w_suit, w_badge = "More favourable conditions", "badge-favourable"
        w_adv = "Good conditions for walking. Stay hydrated and enjoy cleaner outdoor air."
        w_why = "Low particulate pollution allows comfortable breathing during light aerobic walking."
    elif effective_aqi <= 100:
        w_suit, w_badge = "Use caution", "badge-caution"
        w_adv = "Moderate walk lengths are suitable. Sensitive individuals should avoid dusty roads."
        w_why = "Particulate levels are acceptable for most, though prolonged walking near traffic accumulates exposure."
    elif effective_aqi <= 150:
        w_suit, w_badge = "Use caution", "badge-caution"
        w_adv = "Limit walk duration. Walk along shaded parks away from vehicle exhaust."
        w_why = "Elevated PM2.5 can cause minor throat or eye irritation during sustained outdoor walks."
    else:
        w_suit, w_badge = "Consider reducing outdoor activity", "badge-warning"
        w_adv = "Keep outdoor walking brief, wear an anti-pollution mask, or take brisk walks indoors."
        w_why = "High ambient pollution enters the lungs even at moderate walking respiration rates."

    recs.append({"name": "Walking", "icon": "🚶", "suitability": w_suit, "badge_class": w_badge, "advice": w_adv, "reason": w_why})

    # Running
    if effective_aqi <= 50:
        r_suit, r_badge = "More favourable conditions", "badge-favourable"
        r_adv = "Suitable conditions for outdoor jogging. Choose morning hours to avoid heat."
        r_why = "Clean air minimizes pulmonary stress during deep aerobic breathing."
    elif effective_aqi <= 100:
        r_suit, r_badge = "Use caution", "badge-caution"
        r_adv = "Keep running sessions to moderate duration. Avoid heavy sprinting along major arterial roads."
        r_why = "High inhalation rates during running pull fine particles deeper into the bronchioles."
    else:
        r_suit, r_badge = "Consider reducing or postponing outdoor activity", "badge-warning"
        r_adv = "Shorten run duration, lower intensity, or switch to an indoor treadmill workout."
        r_why = "Vigorous aerobic running forces mouth-breathing, multiplying particulate intake into unshielded airways."

    recs.append({"name": "Running", "icon": "🏃", "suitability": r_suit, "badge_class": r_badge, "advice": r_adv, "reason": r_why})

    # Cycling
    if effective_aqi <= 50:
        c_suit, c_badge = "More favourable conditions", "badge-favourable"
        c_adv = "Pleasant cycling conditions. Greener, low-traffic bike routes remain preferable."
        c_why = "Minimal background emissions lower health risks during extended bike rides."
    elif effective_aqi <= 100:
        c_suit, c_badge = "Use caution", "badge-caution"
        c_adv = "Choose routes away from heavy diesel corridors. Avoid steep uphill sprints."
        c_why = "Cyclists breathe rapidly in close proximity to exhaust gases."
    else:
        c_suit, c_badge = "Consider reducing or postponing outdoor activity", "badge-warning"
        c_adv = "Postpone long commutes or wear a certified particulate mask along congested avenues."
        c_why = "Combined physical exertion and immediate vehicular emissions significantly increase exposure."

    recs.append({"name": "Cycling", "icon": "🚴", "suitability": c_suit, "badge_class": c_badge, "advice": c_adv, "reason": c_why})

    # Gardening
    if effective_aqi <= 100:
        g_suit, g_badge = "More favourable conditions", "badge-favourable"
        g_adv = "Safe for general gardening. Water soil lightly beforehand to suppress dry ground dust."
        g_why = "Light manual exertion keeps breathing rates steady and modest."
    elif effective_aqi <= 150:
        g_suit, g_badge = "Use caution", "badge-caution"
        g_adv = "Take routine indoor breaks. Avoid working outdoors during windy afternoon hours."
        g_why = "Spending multiple hours in moderate particulate air gradually accumulates cumulative inhalation."
    else:
        g_suit, g_badge = "Consider reducing or postponing outdoor activity", "badge-warning"
        g_adv = "Postpone non-urgent yard work or wear garden masks when handling compost."
        g_why = "Unhealthy background air combined with agitated garden soil dust strains the respiratory tract."

    recs.append({"name": "Gardening", "icon": "🌱", "suitability": g_suit, "badge_class": g_badge, "advice": g_adv, "reason": g_why})

    # Travelling
    if effective_aqi <= 150:
        t_suit, t_badge = "More favourable conditions", "badge-favourable"
        t_adv = "Safe for daily commuting. Keep vehicle windows rolled up and use cabin air recirculation."
        t_why = "Enclosed cabins act as a protective barrier against direct outdoor pollution exposure."
    else:
        t_suit, t_badge = "Use caution", "badge-caution"
        t_adv = "Ensure vehicle cabin filters are clean. Avoid walking on open transit platforms for long intervals."
        t_why = "Heavily polluted air penetrates poorly sealed vehicles during long stop-and-go traffic jams."

    recs.append({"name": "Travelling", "icon": "🚗", "suitability": t_suit, "badge_class": t_badge, "advice": t_adv, "reason": t_why})

    # Outdoor games
    if effective_aqi <= 50:
        s_suit, s_badge = "More favourable conditions", "badge-favourable"
        s_adv = "Great conditions for team sports. Keep standard hydration breaks."
        s_why = "Low particulate levels support sustained competitive athletic exertion."
    elif effective_aqi <= 100:
        s_suit, s_badge = "Use caution", "badge-caution"
        s_adv = "Rotate players periodically and encourage short rest intervals between match quarters."
        s_why = "Prolonged match play elevates cumulative breath volume across several hours."
    else:
        s_suit, s_badge = "Consider reducing or postponing outdoor activity", "badge-warning"
        s_adv = "Shorten match durations, substitute frequently, or move practice to an indoor sports hall."
        s_why = "Sustained sprinting and deep mouth-breathing substantially multiply fine particle intake."

    recs.append({"name": "Outdoor games", "icon": "⚽", "suitability": s_suit, "badge_class": s_badge, "advice": s_adv, "reason": s_why})

    if profile:
        for item in recs:
            item["reason"] = f"{item['reason']} {profile['note']}"

    return recs

def _window_status_for_aqi(aqi_est):
    if aqi_est <= 50:
        return "Comparatively More Favourable", "badge-favourable"
    if aqi_est <= 100:
        return "Use Caution", "badge-caution"
    return "Consider Reducing Outdoor Exposure", "badge-warning"


def get_time_windows(current_aqi=145, forecast_info=None):
    """Computes comparative diurnal time windows, using live forecast checkpoints when available."""
    by_offset = {}
    if isinstance(forecast_info, dict) and forecast_info.get("is_forecast_live"):
        for pt in forecast_info.get("points", []):
            if "hours_ahead" in pt and pt.get("aqi") is not None:
                by_offset[pt["hours_ahead"]] = int(pt["aqi"])

    morning_aqi = by_offset.get(12, max(30, int(current_aqi * 0.85)))
    midday_aqi = by_offset.get(18, int(current_aqi * 0.95))
    evening_aqi = by_offset.get(6, int(current_aqi * 1.15))
    night_aqi = by_offset.get(9, int(current_aqi))

    m_stat, m_badge = _window_status_for_aqi(morning_aqi)
    d_stat, d_badge = _window_status_for_aqi(midday_aqi)
    e_stat, e_badge = _window_status_for_aqi(evening_aqi)
    n_stat, n_badge = _window_status_for_aqi(night_aqi)

    return [
        {
            "time": "Early Morning (6:00 AM – 8:00 AM)",
            "status": m_stat,
            "badge_class": m_badge,
            "aqi_estimate": f"~{morning_aqi} AQI",
            "details": "Traffic density is low. While overnight inversion remains, vehicular emissions are minimal, offering a comparatively better window for light movement."
        },
        {
            "time": "Midday & Afternoon (11:00 AM – 3:30 PM)",
            "status": d_stat,
            "badge_class": d_badge,
            "aqi_estimate": f"~{midday_aqi} AQI",
            "details": "Solar convection disperses ground-level particles, but photochemical ozone rises in direct sunlight. Keep exposure moderate."
        },
        {
            "time": "Evening Peak Hours (5:30 PM – 8:30 PM)",
            "status": e_stat,
            "badge_class": e_badge,
            "aqi_estimate": f"~{evening_aqi} AQI",
            "details": "Heavy evening rush hour combines with cooling surface air, trapping exhaust emissions near breathing height. Often the least favourable window."
        },
        {
            "time": "Night Hours (9:00 PM – 10:30 PM)",
            "status": n_stat,
            "badge_class": n_badge,
            "aqi_estimate": f"~{night_aqi} AQI",
            "details": "Traffic subsides, but cooling temperatures keep fine particles suspended. Light walking is possible; heavy cardio is not advised."
        }
    ]

def calculate_future_activity_advisor(forecast_info, current_aqi):
    """
    Analyses upcoming forecast points across the next 24 hours to recommend
    comparatively better upcoming time windows for all 6 activities.
    """
    points = forecast_info.get("points", [])
    if not points:
        points = compute_statistical_forecast(current_aqi)["points"]

    best_point = min(points, key=lambda p: p["aqi"])
    worst_point = max(points, key=lambda p: p["aqi"])

    activity_profiles = [
        {
            "name": "Walking",
            "icon": "🚶",
            "recommended_window": f"{best_point['step_label']} ({best_point['time_str']})",
            "expected_aqi": f"~{best_point['aqi']} AQI ({best_point['category']})",
            "why": "Lower forecast particulate levels and modest walking exertion minimize lung inhalation stress.",
            "precautions": "Keep walk routes away from vehicle-dense lanes. Sensitive individuals should pace duration."
        },
        {
            "name": "Running",
            "icon": "🏃",
            "recommended_window": f"{best_point['step_label']} ({best_point['time_str']})",
            "expected_aqi": f"~{best_point['aqi']} AQI ({best_point['category']})",
            "why": f"Air is predicted to be comparatively cleanest ({best_point['aqi']} vs peak {worst_point['aqi']} AQI), reducing heavy mouth-breathing particulate intake.",
            "precautions": "Avoid running during the predicted evening peak. Consider indoor cardio if asthma-prone."
        },
        {
            "name": "Cycling",
            "icon": "🚴",
            "recommended_window": f"{best_point['step_label']} ({best_point['time_str']})",
            "expected_aqi": f"~{best_point['aqi']} AQI ({best_point['category']})",
            "why": "Atmospheric dispersion is forecast to be higher, reducing roadside toxic particulate pockets.",
            "precautions": "Stick to dedicated park cycle lanes; avoid main traffic corridors during rush hours."
        },
        {
            "name": "Gardening",
            "icon": "🌱",
            "recommended_window": f"{best_point['step_label']} ({best_point['time_str']})",
            "expected_aqi": f"~{best_point['aqi']} AQI ({best_point['category']})",
            "why": "Moderate, steady breathing during gardening is best paired with the lowest predicted ambient PM2.5.",
            "precautions": "Dampen soil lightly before working; take periodic indoor breaks."
        },
        {
            "name": "Travelling",
            "icon": "🚗",
            "recommended_window": "Off-Peak Commute Hours (Mid-Morning / Early Afternoon)",
            "expected_aqi": f"Variable (~{best_point['aqi']}–{worst_point['aqi']} AQI)",
            "why": "Free-flowing traffic prevents stationary exhaust accumulation in transit corridors.",
            "precautions": "Keep windows closed on highways and operate ventilation in recirculation mode."
        },
        {
            "name": "Outdoor games",
            "icon": "⚽",
            "recommended_window": f"{best_point['step_label']} ({best_point['time_str']})",
            "expected_aqi": f"~{best_point['aqi']} AQI ({best_point['category']})",
            "why": "Team sports involve sustained aerobic sprints; scheduling matches during the cleanest forecast dip limits cumulative particle absorption.",
            "precautions": "Rotate players regularly to provide rest breaks; do not play outdoor matches if AQI exceeds 150."
        }
    ]

    advisor_cards = []
    for prof in activity_profiles:
        advisor_cards.append({
            "name": prof["name"],
            "icon": prof["icon"],
            "window": prof["recommended_window"],
            "expected_conditions": prof["expected_aqi"],
            "why": prof["why"],
            "precautions": prof["precautions"]
        })

    return advisor_cards

# ==========================================
# 5. GRAPH GENERATION (MATPLOTLIB)
# ==========================================
def _fetch_7day_trend(city_name, live_aqi):
    """Fetches daily average US AQI for the past 6 days from Open-Meteo, falling back to BASE_TREND_AQI."""
    try:
        lat, lon, _, found = geocode_location(city_name)
        if not found:
            return BASE_TREND_AQI, False
        url = (
            f"https://air-quality-api.open-meteo.com/v1/air-quality?"
            f"latitude={lat}&longitude={lon}&hourly=us_aqi&past_days=6&forecast_days=1&timezone=auto"
        )
        payload = _http_get_json(url, timeout=6)
        hourly = payload.get("hourly", {})
        times = hourly.get("time", [])
        aqis = hourly.get("us_aqi", [])
        if not times or not aqis:
            return BASE_TREND_AQI, False

        today = datetime.date.today()
        buckets = {}
        for t_str, val in zip(times, aqis):
            if val is None or not isinstance(t_str, str) or len(t_str) < 10:
                continue
            buckets.setdefault(t_str[:10], []).append(float(val))

        prior_values = []
        for offset in range(6, 0, -1):
            day_key = (today - datetime.timedelta(days=offset)).isoformat()
            day_vals = buckets.get(day_key)
            if not day_vals:
                return BASE_TREND_AQI, False
            prior_values.append(int(round(sum(day_vals) / len(day_vals))))
        return prior_values, True
    except Exception:
        return BASE_TREND_AQI, False


def generate_aqi_trend_graph(
    output_path=None,
    live_aqi=145,
    historical_values=None,
    is_historical_live=False,
):
    """Generates 7-day AQI trend line graph ending with today's live observation."""
    if not MATPLOTLIB_AVAILABLE:
        return None

    if output_path is None:
        output_path = os.path.join(STATIC_DIR, "aqi_trend.png")

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    today = datetime.date.today()
    days = [
        (today - datetime.timedelta(days=offset)).strftime("%b %d")
        for offset in range(6, 0, -1)
    ] + ["Today"]
    prior = list(historical_values) if historical_values and len(historical_values) == 6 else BASE_TREND_AQI
    values = prior + [live_aqi]

    fig, ax = plt.subplots(figsize=(6.2, 2.7), dpi=120)

    # Clean nature-tech styling
    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#fafcfa")

    # Historical measured line
    ax.plot(days[:-1], values[:-1], color="#5a7d6c", marker="o", linewidth=2.4, markersize=5, label="Measured Records")
    # Today's live reading marker
    ax.plot(days[-2:], values[-2:], color="#be753d", marker="o", linewidth=2.6, markersize=6.5, label="Today (Live)")

    for i, (day, val) in enumerate(zip(days, values)):
        txt_color = "#994719" if i == len(days) - 1 else "#233e33"
        ax.annotate(
            f"{val}", (day, val),
            textcoords="offset points", xytext=(0, 8),
            ha="center", fontsize=8.5, fontweight="bold", color=txt_color
        )

    # Reference threshold lines for context
    ax.axhline(50, color="#7ca38f", linestyle=":", alpha=0.45, linewidth=1, label="Good (50)")
    ax.axhline(100, color="#be753d", linestyle=":", alpha=0.45, linewidth=1, label="Moderate (100)")

    trend_title = (
        "7-Day Air Quality Index (Open-Meteo Model History)"
        if is_historical_live
        else "7-Day Air Quality Index (Sample Prior Days + Live Today)"
    )
    ax.set_title(trend_title, fontsize=11, fontweight="bold", color="#1d362b", pad=12)
    ax.set_xlabel("Observation Day", fontsize=8.5, color="#5e7067", labelpad=6)
    ax.set_ylabel("AQI Level (US EPA)", fontsize=8.5, color="#5e7067", labelpad=6)
    
    y_max = max(values) + 35
    y_min = max(0, min(values) - 25)
    ax.set_ylim(y_min, y_max)

    ax.grid(axis="y", linestyle="--", alpha=0.5, color="#e4ece6")
    ax.legend(loc="upper left", frameon=True, facecolor="#ffffff", edgecolor="#e2ebe4", fontsize=7.5)

    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#dce6df")
    ax.spines["bottom"].set_color("#dce6df")

    fig.tight_layout()
    fig.savefig(output_path, dpi=120, bbox_inches="tight")
    plt.close(fig)

    return output_path

def generate_aqi_forecast_graph(output_path=None, forecast_points=None):
    """Generates a 24-hour short-term forecast curve using Matplotlib."""
    if not MATPLOTLIB_AVAILABLE or not forecast_points:
        return None

    if output_path is None:
        output_path = os.path.join(STATIC_DIR, "aqi_forecast.png")

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    labels = [p["step_label"].split("(")[0].strip() for p in forecast_points]
    values = [p["aqi"] for p in forecast_points]

    fig, ax = plt.subplots(figsize=(6.2, 2.7), dpi=120)

    fig.patch.set_facecolor("#ffffff")
    ax.set_facecolor("#fafcfa")

    # Forecast predictive dashed curve
    ax.plot(
        labels, values,
        color="#2d5e46", marker="s", linestyle="--",
        linewidth=2.4, markersize=5.5, label="24h Projected AQI (Forecast)"
    )

    for lbl, val in zip(labels, values):
        ax.annotate(
            f"~{val}", (lbl, val),
            textcoords="offset points", xytext=(0, 8),
            ha="center", fontsize=8.5, fontweight="bold", color="#1d362b"
        )

    # Reference threshold lines for context
    ax.axhline(100, color="#be753d", linestyle=":", alpha=0.45, linewidth=1, label="Moderate Threshold (100)")

    ax.set_title("24-Hour Predictive AQI Forecast (Atmospheric Model Estimates)", fontsize=11, fontweight="bold", color="#1d362b", pad=12)
    ax.set_xlabel("Upcoming Time Window", fontsize=8.5, color="#5e7067", labelpad=6)
    ax.set_ylabel("Estimated AQI (US EPA)", fontsize=8.5, color="#5e7067", labelpad=6)

    y_max = max(values) + 35
    y_min = max(0, min(values) - 25)
    ax.set_ylim(y_min, y_max)

    ax.grid(axis="y", linestyle="--", alpha=0.5, color="#e4ece6")
    ax.legend(loc="upper right", frameon=True, facecolor="#ffffff", edgecolor="#e2ebe4", fontsize=7.5)

    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#dce6df")
    ax.spines["bottom"].set_color("#dce6df")

    fig.tight_layout()
    fig.savefig(output_path, dpi=120, bbox_inches="tight")
    plt.close(fig)

    return output_path

# ==========================================
# 6. MASTER UNIFIED STATE COORDINATOR (STAGE 6)
# ==========================================
def get_airwise_state(city=None, force_refresh=False, sensitivity_category=None):
    """
    MASTER UNIFIED STATE COORDINATOR (Stage 6).
    The single point of contact for BOTH the website (app.py)
    and the desktop application (airwise.py).

    Guarantees that both interfaces always display 100% synchronized:
    - Current AQI, PM2.5, PM10, Temp, Humidity
    - US EPA Categories & provenance status
    - 24-hour Forecast checkpoints & summary
    - 6 Live Activity Guidance cards
    - 6 Future Activity Planning Advisor cards
    - 4 Diurnal Outdoor Time Windows
    - 7-Day Trend and 24-Hour Forecast graphs
    """
    # If no city requested, check previously active city in cache
    target_city = city
    if not target_city:
        cached = load_cache()
        if cached and "raw_city_input" in cached:
            target_city = cached["raw_city_input"]
        else:
            target_city = DEFAULT_CITY

    # Retrieve live/cached reading
    data = fetch_live_aqi(target_city, force_refresh=force_refresh)

    # Calculate synchronized activity guidance
    current_recs = calculate_recommendations(
        data["aqi"], data["pm25"], sensitivity_category=sensitivity_category
    )
    time_windows = get_time_windows(data["aqi"], forecast_info=data["forecast"])
    future_advisors = calculate_future_activity_advisor(data["forecast"], data["aqi"])

    # Update synchronized graphs
    trend_graph_path = os.path.join(STATIC_DIR, "aqi_trend.png")
    forecast_graph_path = os.path.join(STATIC_DIR, "aqi_forecast.png")
    try:
        hist_vals, hist_live = _fetch_7day_trend(target_city, data["aqi"])
        generate_aqi_trend_graph(
            trend_graph_path,
            live_aqi=data["aqi"],
            historical_values=hist_vals,
            is_historical_live=hist_live,
        )
        generate_aqi_forecast_graph(forecast_graph_path, forecast_points=data["forecast"].get("points", []))
    except Exception as e:
        print(f"Graph coordinator note: {e}")

    # Build and return the master state dictionary
    return {
        "city": data["city"],
        "raw_city_input": target_city,
        "aqi": data["aqi"],
        "category": data["category"],
        "category_badge": data["category_badge"],
        "category_desc": data["category_desc"],
        "pm25": data["pm25"],
        "pm10": data["pm10"],
        "temperature": data["temperature"],
        "humidity": data["humidity"],
        "timestamp": data["timestamp"],
        "scale": data["scale"],
        "source": data["source"],
        "status_label": data["status_label"],
        "status_type": data["status_type"],
        "error_message": data["error_message"],
        "forecast": data["forecast"],
        "current_recommendations": current_recs,
        "time_windows": time_windows,
        "future_advisors": future_advisors,
        "trend_graph_path": trend_graph_path,
        "forecast_graph_path": forecast_graph_path
    }

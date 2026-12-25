import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cryptography.fernet import Fernet
from flask_migrate import upgrade

import airwise_core
from app import create_app
from extensions import db


PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATIONS_DIR = os.path.join(PROJECT_DIR, "migrations")
TEST_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")


class ValidatedAirQualityEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = os.path.join(self.temp_dir.name, "aq_endpoint.sqlite")
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-aq-secret",
                "PUSH_SUBSCRIPTION_ENCRYPTION_KEY": TEST_ENCRYPTION_KEY,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///" + database_path.replace(os.sep, "/"),
                "SESSION_COOKIE_SECURE": False,
            }
        )
        with self.app.app_context():
            upgrade(directory=MIGRATIONS_DIR)
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def test_valid_response_and_model_based_source_labelling(self):
        now_utc = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        geocode_results = [
            {
                "name": "New Delhi",
                "admin1": "Delhi",
                "country": "India",
                "latitude": 28.6139,
                "longitude": 77.2090,
            }
        ]

        def fake_http_get(url, timeout=6, headers=None):
            if "air-quality-api.open-meteo.com" in url and "current=" in url:
                return {
                    "latitude": 28.6139,
                    "longitude": 77.2090,
                    "current": {
                        "time": now_utc.isoformat(),
                        "us_aqi": 168,
                        "pm2_5": 64.2,
                        "pm10": 112.5,
                    },
                }
            if "api.open-meteo.com/v1/forecast" in url:
                return {"current": {"temperature_2m": 22.5, "relative_humidity_2m": 48}}
            return {"hourly": {"time": [], "us_aqi": []}}

        with patch("airwise_core._query_open_meteo_geocode", return_value=geocode_results), patch(
            "airwise_core._http_get_json", side_effect=fake_http_get
        ):
            resp = self.client.get("/api/air-quality?city=New%20Delhi")

        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "available")
        self.assertEqual(data["aqi"], 168)
        self.assertEqual(data["pm25"], 64.2)
        self.assertEqual(data["pm10"], 112.5)
        self.assertEqual(data["units"]["pm25"], "µg/m³")
        self.assertEqual(data["units"]["pm10"], "µg/m³")
        self.assertEqual(data["location"], "New Delhi, India")
        self.assertEqual(data["freshness_status"], "fresh")
        self.assertTrue(data["is_live"])
        self.assertTrue(data["is_model_based"])
        self.assertIn("Model-based", data["source"])
        self.assertIn("Model-based US EPA AQI", data["aqi_standard"])
        self.assertIn("not a CPCB station", data["cpcb_disclaimer"])
        self.assertEqual(data["timestamp"], now_utc.isoformat())

    def test_missing_fields_returns_unavailable_without_demo_fallback(self):
        now_utc = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        geocode_results = [
            {
                "name": "Mumbai",
                "admin1": "Maharashtra",
                "country": "India",
                "latitude": 19.0760,
                "longitude": 72.8777,
            }
        ]
        incomplete_payload = {
            "latitude": 19.0760,
            "longitude": 72.8777,
            "current": {
                "time": now_utc.isoformat(),
                "us_aqi": 110,
                # pm2_5 and pm10 missing
            },
        }
        with patch("airwise_core._query_open_meteo_geocode", return_value=geocode_results), patch(
            "airwise_core._http_get_json", return_value=incomplete_payload
        ):
            resp = self.client.get("/api/air-quality?city=Mumbai")

        self.assertEqual(resp.status_code, 502)
        data = resp.get_json()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "required_readings_missing")
        self.assertEqual(data["freshness_status"], "unavailable")
        self.assertIsNone(data["aqi"])
        self.assertIsNone(data["pm25"])
        self.assertFalse(data["is_live"])

    def test_invalid_location_returns_404_unavailable(self):
        with patch("airwise_core._query_open_meteo_geocode", return_value=[]):
            resp = self.client.get("/api/air-quality?city=NotARealCityXYZ")

        self.assertEqual(resp.status_code, 404)
        data = resp.get_json()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "location_uncertain")
        self.assertIsNone(data["aqi"])

    def test_api_timeout_returns_504_unavailable(self):
        geocode_results = [
            {
                "name": "Bengaluru",
                "admin1": "Karnataka",
                "country": "India",
                "latitude": 12.9716,
                "longitude": 77.5946,
            }
        ]
        with patch("airwise_core._query_open_meteo_geocode", return_value=geocode_results), patch(
            "airwise_core._http_get_json", side_effect=TimeoutError("timed out")
        ):
            resp = self.client.get("/api/air-quality?city=Bengaluru")

        self.assertEqual(resp.status_code, 504)
        data = resp.get_json()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(data["reason"], "api_timeout")
        self.assertIn("timed out", data["error"].lower())

    def test_stale_data_is_flagged_as_stale_and_not_live(self):
        old_time = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)
        check_time = old_time + timedelta(hours=3)
        geocode_results = [
            {
                "name": "Pune",
                "admin1": "Maharashtra",
                "country": "India",
                "latitude": 18.5196,
                "longitude": 73.8553,
            }
        ]

        def fake_http_get(url, timeout=6, headers=None):
            if "air-quality-api.open-meteo.com" in url and "current=" in url:
                return {
                    "latitude": 18.5196,
                    "longitude": 73.8553,
                    "current": {
                        "time": old_time.isoformat(),
                        "us_aqi": 92,
                        "pm2_5": 31.0,
                        "pm10": 60.0,
                    },
                }
            return {"current": {}}

        with patch("airwise_core._query_open_meteo_geocode", return_value=geocode_results), patch(
            "airwise_core._http_get_json", side_effect=fake_http_get
        ):
            result = airwise_core.fetch_validated_air_quality(
                "Pune", max_age_seconds=5400, now=check_time
            )

        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["freshness_status"], "stale")
        self.assertFalse(result["is_live"])
        self.assertGreater(result["age_seconds"], 5400)
        self.assertIn("stale", result["error"].lower())

    def test_dashboard_contains_five_minute_refresh_and_loading_states(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        resp.close()
        self.assertIn("FIVE_MINUTES_MS = 5 * 60 * 1000", html)
        self.assertIn("/api/air-quality", html)
        self.assertIn("Data Unavailable", html)
        self.assertIn("Model-based US EPA AQI", html)
        self.assertIn("resetUnavailableDashboard", html)

    def test_recommendations_are_personalised_by_sensitivity_category(self):
        general_recs = {
            r["name"]: r for r in airwise_core.calculate_recommendations(80, sensitivity_category="general_user")
        }
        asthma_recs = {
            r["name"]: r for r in airwise_core.calculate_recommendations(80, sensitivity_category="asthma_respiratory")
        }
        self.assertEqual(general_recs["Running"]["suitability"], "Use caution")
        self.assertEqual(
            asthma_recs["Running"]["suitability"],
            "Consider reducing or postponing outdoor activity",
        )
        self.assertIn("asthma / respiratory sensitivity", asthma_recs["Walking"]["reason"])

        now_utc = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        geocode_results = [
            {
                "name": "New Delhi",
                "admin1": "Delhi",
                "country": "India",
                "latitude": 28.6139,
                "longitude": 77.2090,
            }
        ]

        def fake_http_get(url, timeout=6, headers=None):
            if "air-quality-api.open-meteo.com" in url and "current=" in url:
                return {
                    "latitude": 28.6139,
                    "longitude": 77.2090,
                    "current": {
                        "time": now_utc.isoformat(),
                        "us_aqi": 80,
                        "pm2_5": 26.0,
                        "pm10": 54.0,
                    },
                }
            return {"current": {}}

        with patch("airwise_core._query_open_meteo_geocode", return_value=geocode_results), patch(
            "airwise_core._http_get_json", side_effect=fake_http_get
        ):
            resp = self.client.get("/api/air-quality?city=New%20Delhi&sensitivity=child")

        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["sensitivity_category"], "child")
        running = [r for r in data["current_recommendations"] if r["name"] == "Running"][0]
        self.assertEqual(running["suitability"], "Consider reducing or postponing outdoor activity")
        self.assertIn("Personalised for child", running["reason"])

    def test_seven_day_trend_computes_daily_averages_and_falls_back(self):
        today = datetime.now().date()
        times = []
        aqis = []
        for offset in range(6, 0, -1):
            day = (today - timedelta(days=offset)).isoformat()
            times.extend([f"{day}T06:00", f"{day}T18:00"])
            aqis.extend([40 + offset * 10, 60 + offset * 10])

        with patch("airwise_core.geocode_location", return_value=(28.61, 77.20, "New Delhi, India", True)), patch(
            "airwise_core._http_get_json", return_value={"hourly": {"time": times, "us_aqi": aqis}}
        ):
            vals, is_live = airwise_core._fetch_7day_trend("New Delhi", 120)

        self.assertTrue(is_live)
        self.assertEqual(vals, [110, 100, 90, 80, 70, 60])

        with patch("airwise_core.geocode_location", side_effect=RuntimeError("offline")):
            fallback_vals, is_live_fb = airwise_core._fetch_7day_trend("New Delhi", 120)

        self.assertFalse(is_live_fb)
        self.assertEqual(fallback_vals, airwise_core.BASE_TREND_AQI)


if __name__ == "__main__":
    unittest.main()

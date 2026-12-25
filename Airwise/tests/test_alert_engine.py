import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from cryptography.fernet import Fernet
from flask_migrate import upgrade

from app import create_app
from alert_engine import (
    AQI_BANDS,
    AQI_SCALE,
    AQI_SOURCE,
    classify_aqi,
    evaluate_subscribed_users,
    evaluate_user_reading,
    validate_live_reading,
)
from extensions import db
from models import AlertAudit, AlertHistory, AlertState, PushSubscription, User, UserProfile


PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATIONS_DIR = os.path.join(PROJECT_DIR, "migrations")
ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
BASE_TIME = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def live_reading(aqi=125, city="New Delhi", timestamp=BASE_TIME, **overrides):
    reading = {
        "status": "available",
        "requested_city": city,
        "city": f"{city}, India",
        "location_confirmed": True,
        "latitude": 28.6139,
        "longitude": 77.209,
        "aqi": aqi,
        "pm25": 42.0,
        "pm10": 81.0,
        "timestamp": timestamp.isoformat(),
        "scale": AQI_SCALE,
        "source": AQI_SOURCE,
        "is_live": True,
    }
    reading.update(overrides)
    return reading


class AlertEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.apps = []
        database_path = os.path.join(self.temp_dir.name, "alerts.sqlite")
        database_uri = "sqlite:///" + database_path.replace(os.sep, "/")
        self.app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-alert-secret",
                "PUSH_SUBSCRIPTION_ENCRYPTION_KEY": ENCRYPTION_KEY,
                "SQLALCHEMY_DATABASE_URI": database_uri,
                "SESSION_COOKIE_SECURE": False,
            }
        )
        self.apps.append(self.app)
        with self.app.app_context():
            upgrade(directory=MIGRATIONS_DIR)

    def tearDown(self):
        for app in self.apps:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        self.temp_dir.cleanup()

    def add_user(
        self,
        email,
        city="New Delhi",
        enabled=True,
        improvements=True,
        subscribed=True,
    ):
        with self.app.app_context():
            user = User(email=email, password_hash="not-used-in-alert-tests")
            db.session.add(user)
            db.session.flush()
            profile = UserProfile(
                user_id=user.id,
                city=city,
                sensitivity_category="asthma_respiratory",
                notifications_enabled=enabled,
                alert_frequency="immediate",
                notify_on_improvement=improvements,
            )
            db.session.add(profile)
            if subscribed:
                db.session.add(
                    PushSubscription(
                        user_id=user.id,
                        endpoint_ciphertext="encrypted-endpoint",
                        endpoint_fingerprint=f"fingerprint-{user.id}",
                        p256dh_key_ciphertext="encrypted-public-key",
                        auth_key_ciphertext="encrypted-auth-key",
                    )
                )
            db.session.commit()
            return user.id

    def test_us_epa_aqi_boundaries(self):
        expected = (
            (0, "good"),
            (50, "good"),
            (51, "moderate"),
            (100, "moderate"),
            (101, "unhealthy_for_sensitive_groups"),
            (150, "unhealthy_for_sensitive_groups"),
            (151, "unhealthy"),
            (200, "unhealthy"),
            (201, "very_unhealthy"),
            (300, "very_unhealthy"),
            (301, "hazardous"),
            (500, "hazardous"),
        )
        for value, category in expected:
            with self.subTest(aqi=value):
                self.assertEqual(classify_aqi(value)["key"], category)

        for invalid in (-1, 501, 51.0, True, None):
            with self.subTest(invalid=invalid):
                self.assertIsNone(classify_aqi(invalid))
        self.assertEqual(len(AQI_BANDS), 6)

    def test_missing_stale_uncertain_and_mismatched_readings_fail_closed(self):
        valid = live_reading()
        reading, reason = validate_live_reading(
            {"status": "data_unavailable", "reason": "required_readings_missing"},
            "New Delhi",
            now=BASE_TIME,
        )
        self.assertIsNone(reading)
        self.assertEqual(reason, "required_readings_missing")

        stale = live_reading(timestamp=BASE_TIME - timedelta(hours=2))
        self.assertEqual(
            validate_live_reading(stale, "New Delhi", now=BASE_TIME)[1],
            "reading_stale",
        )
        self.assertEqual(
            validate_live_reading(valid, "London", now=BASE_TIME)[1],
            "location_mismatch",
        )
        uncertain = live_reading(location_confirmed=False)
        self.assertEqual(
            validate_live_reading(uncertain, "New Delhi", now=BASE_TIME)[1],
            "location_uncertain",
        )
        missing_pollutant = live_reading(pm10=None)
        self.assertEqual(
            validate_live_reading(missing_pollutant, "New Delhi", now=BASE_TIME)[1],
            "pollutant_readings_invalid",
        )

    def test_core_alert_fetch_requires_unambiguous_geocode_and_complete_live_values(self):
        import airwise_core

        geocode_match = {
            "name": "New Delhi",
            "admin1": "Delhi",
            "country": "India",
            "latitude": 28.6139,
            "longitude": 77.209,
        }
        live_payload = {
            "latitude": 28.6139,
            "longitude": 77.209,
            "current": {
                "time": BASE_TIME.strftime("%Y-%m-%dT%H:%M"),
                "us_aqi": 135,
                "pm2_5": 45.1,
                "pm10": 82.4,
            },
        }
        with (
            patch.object(airwise_core, "_query_open_meteo_geocode", return_value=[geocode_match]),
            patch.object(airwise_core, "_http_get_json", return_value=live_payload),
            patch.object(airwise_core, "load_cache", side_effect=AssertionError("cache used")),
        ):
            result = airwise_core.fetch_live_alert_reading("New Delhi")
        self.assertEqual(result["status"], "available")
        self.assertTrue(result["location_confirmed"])
        self.assertEqual(result["scale"], AQI_SCALE)
        self.assertEqual(result["aqi"], 135)
        validated, reason = validate_live_reading(
            result,
            "New Delhi",
            now=BASE_TIME + timedelta(minutes=10),
        )
        self.assertIsNone(reason)
        self.assertEqual(validated["timestamp_utc"], BASE_TIME)

        with (
            patch.object(
                airwise_core,
                "_query_open_meteo_geocode",
                return_value=[
                    geocode_match,
                    {**geocode_match, "country": "Another country"},
                ],
            ),
            patch.object(
                airwise_core,
                "_http_get_json",
                side_effect=AssertionError("AQI requested for an ambiguous location"),
            ),
        ):
            ambiguous = airwise_core.fetch_live_alert_reading("New Delhi")
        self.assertEqual(ambiguous["status"], "data_unavailable")
        self.assertEqual(ambiguous["reason"], "location_uncertain")

        with (
            patch.object(airwise_core, "_query_open_meteo_geocode", return_value=[geocode_match]),
            patch.object(airwise_core, "_http_get_json", return_value={**live_payload, "current": {"time": BASE_TIME.isoformat(), "us_aqi": 135, "pm2_5": 45.1}}),
        ):
            missing = airwise_core.fetch_live_alert_reading("New Delhi")
        self.assertEqual(missing["status"], "data_unavailable")
        self.assertEqual(missing["reason"], "required_readings_missing")

        with (
            patch.object(airwise_core, "_query_open_meteo_geocode", return_value=[geocode_match]),
            patch.object(airwise_core, "_http_get_json", return_value={**live_payload, "latitude": 40.7, "longitude": -74.0}),
        ):
            mismatch = airwise_core.fetch_live_alert_reading("New Delhi")
        self.assertEqual(mismatch["status"], "data_unavailable")
        self.assertEqual(mismatch["reason"], "reading_location_mismatch")

    def test_data_unavailable_is_a_status_and_audit_not_a_health_alert(self):
        user_id = self.add_user("unavailable@example.test")
        with self.app.app_context():
            result = evaluate_user_reading(
                user_id,
                "New Delhi",
                {"status": "data_unavailable", "reason": "location_uncertain"},
                now=BASE_TIME,
            )
            state = AlertState.query.filter_by(user_id=user_id).one()
            self.assertEqual(result["status"], "data_unavailable")
            self.assertEqual(state.status, "data_unavailable")
            self.assertEqual(AlertHistory.query.filter_by(user_id=user_id).count(), 0)
            audit = AlertAudit.query.filter_by(user_id=user_id).one()
            self.assertEqual(audit.outcome, "data_unavailable")
            self.assertEqual(audit.reason, "location_uncertain")

    def test_repeated_readings_are_deduplicated_and_condition_changes_are_recorded(self):
        user_id = self.add_user("changes@example.test")
        with self.app.app_context():
            first = live_reading(125)
            result = evaluate_user_reading(
                user_id,
                "New Delhi",
                first,
                now=BASE_TIME,
                cooldown_seconds=0,
            )
            self.assertEqual(result["event_type"], "condition")

            repeated = evaluate_user_reading(
                user_id,
                "New Delhi",
                first,
                now=BASE_TIME + timedelta(minutes=5),
                cooldown_seconds=0,
            )
            self.assertEqual(repeated["status"], "duplicate_suppressed")

            worsening = evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(160, timestamp=BASE_TIME + timedelta(minutes=10)),
                now=BASE_TIME + timedelta(minutes=10),
                cooldown_seconds=0,
            )
            self.assertEqual(worsening["event_type"], "worsening")

            improvement = evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(95, timestamp=BASE_TIME + timedelta(minutes=20)),
                now=BASE_TIME + timedelta(minutes=20),
                cooldown_seconds=0,
            )
            self.assertEqual(improvement["event_type"], "improvement")
            events = AlertHistory.query.filter_by(user_id=user_id).order_by(AlertHistory.id).all()
            self.assertEqual(
                [event.event_type for event in events],
                ["condition", "worsening", "improvement"],
            )
            self.assertEqual(events[0].priority, "elevated")
            self.assertIn("not a diagnosis", events[0].message)
            self.assertIn("U.S. EPA AQI", events[0].message)
            self.assertEqual(AlertAudit.query.filter_by(user_id=user_id).count(), 4)

    def test_cooldown_is_configurable_and_suppressed_transition_is_audited(self):
        user_id = self.add_user("cooldown@example.test")
        with self.app.app_context():
            evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(125),
                now=BASE_TIME,
                cooldown_seconds=3600,
            )
            suppressed = evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(160, timestamp=BASE_TIME + timedelta(minutes=5)),
                now=BASE_TIME + timedelta(minutes=5),
                cooldown_seconds=3600,
            )
            self.assertEqual(suppressed["status"], "cooldown_suppressed")
            audit = AlertAudit.query.order_by(AlertAudit.id.desc()).first()
            self.assertEqual(audit.outcome, "cooldown_suppressed")

            emitted = evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(220, timestamp=BASE_TIME + timedelta(hours=2)),
                now=BASE_TIME + timedelta(hours=2),
                cooldown_seconds=3600,
            )
            self.assertEqual(emitted["event_type"], "worsening")

    def test_subscriber_batch_requires_standard_confirmation_and_enabled_subscription(self):
        enabled_user = self.add_user("enabled@example.test", enabled=True)
        disabled_user = self.add_user("disabled@example.test", enabled=False)
        unsubscribed_user = self.add_user(
            "not-subscribed@example.test",
            enabled=True,
            subscribed=False,
        )

        with self.app.app_context():
            with self.assertRaisesRegex(RuntimeError, "CPCB AQI"):
                evaluate_subscribed_users(
                    now=BASE_TIME,
                    reading_provider=lambda city: live_reading(160, city=city),
                )

            result = evaluate_subscribed_users(
                now=BASE_TIME,
                cooldown_seconds=0,
                aqi_standard_confirmation="us_epa",
                reading_provider=lambda city: live_reading(160, city=city),
            )
            self.assertEqual(result["evaluated"], 1)
            self.assertEqual(result["events_created"], 1)
            self.assertEqual(
                AlertHistory.query.filter_by(user_id=enabled_user).count(),
                1,
            )
            self.assertEqual(
                AlertHistory.query.filter_by(user_id=disabled_user).count(),
                0,
            )
            self.assertEqual(
                AlertHistory.query.filter_by(user_id=unsubscribed_user).count(),
                0,
            )

    def test_cli_reports_missing_standard_confirmation_without_running(self):
        result = self.app.test_cli_runner().invoke(args=["evaluate-alerts"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("does not implement India's CPCB AQI", result.output)
        self.assertNotIn("Traceback", result.output)

    def test_improvement_preference_suppresses_only_the_update_event(self):
        user_id = self.add_user("improvements-off@example.test", improvements=False)
        with self.app.app_context():
            evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(160),
                now=BASE_TIME,
                cooldown_seconds=0,
            )
            result = evaluate_user_reading(
                user_id,
                "New Delhi",
                live_reading(90, timestamp=BASE_TIME + timedelta(minutes=20)),
                now=BASE_TIME + timedelta(minutes=20),
                cooldown_seconds=0,
            )
            self.assertEqual(result["status"], "improvement_suppressed")
            self.assertEqual(AlertHistory.query.filter_by(user_id=user_id).count(), 1)
            self.assertEqual(
                AlertAudit.query.order_by(AlertAudit.id.desc()).first().outcome,
                "improvement_suppressed",
            )


if __name__ == "__main__":
    unittest.main()

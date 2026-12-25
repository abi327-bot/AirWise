import os
import re
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from flask_migrate import upgrade
from werkzeug.security import check_password_hash

from app import create_app
from extensions import db
from models import AlertHistory, MonitoringState, PushSubscription, User


PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIGRATIONS_DIR = os.path.join(PROJECT_DIR, "migrations")
TEST_PASSWORD = "airwise-test-password-2026"
TEST_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")


class AccountWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.apps = []
        database_path = os.path.join(self.temp_dir.name, "accounts.sqlite")
        self.database_uri = "sqlite:///" + database_path.replace(os.sep, "/")
        self.app = self._create_app()
        self.client = self.app.test_client()
        self._apply_migrations(self.app)

    def tearDown(self):
        for app in self.apps:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        self.temp_dir.cleanup()

    def _create_app(self):
        app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "test-session-secret",
                "PUSH_SUBSCRIPTION_ENCRYPTION_KEY": TEST_ENCRYPTION_KEY,
                "SQLALCHEMY_DATABASE_URI": self.database_uri,
                "SESSION_COOKIE_SECURE": False,
            }
        )
        self.apps.append(app)
        return app

    @staticmethod
    def _apply_migrations(app):
        with app.app_context():
            upgrade(directory=MIGRATIONS_DIR)

    @staticmethod
    def _csrf_from_page(client, path):
        response = client.get(path)
        token = re.search(
            rb'name="csrf_token" type="hidden" value="([^"]+)"',
            response.data,
        )
        if token is None:
            raise AssertionError("CSRF token was not rendered in the form")
        return token.group(1).decode("ascii")

    def _register(self, client, email):
        csrf_token = self._csrf_from_page(client, "/register")
        return client.post(
            "/register",
            data={
                "csrf_token": csrf_token,
                "email": email,
                "password": TEST_PASSWORD,
                "confirm_password": TEST_PASSWORD,
            },
        )

    def _api_csrf(self, client):
        response = client.get("/api/csrf-token")
        self.assertEqual(response.status_code, 200)
        return {"X-CSRFToken": response.get_json()["csrf_token"]}

    def test_dashboard_routes_remain_available(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"AQI Navigator", response.data)
        response.close()
        self.assertEqual(
            self.client.get("/health").get_json(),
            {"status": "ok"},
        )
        sw_response = self.client.get("/sw.js")
        self.assertEqual(sw_response.status_code, 200)
        self.assertEqual(sw_response.headers.get("Service-Worker-Allowed"), "/")
        self.assertIn("javascript", sw_response.content_type)
        sw_response.close()

        with patch("airwise_routes.get_airwise_state", return_value={"city": "London"}) as state:
            self.assertEqual(
                self.client.get("/api/state?city=London&refresh=1").get_json(),
                {"city": "London"},
            )
            state.assert_called_once_with("London", force_refresh=True)

        with patch("airwise_routes.search_locations", return_value=["London, UK"]) as search:
            self.assertEqual(
                self.client.get("/api/search?q=London").get_json(),
                {"results": ["London, UK"]},
            )
            search.assert_called_once_with("London")

    def test_production_configuration_requires_secrets_and_normalizes_postgres(self):
        with patch.dict(os.environ, {"AIRWISE_ENV": "production"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "AIRWISE_SECRET_KEY"):
                create_app()

        production_environment = {
            "AIRWISE_ENV": "production",
            "AIRWISE_SECRET_KEY": "production-session-secret",
            "DATABASE_URL": "postgres://user:pass@db.example.test/airwise",
        }
        with patch.dict(os.environ, production_environment, clear=True):
            with self.assertRaisesRegex(RuntimeError, "AIRWISE_DATA_ENCRYPTION_KEY"):
                create_app()

        production_environment["AIRWISE_DATA_ENCRYPTION_KEY"] = TEST_ENCRYPTION_KEY
        with patch.dict(os.environ, production_environment, clear=True):
            production_app = create_app()
            self.apps.append(production_app)
            self.assertEqual(
                production_app.config["SQLALCHEMY_DATABASE_URI"],
                "postgresql+psycopg://user:pass@db.example.test/airwise",
            )
            self.assertTrue(production_app.config["SESSION_COOKIE_SECURE"])

    def test_csrf_password_hashing_profile_and_persistence(self):
        missing_csrf = self.client.post(
            "/register",
            data={
                "email": "person@example.test",
                "password": TEST_PASSWORD,
                "confirm_password": TEST_PASSWORD,
            },
        )
        self.assertEqual(missing_csrf.status_code, 400)

        response = self._register(self.client, " Person@Example.test ")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/account/profile"))

        with self.app.app_context():
            user = User.query.filter_by(email="person@example.test").one()
            self.assertNotEqual(user.password_hash, TEST_PASSWORD)
            self.assertTrue(check_password_hash(user.password_hash, TEST_PASSWORD))

        csrf_token = self._csrf_from_page(self.client, "/account/profile")
        saved_profile = self.client.post(
            "/account/profile",
            data={
                "csrf_token": csrf_token,
                "city": "London",
                "sensitivity_category": "asthma_respiratory",
            },
        )
        self.assertEqual(saved_profile.status_code, 302)
        self.assertTrue(saved_profile.headers["Location"].endswith("/"))
        self.assertEqual(
            self.client.get("/api/profile").get_json(),
            {"city": "London", "sensitivity_category": "asthma_respiratory"},
        )

        logout_response = self.client.post("/logout")
        self.assertEqual(logout_response.status_code, 400)
        logout_token = self._csrf_from_page(self.client, "/account/profile")
        logout_response = self.client.post(
            "/logout",
            data={"csrf_token": logout_token},
        )
        self.assertEqual(logout_response.status_code, 302)
        self.assertEqual(self.client.get("/api/profile").status_code, 401)

        restarted_app = self._create_app()
        self._apply_migrations(restarted_app)
        restarted_client = restarted_app.test_client()
        login_token = self._csrf_from_page(restarted_client, "/login")
        login_response = restarted_client.post(
            "/login",
            data={
                "csrf_token": login_token,
                "email": "PERSON@example.test",
                "password": TEST_PASSWORD,
            },
        )
        self.assertEqual(login_response.status_code, 302)
        self.assertTrue(login_response.headers["Location"].endswith("/"))
        self.assertEqual(
            restarted_client.get("/api/profile").get_json(),
            {"city": "London", "sensitivity_category": "asthma_respiratory"},
        )

    def test_user_data_and_subscription_secrets_are_owner_scoped(self):
        first_client = self.app.test_client()
        second_client = self.app.test_client()
        self.assertEqual(self._register(first_client, "first@example.test").status_code, 302)
        self.assertEqual(self._register(second_client, "second@example.test").status_code, 302)

        response = first_client.put(
            "/api/profile",
            json={"city": "Tokyo", "sensitivity_category": "child"},
            headers=self._api_csrf(first_client),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            second_client.get("/api/profile").get_json(),
            {"city": "", "sensitivity_category": ""},
        )
        self.assertEqual(
            second_client.put(
                "/api/profile",
                json={"city": "Wrong city", "sensitivity_category": []},
                headers=self._api_csrf(second_client),
            ).status_code,
            400,
        )
        self.assertEqual(first_client.put("/api/profile", json={"city": "No token"}).status_code, 400)

        with self.app.app_context():
            first_user = User.query.filter_by(email="first@example.test").one()
            second_user = User.query.filter_by(email="second@example.test").one()
            db.session.add_all(
                [
                    AlertHistory(
                        user_id=first_user.id,
                        city="Tokyo",
                        category="high_aqi",
                        aqi=180,
                        message="Air quality alert",
                    ),
                    AlertHistory(
                        user_id=second_user.id,
                        city="Paris",
                        category="moderate_aqi",
                        aqi=80,
                        message="Air quality update",
                    ),
                ]
            )
            db.session.commit()

        first_alerts = first_client.get("/api/alerts").get_json()["alerts"]
        second_alerts = second_client.get("/api/alerts").get_json()["alerts"]
        self.assertEqual([alert["city"] for alert in first_alerts], ["Tokyo"])
        self.assertEqual([alert["city"] for alert in second_alerts], ["Paris"])

        subscription_values = {
            "endpoint": "https://push.example.test/subscription/token-123",
            "keys": {"p256dh": "public-key-material", "auth": "auth-secret"},
        }
        create_response = first_client.post(
            "/api/subscriptions",
            json=subscription_values,
            headers=self._api_csrf(first_client),
        )
        self.assertEqual(create_response.status_code, 201)
        subscription_id = create_response.get_json()["id"]
        serialized = first_client.get("/api/subscriptions").get_json()
        self.assertEqual(len(serialized["subscriptions"]), 1)
        self.assertNotIn("endpoint", str(serialized))
        self.assertNotIn("public-key-material", str(serialized))

        with self.app.app_context():
            record = db.session.get(PushSubscription, subscription_id)
            self.assertNotIn(subscription_values["endpoint"], record.endpoint_ciphertext)
            self.assertNotIn("public-key-material", record.p256dh_key_ciphertext)
            cipher = Fernet(TEST_ENCRYPTION_KEY.encode("ascii"))
            self.assertEqual(
                cipher.decrypt(record.endpoint_ciphertext.encode("ascii")).decode("utf-8"),
                subscription_values["endpoint"],
            )

        self.assertEqual(
            second_client.delete(
                f"/api/subscriptions/{subscription_id}",
                headers=self._api_csrf(second_client),
            ).status_code,
            404,
        )
        self.assertEqual(
            first_client.delete(
                f"/api/subscriptions/{subscription_id}",
                headers=self._api_csrf(first_client),
            ).status_code,
            200,
        )

    def test_profile_and_notification_settings_save_load_and_validation(self):
        self.assertEqual(self.client.get("/account/notifications").status_code, 302)
        self.assertEqual(self.client.get("/api/notifications").status_code, 401)

        self.assertEqual(self._register(self.client, "notify@example.test").status_code, 302)

        profile_page = self.client.get("/account/profile")
        self.assertEqual(profile_page.status_code, 200)
        self.assertIn(b"Enable Browser Notifications", profile_page.data)
        self.assertIn(b"Send Test Notification", profile_page.data)
        self.assertIn(b"does not provide medical advice", profile_page.data)

        csrf_token = self._csrf_from_page(self.client, "/account/profile")
        save_resp = self.client.post(
            "/account/profile",
            data={
                "csrf_token": csrf_token,
                "city": "Bengaluru",
                "sensitivity_category": "older_adult",
                "notifications_enabled": "y",
                "alert_frequency": "hourly",
                "notify_on_improvement": "y",
            },
            follow_redirects=False,
        )
        self.assertEqual(save_resp.status_code, 302)
        self.assertTrue(save_resp.headers["Location"].endswith("/"))
        dashboard_resp = self.client.get("/")
        self.assertEqual(dashboard_resp.status_code, 200)
        self.assertIn(b"applySensitivityTheme", dashboard_resp.data)
        self.assertIn(b"AQI Navigator", dashboard_resp.data)
        dashboard_resp.close()

        self.assertEqual(
            self.client.get("/api/profile").get_json(),
            {"city": "Bengaluru", "sensitivity_category": "older_adult"},
        )
        self.assertEqual(
            self.client.get("/api/notifications").get_json(),
            {
                "notifications_enabled": True,
                "alert_frequency": "hourly",
                "notify_on_improvement": True,
            },
        )

        with self.app.app_context():
            user = User.query.filter_by(email="notify@example.test").one()
            monitoring = db.session.get(MonitoringState, user.id)
            self.assertIsNotNone(monitoring)
            self.assertTrue(monitoring.enabled)

        notif_page = self.client.get("/account/notifications")
        self.assertEqual(notif_page.status_code, 200)
        self.assertIn(b"Enable Browser Notifications", notif_page.data)
        self.assertIn(b"Send Test Notification", notif_page.data)
        self.assertIn(b"alertHistoryList", notif_page.data)
        self.assertIn(b"notifications.js", notif_page.data)

        vapid_unconfigured = self.client.get("/api/push/vapid-public-key")
        self.assertEqual(vapid_unconfigured.status_code, 200)
        self.assertEqual(vapid_unconfigured.get_json(), {"configured": False, "public_key": None})
        self.app.config["VAPID_PUBLIC_KEY"] = "test-vapid-public-key"
        vapid_configured = self.client.get("/api/push/vapid-public-key")
        self.assertEqual(
            vapid_configured.get_json(),
            {"configured": True, "public_key": "test-vapid-public-key"},
        )

        notif_csrf = self._csrf_from_page(self.client, "/account/notifications")
        invalid_resp = self.client.post(
            "/account/notifications",
            data={
                "csrf_token": notif_csrf,
                "alert_frequency": "invalid_option",
            },
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertIn(b"Please correct the highlighted errors before saving.", invalid_resp.data)

        update_resp = self.client.post(
            "/account/notifications",
            data={
                "csrf_token": notif_csrf,
                "alert_frequency": "daily_summary",
            },
            follow_redirects=True,
        )
        self.assertEqual(update_resp.status_code, 200)
        self.assertIn(b"Your notification settings have been saved.", update_resp.data)
        self.assertEqual(
            self.client.get("/api/notifications").get_json(),
            {
                "notifications_enabled": False,
                "alert_frequency": "daily_summary",
                "notify_on_improvement": False,
            },
        )

        self.assertEqual(
            self.client.put(
                "/api/notifications",
                json={
                    "notifications_enabled": True,
                    "alert_frequency": "immediate",
                    "notify_on_improvement": True,
                },
                headers=self._api_csrf(self.client),
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.put(
                "/api/notifications",
                json={
                    "notifications_enabled": "yes",
                    "alert_frequency": "immediate",
                    "notify_on_improvement": False,
                },
                headers=self._api_csrf(self.client),
            ).status_code,
            400,
        )


if __name__ == "__main__":
    unittest.main()

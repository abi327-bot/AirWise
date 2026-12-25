"""
app.py
Web server for the AirWise project (Stage 6 Unified Integration).
Communicates directly with the master airwise_core coordinator to serve
the live and predictive environmental dashboard.
"""

import os
import json
import secrets
import base64
import hashlib
import threading
import webbrowser
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Keep the standard-library dashboard fallback when Flask itself is unavailable.
try:
    from flask import Flask, jsonify, request
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False

# Import the master unified state coordinator from airwise_core
from airwise_core import fetch_validated_air_quality, get_airwise_state, search_locations

if HAS_FLASK:
    from click import ClickException
    from flask_wtf.csrf import CSRFError
    from cryptography.fernet import Fernet

    from accounts import accounts
    from alert_engine import evaluate_subscribed_users
    from airwise_routes import api_routes, web_routes
    from extensions import csrf, db, login_manager, migrate

    def _is_production():
        return os.getenv("AIRWISE_ENV", "").strip().lower() in ("prod", "production")

    def _database_url():
        configured_url = os.getenv("DATABASE_URL")
        if configured_url:
            if configured_url.startswith("postgres://"):
                return configured_url.replace(
                    "postgres://", "postgresql+psycopg://", 1
                )
            if configured_url.startswith("postgresql://"):
                return configured_url.replace(
                    "postgresql://", "postgresql+psycopg://", 1
                )
            if _is_production() and not configured_url.startswith(
                ("postgresql://", "postgres://", "postgresql+psycopg://")
            ):
                raise RuntimeError("Production DATABASE_URL must use PostgreSQL.")
            return configured_url
        if _is_production():
            raise RuntimeError("DATABASE_URL must be configured in production.")
        db_path = os.path.join(BASE_DIR, "instance", "airwise.sqlite3")
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        return "sqlite:///" + db_path.replace(os.sep, "/")

    def create_app(test_config=None):
        production = _is_production()
        secret_key = os.getenv("AIRWISE_SECRET_KEY") or os.getenv("SECRET_KEY")
        if not secret_key and production:
            raise RuntimeError(
                "Set AIRWISE_SECRET_KEY (or SECRET_KEY) to a strong random value in production."
            )
        if not secret_key:
            secret_key = secrets.token_hex(32)

        encryption_key = os.getenv("AIRWISE_DATA_ENCRYPTION_KEY")
        if not encryption_key and production:
            raise RuntimeError(
                "AIRWISE_DATA_ENCRYPTION_KEY must be configured in production."
            )
        if not encryption_key:
            derived_key = hashlib.sha256(
                (secret_key + "airwise-push-subscription-v1").encode("utf-8")
            ).digest()
            encryption_key = base64.urlsafe_b64encode(derived_key).decode("ascii")
        try:
            Fernet(encryption_key.encode("ascii"))
        except (ValueError, UnicodeEncodeError) as exc:
            raise RuntimeError(
                "AIRWISE_DATA_ENCRYPTION_KEY must be a valid Fernet key."
            ) from exc

        app = Flask(__name__, template_folder="templates", static_folder="static")
        app.config.from_mapping(
            SECRET_KEY=secret_key,
            PUSH_SUBSCRIPTION_ENCRYPTION_KEY=encryption_key,
            SQLALCHEMY_DATABASE_URI=_database_url(),
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
            SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
            SESSION_COOKIE_HTTPONLY=True,
            SESSION_COOKIE_SAMESITE="Lax",
            SESSION_COOKIE_SECURE=(
                os.getenv("AIRWISE_SESSION_COOKIE_SECURE", "true" if production else "false")
                .strip()
                .lower()
                in ("1", "true", "yes", "on")
            ),
            WTF_CSRF_ENABLED=True,
        )
        if test_config:
            app.config.update(test_config)

        db.init_app(app)
        migrate.init_app(app, db)
        login_manager.init_app(app)
        login_manager.login_view = "accounts.login"
        csrf.init_app(app)

        app.register_blueprint(web_routes)
        app.register_blueprint(api_routes)
        app.register_blueprint(accounts)

        @app.cli.command("evaluate-alerts")
        def evaluate_alerts_command():
            """Evaluate one batch of subscribed users using fresh live readings."""
            try:
                result = evaluate_subscribed_users()
            except RuntimeError as exc:
                raise ClickException(str(exc)) from exc
            print(
                f"Evaluated {result['evaluated']} subscribed profiles; "
                f"created {result['events_created']} events; "
                f"data unavailable for {result['data_unavailable']}."
            )

        @app.errorhandler(CSRFError)
        def handle_csrf_error(error):
            if request.path.startswith("/api/"):
                return jsonify({"error": "csrf_failed"}), 400
            return error.description, 400

        return app

    app = create_app()

# ==========================================
# 2. ZERO-DEPENDENCY BUILT-IN FALLBACK
# ==========================================
else:
    from http.server import HTTPServer, SimpleHTTPRequestHandler

    class AirWiseFallbackHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=BASE_DIR, **kwargs)

        def _send_json(self, payload_obj, status_code=200):
            payload = json.dumps(payload_obj).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send_json({"status": "ok"})
                return
            if parsed.path == "/sw.js":
                sw_path = os.path.join(BASE_DIR, "static", "sw.js")
                with open(sw_path, "rb") as f:
                    payload = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Service-Worker-Allowed", "/")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if parsed.path == "/api/air-quality":
                params = parse_qs(parsed.query)
                requested_city = params.get("city", [None])[0]
                result = fetch_validated_air_quality(requested_city)
                status_code = 200 if result.get("status") in ("available", "stale") else (
                    400 if result.get("reason") == "location_not_selected" else
                    404 if result.get("reason") == "location_uncertain" else
                    504 if result.get("reason") == "api_timeout" else 502
                )
                self._send_json(result, status_code=status_code)
                return
            if parsed.path == "/api/state":
                params = parse_qs(parsed.query)
                requested_city = params.get("city", [None])[0]
                force_refresh = params.get("refresh", [""])[0].lower() in ("1", "true", "yes")
                self._send_json(get_airwise_state(requested_city, force_refresh=force_refresh))
                return
            if parsed.path == "/api/search":
                params = parse_qs(parsed.query)
                query = params.get("q", [""])[0]
                self._send_json({"results": search_locations(query)})
                return
            if parsed.path in ("/", "/index.html"):
                self.path = "/index.html"
            return super().do_GET()

# ==========================================
# 3. SERVER RUNNER
# ==========================================
if __name__ == "__main__":
    PORT = int(os.getenv("AIRWISE_PORT", 5000))
    URL = f"http://127.0.0.1:{PORT}"

    print("=" * 60)
    print("🌿 AirWise Integrated Web Server starting...")
    if HAS_FLASK:
        print("Running in Flask mode connected to shared airwise_core.")
    else:
        print("Running in zero-dependency built-in mode.")
        print("Tip: Run 'pip install flask requests matplotlib' for full live mode.")
    print(f"👉 Opening your browser at: {URL}")
    print("Press Ctrl + C in this terminal to stop.")
    print("=" * 60)

    if HAS_FLASK:
        threading.Timer(1.0, webbrowser.open, args=(URL,)).start()
        app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)
    else:
        server_address = ("127.0.0.1", PORT)
        httpd = HTTPServer(server_address, AirWiseFallbackHandler)
        threading.Timer(1.0, webbrowser.open, args=(URL,)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped. Goodbye!")
            httpd.server_close()

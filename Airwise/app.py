"""
app.py
Web server for the AirWise project (Stage 6 Unified Integration).
Communicates directly with the master airwise_core coordinator to serve
the live and predictive environmental dashboard.
"""

import os
import json
import threading
import webbrowser
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Safe Flask import with zero-dependency fallback
try:
    from flask import Flask, jsonify, render_template, request
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False

# Import the master unified state coordinator from airwise_core
from airwise_core import get_airwise_state, search_locations

# ==========================================
# 1. FLASK IMPLEMENTATION
# ==========================================
if HAS_FLASK:
    app = Flask(__name__, template_folder=".")

    @app.route("/", methods=["GET", "POST"])
    def home():
        # Get requested city from search form or URL parameter
        requested_city = request.form.get("city") or request.args.get("city")

        # Retrieve the master unified state (synchronizes data, graphs, and advice)
        state = get_airwise_state(requested_city)

        # Unpack state dictionary cleanly into Jinja2 template
        return render_template("index.html", **state)

    @app.route("/api/state", methods=["GET"])
    def api_state():
        requested_city = request.args.get("city")
        state = get_airwise_state(requested_city)
        return jsonify(state)

    @app.route("/api/search", methods=["GET"])
    def api_search():
        query = request.args.get("q", "")
        return jsonify({"results": search_locations(query)})

# ==========================================
# 2. ZERO-DEPENDENCY BUILT-IN FALLBACK
# ==========================================
else:
    from http.server import HTTPServer, SimpleHTTPRequestHandler

    class AirWiseFallbackHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=BASE_DIR, **kwargs)

        def _send_json(self, payload_obj):
            payload = json.dumps(payload_obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/state":
                params = parse_qs(parsed.query)
                requested_city = params.get("city", [None])[0]
                self._send_json(get_airwise_state(requested_city))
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
        app.run(debug=False, use_reloader=False, port=PORT)
    else:
        server_address = ("127.0.0.1", PORT)
        httpd = HTTPServer(server_address, AirWiseFallbackHandler)
        threading.Timer(1.0, webbrowser.open, args=(URL,)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped. Goodbye!")
            httpd.server_close()

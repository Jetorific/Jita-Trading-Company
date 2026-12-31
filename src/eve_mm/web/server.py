"""HTTP server for the web dashboard.

Thin plumbing layer: routes HTTP requests to `WebApp` methods and serves the
single-file frontend from `static/`. Uses the stdlib `ThreadingHTTPServer` so the
project stays dependency-free (no Flask/FastAPI).

Endpoints
---------
GET  /                 -> static/index.html (the dashboard UI)
GET  /api/status       -> config summary, live gate, kill switch, recording counts
GET  /api/strategies   -> available strategies + param schemas
GET  /api/jobs         -> recent jobs
GET  /api/jobs/<id>    -> one job's status/result (poll this for async ops)
GET  /api/audit?lines=N-> recent audit-log entries
POST /api/scan         -> {regions?, strategies?, refresh?}        -> {job_id}
POST /api/paper        -> {regions?, strategies?, starting_cash?, fill_model?} -> {job_id}
POST /api/backtest     -> {strategy, source?, ...}                 -> {job_id}
POST /api/killswitch   -> {value: bool}                            -> {kill_switch, ...}
"""
from __future__ import annotations

import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from .app import WebApp

log = logging.getLogger("eve_mm.web.server")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8777


class DashboardHandler(BaseHTTPRequestHandler):
    """Routes requests to the shared WebApp (available as `self.server.app`)."""

    server: ThreadingHTTPServer  # has an `.app` attribute (set in run_web)

    # --- GET ---------------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                self._serve_static("index.html", "text/html; charset=utf-8")
            elif path == "/api/status":
                self._json(self.server.app.status())
            elif path == "/api/strategies":
                self._json(self.server.app.strategies())
            elif path == "/api/jobs":
                self._json({"jobs": self.server.app.list_jobs()})
            elif path.startswith("/api/jobs/"):
                job_id = path.rsplit("/", 1)[-1]
                result = self.server.app.get_job(job_id)
                if result is None:
                    self._json({"error": "job not found"}, status=404)
                else:
                    self._json(result)
            elif path == "/api/audit":
                lines = int(parse_qs(parsed.query).get("lines", ["100"])[0])
                self._json({"entries": self.server.app.audit(lines)})
            else:
                self._json({"error": "not found"}, status=404)
        except Exception as e:  # noqa: BLE001 - never let a handler kill the server
            log.exception("GET %s failed", path)
            self._json({"error": str(e)}, status=500)

    # --- POST --------------------------------------------------------------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()
            if path == "/api/scan":
                self._json({"job_id": self.server.app.start_scan(body)}, status=202)
            elif path == "/api/paper":
                self._json({"job_id": self.server.app.start_paper(body)}, status=202)
            elif path == "/api/backtest":
                self._json({"job_id": self.server.app.start_backtest(body)}, status=202)
            elif path == "/api/killswitch":
                self._json(self.server.app.set_killswitch(bool(body.get("value", False))))
            else:
                self._json({"error": "not found"}, status=404)
        except Exception as e:  # noqa: BLE001
            log.exception("POST %s failed", path)
            self._json({"error": str(e)}, status=500)

    # --- helpers -----------------------------------------------------------
    def _json(self, data, status=200):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _serve_static(self, filename: str, content_type: str):
        filepath = os.path.join(STATIC_DIR, filename)
        if not os.path.isfile(filepath):
            self._json({"error": "not found"}, status=404)
            return
        with open(filepath, "rb") as f:
            payload = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            return {}

    def log_message(self, fmt, *args):
        # Route access logs through the app logger instead of raw stderr.
        log.info("%s - %s", self.address_string(), fmt % args)


def run_web(config_path: str = "config/config.json",
            host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    """Create the WebApp, bind the server, and serve until Ctrl-C."""
    from ..logging_setup import setup_logging
    setup_logging()
    app = WebApp(config_path=config_path)
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    server.app = app
    url = f"http://{host}:{port}"
    log.info("web dashboard listening on %s", url)
    print(f"Web dashboard: {url}  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()
        app.db.close()
    return 0
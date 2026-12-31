import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from eve_mm.web.app import WebApp
from eve_mm.web.server import DashboardHandler


class TestServerIntegration(unittest.TestCase):
    """Starts a real ThreadingHTTPServer on a free port and hits it over HTTP."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.tmpdir, "config.json")
        with open(self.config_path, "w") as f:
            json.dump({"regions": [10000002], "live_trading": {"enabled": False}}, f)
        self.app = WebApp(
            config_path=self.config_path,
            db_path=os.path.join(self.tmpdir, "market.db"),
            universe_path=os.path.join(self.tmpdir, "universe.json"),
            audit_path=os.path.join(self.tmpdir, "audit.log"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), DashboardHandler)
        self.server.app = self.app
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        time.sleep(0.05)  # let serve_forever start accepting

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.app.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read())

    def _post(self, path, data):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(url, data=json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())

    def test_status_endpoint(self):
        status, data = self._get("/api/status")
        self.assertEqual(status, 200)
        self.assertIn("live_trading_allowed", data)
        self.assertFalse(data["live_trading_allowed"])
        self.assertEqual(data["regions"], [10000002])

    def test_strategies_endpoint(self):
        status, data = self._get("/api/strategies")
        self.assertEqual(status, 200)
        self.assertIn("spread_capture", data)
        self.assertIn("param_schema", data["spread_capture"])

    def test_jobs_list_endpoint(self):
        status, data = self._get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertIn("jobs", data)
        self.assertIsInstance(data["jobs"], list)

    def test_audit_endpoint_empty(self):
        status, data = self._get("/api/audit")
        self.assertEqual(status, 200)
        self.assertEqual(data["entries"], [])

    def test_404_for_unknown_path(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/does-not-exist")
        self.assertEqual(ctx.exception.code, 404)

    def test_killswitch_endpoint(self):
        status, data = self._post("/api/killswitch", {"value": True})
        self.assertEqual(status, 200)
        self.assertTrue(data["kill_switch"])
        self.assertFalse(data["live_trading_allowed"])

    def test_backtest_job_flow_over_http(self):
        # POST /api/backtest (synthetic) -> 202 + job_id -> poll /api/jobs/<id>
        status, data = self._post("/api/backtest", {
            "strategy": "spread_capture", "source": "synthetic",
            "steps": 5, "seed": 1, "type_ids": [34]})
        self.assertEqual(status, 202)
        job_id = data["job_id"]

        job = None
        for _ in range(100):  # up to ~5s
            _status, job = self._get(f"/api/jobs/{job_id}")
            if job["status"] in ("done", "error"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "done")
        self.assertIn("total_pnl", job["result"])
        self.assertEqual(job["result"]["strategy_name"], "spread_capture")

    def test_backtest_missing_strategy_returns_500(self):
        # start_backtest raises ValueError for a missing strategy; the handler
        # catches it and returns a 500 JSON error.
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post("/api/backtest", {"source": "synthetic"})
        self.assertEqual(ctx.exception.code, 500)

    def test_index_html_is_served(self):
        # GET / serves the single-file dashboard frontend.
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url, timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("text/html", r.headers.get("Content-Type", ""))
            body = r.read().decode("utf-8")
        self.assertIn("Jita Trading Company", body)
        self.assertIn("/api/status", body)  # the frontend must wire up the API

    def test_index_html_alias(self):
        url = f"http://127.0.0.1:{self.port}/index.html"
        with urllib.request.urlopen(url, timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_audit_lines_param(self):
        # Write a couple of audit entries, then check ?lines= filtering.
        with open(self.app.audit_path, "w") as f:
            f.write('{"decision": "approved"}\n{"decision": "rejected"}\n')
        _status, data = self._get("/api/audit?lines=1")
        self.assertEqual(len(data["entries"]), 1)
        self.assertEqual(data["entries"][0]["decision"], "rejected")


if __name__ == "__main__":
    unittest.main()
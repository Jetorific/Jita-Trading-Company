import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from eve_mm.web.app import WebApp, serialize_opp, serialize_backtest_result
from eve_mm.strategies.base import Opportunity
from eve_mm.engine.backtest import BacktestResult
from tests.helpers import make_book, make_snapshot


def _wait(mgr, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = mgr.get(job_id)
        if job is not None and job.status in ("done", "error"):
            return job
        time.sleep(0.01)
    raise TimeoutError(f"job {job_id} did not finish within {timeout}s")


class TestSerialization(unittest.TestCase):
    def test_serialize_opp(self):
        opp = Opportunity(strategy="spread_capture", type_id=34, region_id=10000002,
                          action="buy", price=100.0, volume=10,
                          est_margin_pct=0.05, est_profit_isk=50.0, rationale="r")
        d = serialize_opp(opp, {34: "Tritanium"})
        self.assertEqual(d["type_name"], "Tritanium")
        self.assertEqual(d["action"], "buy")
        self.assertEqual(d["price"], 100.0)
        self.assertEqual(d["volume"], 10)

    def test_serialize_opp_unknown_type_falls_back_to_id(self):
        opp = Opportunity(strategy="s", type_id=999, region_id=1, action="sell",
                          price=1.0, volume=1, est_margin_pct=0.0,
                          est_profit_isk=0.0, rationale="")
        self.assertEqual(serialize_opp(opp, {})["type_name"], "#999")

    def test_serialize_backtest_result_inf_profit_factor_becomes_null(self):
        result = BacktestResult(
            strategy_name="test", initial_cash=1000, final_equity=1100,
            total_pnl=100, total_return_pct=0.1, num_trades=5, num_round_trips=2,
            win_rate=0.5, max_drawdown=50, max_drawdown_pct=0.05,
            profit_factor=float("inf"), equity_curve=[(0, 1000), (1, 1100)],
            trades=[{"action": "buy"}])
        d = serialize_backtest_result(result)
        self.assertIsNone(d["profit_factor"])  # inf is not JSON-serializable
        self.assertEqual(d["equity_curve"][0], {"ts": 0, "equity": 1000})

    def test_serialize_backtest_result_finite_profit_factor(self):
        result = BacktestResult(
            strategy_name="test", initial_cash=1000, final_equity=1100,
            total_pnl=100, total_return_pct=0.1, num_trades=5, num_round_trips=2,
            win_rate=0.5, max_drawdown=50, max_drawdown_pct=0.05,
            profit_factor=2.5, equity_curve=[], trades=[])
        self.assertEqual(serialize_backtest_result(result)["profit_factor"], 2.5)


class TestWebApp(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.tmpdir, "config.json")
        with open(self.config_path, "w") as f:
            json.dump({
                "regions": [10000002],
                "live_trading": {"enabled": False},
                "risk": {"kill_switch": False, "max_isk_per_item": 12345},
                "fees": {"broker_fee_pct": 0.03, "sales_tax_pct": 0.02},
            }, f)
        self.app = WebApp(
            config_path=self.config_path,
            db_path=os.path.join(self.tmpdir, "market.db"),
            universe_path=os.path.join(self.tmpdir, "universe.json"),
            audit_path=os.path.join(self.tmpdir, "audit.log"))

    def tearDown(self):
        self.app.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # --- no-network methods ---
    def test_status_reflects_config(self):
        s = self.app.status()
        self.assertEqual(s["regions"], [10000002])
        self.assertFalse(s["live_enabled"])
        self.assertFalse(s["kill_switch"])
        self.assertFalse(s["live_trading_allowed"])
        self.assertAlmostEqual(s["fees"]["broker_fee_pct"], 0.03)
        self.assertEqual(s["risk"]["max_isk_per_item"], 12345)

    def test_strategies_lists_builtins(self):
        s = self.app.strategies()
        for name in ("spread_capture", "regional_arb", "buy_order_fill"):
            self.assertIn(name, s)
        self.assertIn("param_schema", s["spread_capture"])
        self.assertIn("description", s["spread_capture"])
        # The whole payload must be JSON-serializable (type objects -> strings).
        json.dumps(s)
        # param types are serialized as strings, not Python type objects
        self.assertEqual(s["spread_capture"]["param_schema"]["min_spread_pct"]["type"], "float")

    def test_set_killswitch_persists_to_config(self):
        r = self.app.set_killswitch(True)
        self.assertTrue(r["kill_switch"])
        self.assertFalse(r["live_trading_allowed"])  # live.enabled is False
        with open(self.config_path) as f:
            self.assertTrue(json.load(f)["risk"]["kill_switch"])

    def test_audit_empty_when_no_log(self):
        self.assertEqual(self.app.audit(), [])

    def test_audit_parses_entries_and_keeps_bad_lines(self):
        with open(self.app.audit_path, "w") as f:
            f.write(json.dumps({"action": "buy", "type_id": 34}) + "\n")
            f.write("not-json\n")
        entries = self.app.audit()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["action"], "buy")
        self.assertIn("raw", entries[1])

    # --- backtest (synthetic source = no network) ---
    def test_start_backtest_synthetic(self):
        job_id = self.app.start_backtest({
            "strategy": "spread_capture", "source": "synthetic",
            "steps": 10, "seed": 1, "type_ids": [34, 35]})
        job = _wait(self.app.jobs, job_id)
        self.assertEqual(job.status, "done")
        self.assertEqual(job.result["strategy_name"], "spread_capture")
        self.assertIn("total_pnl", job.result)
        self.assertIn("equity_curve", job.result)

    def test_start_backtest_requires_strategy(self):
        with self.assertRaises(ValueError):
            self.app.start_backtest({"source": "synthetic"})

    # --- scan / paper (run_strategies mocked = no network) ---
    def test_start_scan_mocked(self):
        opp = Opportunity(strategy="test", type_id=34, region_id=10000002,
                          action="buy", price=100.0, volume=10,
                          est_margin_pct=0.05, est_profit_isk=50.0, rationale="r")
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        snaps = {10000002: make_snapshot(10000002, {34: book})}
        with mock.patch("eve_mm.web.app.run_strategies") as m_rs, \
             mock.patch("eve_mm.web.app.resolve_names") as m_rn:
            m_rs.return_value = (snaps, mock.Mock(), [opp])
            m_rn.return_value = {34: "Tritanium"}
            job = _wait(self.app.jobs, self.app.start_scan({}))
        self.assertEqual(job.status, "done")
        self.assertEqual(len(job.result["opportunities"]), 1)
        o = job.result["opportunities"][0]
        self.assertEqual(o["type_name"], "Tritanium")
        self.assertEqual(o["action"], "buy")

    def test_start_paper_mocked(self):
        opp = Opportunity(strategy="test", type_id=34, region_id=10000002,
                          action="buy", price=100.0, volume=10,
                          est_margin_pct=0.05, est_profit_isk=50.0, rationale="r")
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        snaps = {10000002: make_snapshot(10000002, {34: book})}
        with mock.patch("eve_mm.web.app.run_strategies") as m_rs, \
             mock.patch("eve_mm.web.app.resolve_names") as m_rn:
            m_rs.return_value = (snaps, mock.Mock(), [opp])
            m_rn.return_value = {34: "Tritanium"}
            job = _wait(self.app.jobs,
                        self.app.start_paper({"starting_cash": 1_000_000,
                                               "fill_model": "competitive"}))
        self.assertEqual(job.status, "done")
        self.assertEqual(job.result["stats"]["scanned"], 1)
        self.assertIn("cash", job.result["portfolio"])

    # --- job polling ---
    def test_get_job_and_list(self):
        job_id = self.app.start_backtest({"strategy": "spread_capture",
                                           "source": "synthetic", "steps": 5,
                                           "seed": 2, "type_ids": [34]})
        _wait(self.app.jobs, job_id)
        fetched = self.app.get_job(job_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["id"], job_id)
        self.assertIsNone(self.app.get_job("nonexistent"))
        self.assertGreaterEqual(len(self.app.list_jobs()), 1)


if __name__ == "__main__":
    unittest.main()
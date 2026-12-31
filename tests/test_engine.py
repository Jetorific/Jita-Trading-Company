import json
import os
import tempfile
import unittest

from eve_mm.config import Config
from eve_mm.engine.portfolio import Portfolio
from eve_mm.engine.risk import RiskManager
from eve_mm.engine.paper import PaperBroker
from eve_mm.engine.executor import LiveExecutor, LiveTradingDisabled
from eve_mm.strategies.base import Opportunity
from tests.helpers import make_book, make_snapshot
from unittest import mock


def make_opp(action="buy", type_id=34, region_id=10000002, price=100.0,
             volume=10, strategy="test"):
    return Opportunity(strategy=strategy, type_id=type_id, region_id=region_id,
                       action=action, price=price, volume=volume,
                       est_margin_pct=0.05, est_profit_isk=50.0, rationale="test")


class TestPortfolio(unittest.TestCase):
    def test_buy_updates_position_and_cash(self):
        p = Portfolio(broker_fee=0.02, sales_tax=0.015, cash=10_000)
        cost = p.apply_buy(34, 10000002, 10, 100)  # 1000 + 2% fee = 1020
        self.assertAlmostEqual(cost, 1020)
        self.assertAlmostEqual(p.cash, 10_000 - 1020)
        pos = p.position(34, 10000002)
        self.assertEqual(pos.volume, 10)
        self.assertAlmostEqual(pos.avg_cost, 102)  # 1020 / 10

    def test_sell_realizes_pnl(self):
        p = Portfolio(broker_fee=0.02, sales_tax=0.015, cash=10_000)
        p.apply_buy(34, 10000002, 10, 100)        # cost basis 102/unit
        net = p.apply_sell(34, 10000002, 10, 120)  # 1200 - 3.5% = 1158
        self.assertAlmostEqual(net, 1200 * (1 - 0.015 - 0.02))
        self.assertAlmostEqual(p.realized_pnl, net - 1020)
        self.assertEqual(p.position(34, 10000002).volume, 0)

    def test_exposure(self):
        p = Portfolio(cash=100_000)
        p.apply_buy(34, 10000002, 10, 100)   # 1020
        p.apply_buy(35, 10000043, 5, 200)    # 1020
        self.assertAlmostEqual(p.total_exposure(), 2040)
        self.assertAlmostEqual(p.region_exposure(10000002), 1020)


class TestRisk(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.audit = tempfile.NamedTemporaryFile(delete=False, suffix=".log")
        self.audit.close()
        self.risk = RiskManager(self.cfg, audit_path=self.audit.name)
        self.portfolio = Portfolio(cash=1_000_000_000)

    def tearDown(self):
        os.unlink(self.audit.name)

    def test_approves_small_order(self):
        d = self.risk.check(make_opp(volume=10, price=100), self.portfolio)
        self.assertTrue(d.approved)
        self.assertEqual(d.reasons, [])

    def test_rejects_over_per_item_cap(self):
        self.cfg.risk.max_isk_per_item = 500  # notional 10*100=1000 > 500
        d = self.risk.check(make_opp(volume=10, price=100), self.portfolio)
        self.assertFalse(d.approved)
        self.assertTrue(any("max_isk_per_item" in r for r in d.reasons))

    def test_rejects_over_exposure_cap(self):
        self.cfg.risk.max_total_exposure = 500
        d = self.risk.check(make_opp(volume=10, price=100), self.portfolio)
        self.assertFalse(d.approved)

    def test_rejects_too_many_orders_per_type(self):
        self.cfg.risk.max_orders_per_type = 2
        d = self.risk.check(make_opp(), self.portfolio, open_orders_by_type={34: 2})
        self.assertFalse(d.approved)
        self.assertTrue(any("orders" in r for r in d.reasons))

    def test_kill_switch_blocks_live_only(self):
        self.cfg.risk.kill_switch = True
        # paper still allowed
        self.assertTrue(self.risk.check(make_opp(), self.portfolio, live=False).approved)
        # live blocked
        d = self.risk.check(make_opp(), self.portfolio, live=True)
        self.assertFalse(d.approved)
        self.assertTrue(any("kill-switch" in r for r in d.reasons))

    def test_price_bounds(self):
        self.cfg.risk.min_buy_price = 200
        d = self.risk.check(make_opp(action="buy", price=100), self.portfolio)
        self.assertFalse(d.approved)

    def test_region_budget(self):
        self.cfg.risk.per_region_budget = {"10000002": 500}
        d = self.risk.check(make_opp(region_id=10000002, volume=10, price=100),
                            self.portfolio)
        self.assertFalse(d.approved)
        # a region without a budget is unconstrained
        d2 = self.risk.check(make_opp(region_id=10000043, volume=10, price=100),
                             self.portfolio)
        self.assertTrue(d2.approved)

    def test_audit_log_written(self):
        opp = make_opp()
        d = self.risk.check(opp, self.portfolio)
        self.risk.log(opp, d, mode="paper")
        with open(self.audit.name) as f:
            entry = json.loads(f.readline())
        self.assertEqual(entry["type_id"], 34)
        self.assertTrue(entry["approved"])
        self.assertEqual(entry["mode"], "paper")


class TestPaperBroker(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.portfolio = Portfolio(cash=1_000_000_000)
        self.risk = RiskManager(self.cfg, audit_path=tempfile.mktemp(suffix=".log"))
        # book: bid 100, ask 110 for type 34 in region 10000002
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        self.snaps = {10000002: make_snapshot(10000002, {34: book})}

    def test_competitive_model_fills_at_touch(self):
        broker = PaperBroker(self.portfolio, self.risk, fill_model="competitive")
        opp = make_opp(action="buy", price=100, volume=10)
        results, stats = broker.process([opp], self.snaps)
        self.assertEqual(stats.filled, 1)
        self.assertTrue(results[0].filled)
        self.assertGreater(self.portfolio.position(34, 10000002).volume, 0)

    def test_match_model_does_not_fill_touch_buy(self):
        # buy at best_bid (100) does NOT match an ask (110) under "match" model
        broker = PaperBroker(self.portfolio, self.risk, fill_model="match")
        opp = make_opp(action="buy", price=100, volume=10)
        results, stats = broker.process([opp], self.snaps)
        self.assertEqual(stats.filled, 0)
        self.assertFalse(results[0].filled)

    def test_rejected_order_not_filled(self):
        self.cfg.risk.max_isk_per_item = 100  # notional 1000 > 100
        broker = PaperBroker(self.portfolio, self.risk)
        opp = make_opp(action="buy", price=100, volume=10)
        results, stats = broker.process([opp], self.snaps)
        self.assertEqual(stats.rejected, 1)
        self.assertEqual(stats.filled, 0)

    def test_no_book_no_fill(self):
        broker = PaperBroker(self.portfolio, self.risk)
        opp = make_opp(type_id=999, region_id=10000002)  # type not in book
        results, stats = broker.process([opp], self.snaps)
        self.assertEqual(stats.filled, 0)


class TestLiveExecutor(unittest.TestCase):
    def test_refuses_when_disabled(self):
        cfg = Config()
        cfg.live.enabled = False
        client = mock.Mock()
        ex = LiveExecutor(client, Portfolio(), RiskManager(cfg), cfg, character_id=1)
        with self.assertRaises(LiveTradingDisabled):
            ex.execute([make_opp()])
        client.place_order.assert_not_called()

    def test_refuses_when_kill_switch_on(self):
        cfg = Config()
        cfg.live.enabled = True
        cfg.risk.kill_switch = True
        client = mock.Mock()
        ex = LiveExecutor(client, Portfolio(), RiskManager(cfg), cfg, character_id=1)
        with self.assertRaises(LiveTradingDisabled):
            ex.execute([make_opp()])

    def test_places_order_when_enabled_and_approved(self):
        cfg = Config()
        cfg.live.enabled = True
        cfg.risk.kill_switch = False
        client = mock.Mock()
        client.place_order.return_value = {"order_id": 42}
        ex = LiveExecutor(client, Portfolio(cash=1e9), RiskManager(cfg, audit_path=tempfile.mktemp()),
                          cfg, character_id=1)
        results = ex.execute([make_opp(volume=10, price=100)])
        self.assertTrue(results[0].placed)
        self.assertEqual(results[0].order_id, 42)
        client.place_order.assert_called_once()

    def test_risk_rejection_blocks_placement(self):
        cfg = Config()
        cfg.live.enabled = True
        cfg.risk.max_isk_per_item = 100
        client = mock.Mock()
        ex = LiveExecutor(client, Portfolio(cash=1e9), RiskManager(cfg, audit_path=tempfile.mktemp()),
                          cfg, character_id=1)
        results = ex.execute([make_opp(volume=10, price=100)])
        self.assertFalse(results[0].placed)
        client.place_order.assert_not_called()


if __name__ == "__main__":
    unittest.main()
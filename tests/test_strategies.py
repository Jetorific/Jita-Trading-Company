import unittest

from eve_mm.config import Config
from eve_mm.esi.models import TypeInfo
from eve_mm.strategies import (
    get_strategy, available_strategies, round_trip_margin, StrategyContext,
)
from tests.helpers import make_book, make_snapshot, make_universe


def make_ctx(snapshots, params=None, fees=(0.02, 0.015), types=None):
    cfg = Config()
    cfg.fees.broker_fee_pct, cfg.fees.sales_tax_pct = fees
    universe = make_universe(types or {})
    return StrategyContext(config=cfg, universe=universe,
                           snapshots=snapshots, params=params or {})


class TestRegistry(unittest.TestCase):
    def test_all_strategies_registered(self):
        names = available_strategies()
        for expected in ("spread_capture", "regional_arb", "buy_order_fill"):
            self.assertIn(expected, names)

    def test_get_strategy_merges_params(self):
        s = get_strategy("spread_capture", {"min_spread_pct": 0.5})
        self.assertEqual(s.params["min_spread_pct"], 0.5)
        self.assertEqual(s.params["min_depth"], 100)  # default retained

    def test_unknown_strategy_raises(self):
        with self.assertRaises(KeyError):
            get_strategy("nope")


class TestRoundTripMargin(unittest.TestCase):
    def test_basic(self):
        # buy 100 (+2% fee) -> sell 110 (-1.5% tax -2% fee)
        margin, profit = round_trip_margin(100, 110, 0.02, 0.015)
        cost = 100 * 1.02          # 102
        rev = 110 * (1 - 0.015 - 0.02)  # 106.15
        self.assertAlmostEqual(profit, rev - cost)
        self.assertAlmostEqual(margin, (rev - cost) / cost)

    def test_haul_cost_reduces_margin(self):
        m_no_haul, _ = round_trip_margin(100, 110, 0.02, 0.015)
        m_haul, _ = round_trip_margin(100, 110, 0.02, 0.015, haul_cost=5)
        self.assertLess(m_haul, m_no_haul)

    def test_loss_when_sell_below_cost(self):
        margin, profit = round_trip_margin(100, 90, 0.02, 0.015)
        self.assertLess(margin, 0)
        self.assertLess(profit, 0)

    def test_zero_buy_price(self):
        margin, profit = round_trip_margin(0, 100, 0.02, 0.015)
        self.assertEqual((margin, profit), (0.0, 0.0))


class TestSpreadCapture(unittest.TestCase):
    def test_wide_spread_emits_pair(self):
        book = make_book(34, 10000002, bids=[(100, 200)], asks=[(110, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_spread_pct": 0.02,
                                                  "max_position_isk": 1_000_000})
        opps = get_strategy("spread_capture", ctx.params).scan(ctx)
        self.assertEqual(len(opps), 2)
        buys = [o for o in opps if o.action == "buy"]
        sells = [o for o in opps if o.action == "sell"]
        self.assertEqual(buys[0].price, 100)
        self.assertEqual(sells[0].price, 110)
        self.assertEqual(buys[0].metadata["pair_id"], sells[0].metadata["pair_id"])
        self.assertGreater(buys[0].est_margin_pct, 0)

    def test_narrow_spread_skipped(self):
        book = make_book(34, 10000002, bids=[(100, 200)], asks=[(100.5, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_spread_pct": 0.02})
        opps = get_strategy("spread_capture").scan(ctx)
        self.assertEqual(opps, [])

    def test_low_depth_skipped(self):
        book = make_book(34, 10000002, bids=[(100, 5)], asks=[(110, 5)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_spread_pct": 0.02,
                                                  "min_depth": 100})
        opps = get_strategy("spread_capture").scan(ctx)
        self.assertEqual(opps, [])

    def test_bait_spread_filtered_by_max(self):
        # bid=1, ask=1.2M is a ~200% spread (bait/scam) — max_spread_pct should reject it
        book = make_book(34, 10000002, bids=[(1, 200)], asks=[(1_200_000, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_spread_pct": 0.0,
                                                  "max_spread_pct": 0.5})
        opps = get_strategy("spread_capture").scan(ctx)
        self.assertEqual(opps, [])

    def test_unprofitable_after_fees_skipped(self):
        # tiny spread that vanishes after 2%+1.5% fees
        book = make_book(34, 10000002, bids=[(100, 200)], asks=[(101, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_spread_pct": 0.0})
        opps = get_strategy("spread_capture").scan(ctx)
        self.assertEqual(opps, [])


class TestRegionalArb(unittest.TestCase):
    def test_cross_region_gap_emits_pair(self):
        book_a = make_book(34, 10000002, bids=[(95, 200)], asks=[(100, 200)])
        book_b = make_book(34, 10000043, bids=[(120, 200)], asks=[(130, 200)])
        snaps = {10000002: make_snapshot(10000002, {34: book_a}),
                 10000043: make_snapshot(10000043, {34: book_b})}
        ctx = make_ctx(snaps, params={"min_margin_pct": 0.05,
                                      "max_position_isk": 1_000_000})
        opps = get_strategy("regional_arb").scan(ctx)
        self.assertEqual(len(opps), 2)
        buy = next(o for o in opps if o.action == "buy")
        sell = next(o for o in opps if o.action == "sell")
        self.assertEqual(buy.region_id, 10000002)
        self.assertEqual(sell.region_id, 10000043)
        self.assertEqual(buy.price, 100)
        self.assertEqual(sell.price, 120)
        self.assertGreater(buy.est_margin_pct, 0.05)

    def test_no_gap_below_threshold(self):
        book_a = make_book(34, 10000002, bids=[(95, 200)], asks=[(100, 200)])
        book_b = make_book(34, 10000043, bids=[(101, 200)], asks=[(105, 200)])
        snaps = {10000002: make_snapshot(10000002, {34: book_a}),
                 10000043: make_snapshot(10000043, {34: book_b})}
        ctx = make_ctx(snaps, params={"min_margin_pct": 0.05})
        opps = get_strategy("regional_arb").scan(ctx)
        self.assertEqual(opps, [])

    def test_haul_cost_can_kill_arb(self):
        types = {34: TypeInfo(type_id=34, name="Tritanium", volume=1.0)}
        # gross spread 100 -> 110 (~10%): profitable before haul, lossy after 5/m3
        book_a = make_book(34, 10000002, bids=[(95, 200)], asks=[(100, 200)])
        book_b = make_book(34, 10000043, bids=[(110, 200)], asks=[(115, 200)])
        snaps = {10000002: make_snapshot(10000002, {34: book_a}),
                 10000043: make_snapshot(10000043, {34: book_b})}
        # without haul: small profit; with haul cost 5/m3: loss
        ctx0 = make_ctx(snaps, params={"min_margin_pct": 0.0, "haul_cost_per_m3": 0.0},
                        types=types)
        ctx1 = make_ctx(snaps, params={"min_margin_pct": 0.0, "haul_cost_per_m3": 5.0},
                        types=types)
        opps0 = get_strategy("regional_arb", ctx0.params).scan(ctx0)
        opps1 = get_strategy("regional_arb", ctx1.params).scan(ctx1)
        self.assertGreater(len(opps0), 0)
        self.assertEqual(len(opps1), 0)


class TestBuyOrderFill(unittest.TestCase):
    def test_strong_demand_profitable(self):
        # region has a strong bid at 120 (depth 200); cheapest ask is 100 in same region
        book = make_book(34, 10000002, bids=[(120, 200)], asks=[(100, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_margin_pct": 0.03,
                                                  "min_bid_depth": 50,
                                                  "max_position_isk": 1_000_000})
        opps = get_strategy("buy_order_fill").scan(ctx)
        self.assertEqual(len(opps), 2)
        buy = next(o for o in opps if o.action == "buy")
        sell = next(o for o in opps if o.action == "sell")
        self.assertEqual(buy.price, 100)   # source at the ask
        self.assertEqual(sell.price, 120)  # fill the bid
        self.assertGreater(sell.est_margin_pct, 0.03)

    def test_weak_demand_skipped(self):
        book = make_book(34, 10000002, bids=[(120, 10)], asks=[(100, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap}, params={"min_bid_depth": 50})
        opps = get_strategy("buy_order_fill").scan(ctx)
        self.assertEqual(opps, [])

    def test_sources_from_cheapest_region(self):
        # sell-region bid 120; cheap ask (90) lives in a different region
        book_sell = make_book(34, 10000002, bids=[(120, 200)], asks=[(115, 200)])
        book_cheap = make_book(34, 10000043, bids=[(80, 200)], asks=[(90, 200)])
        snaps = {10000002: make_snapshot(10000002, {34: book_sell}),
                 10000043: make_snapshot(10000043, {34: book_cheap})}
        ctx = make_ctx(snaps, params={"min_margin_pct": 0.03, "max_position_isk": 1_000_000})
        opps = get_strategy("buy_order_fill").scan(ctx)
        buy = next(o for o in opps if o.action == "buy")
        self.assertEqual(buy.region_id, 10000043)  # sourced from the cheap region
        self.assertEqual(buy.price, 90)


if __name__ == "__main__":
    unittest.main()
import unittest

from eve_mm.config import Config
from eve_mm.engine.portfolio import Portfolio
from eve_mm.esi.models import TypeInfo
from eve_mm.strategies import (
    get_strategy, available_strategies, round_trip_margin, StrategyContext,
)
from tests.helpers import make_book, make_snapshot, make_universe


def make_ctx(snapshots, params=None, fees=(0.02, 0.015), types=None, portfolio=None):
    cfg = Config()
    cfg.fees.broker_fee_pct, cfg.fees.sales_tax_pct = fees
    universe = make_universe(types or {})
    return StrategyContext(config=cfg, universe=universe,
                           snapshots=snapshots, params=params or {},
                           portfolio=portfolio)


def portfolio_holding(type_id, region_id, volume, price=100.0):
    """A Portfolio with `volume` units of (type_id, region_id) bought at `price`."""
    p = Portfolio(broker_fee=0.02, sales_tax=0.015, cash=1_000_000_000)
    if volume > 0:
        p.apply_buy(type_id, region_id, volume, price)
    return p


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


class TestInventoryAwareRepricing(unittest.TestCase):
    """spread_capture's inventory_skew shifts quotes based on held inventory."""

    def _scan(self, portfolio, inventory_skew):
        book = make_book(34, 10000002, bids=[(100, 200)], asks=[(110, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx = make_ctx({10000002: snap},
                       params={"min_spread_pct": 0.02, "max_position_isk": 1_000_000,
                               "inventory_skew": inventory_skew},
                       portfolio=portfolio)
        opps = get_strategy("spread_capture", ctx.params).scan(ctx)
        buy = next(o for o in opps if o.action == "buy")
        sell = next(o for o in opps if o.action == "sell")
        return buy, sell

    def test_skew_zero_quotes_at_touch_even_with_inventory(self):
        # default behaviour: inventory present but skew=0 -> no shift
        buy, sell = self._scan(portfolio_holding(34, 10000002, 5000), 0.0)
        self.assertEqual(buy.price, 100)
        self.assertEqual(sell.price, 110)

    def test_skew_shifts_quotes_down_with_inventory(self):
        # ref_volume = 1_000_000/100 = 10_000; pos_frac = 5_000/10_000 = 0.5
        # shift = 0.5 * 0.5 = 0.25 -> buy 75, sell 82.5
        buy, sell = self._scan(portfolio_holding(34, 10000002, 5000), 0.5)
        self.assertAlmostEqual(buy.price, 75.0)
        self.assertAlmostEqual(sell.price, 82.5)

    def test_skew_caps_at_full_position(self):
        # holding >= ref_volume saturates pos_frac at 1.0 -> shift = skew
        buy, sell = self._scan(portfolio_holding(34, 10000002, 20_000), 0.5)
        self.assertAlmostEqual(buy.price, 50.0)   # 100 * (1 - 0.5)
        self.assertAlmostEqual(sell.price, 55.0)  # 110 * (1 - 0.5)

    def test_skew_no_inventory_no_shift(self):
        buy, sell = self._scan(portfolio_holding(34, 10000002, 0), 0.5)
        self.assertEqual(buy.price, 100)
        self.assertEqual(sell.price, 110)

    def test_skew_no_portfolio_no_shift(self):
        # stateless scan (portfolio=None) must not crash and quotes at the touch
        buy, sell = self._scan(None, 0.5)
        self.assertEqual(buy.price, 100)
        self.assertEqual(sell.price, 110)

    def test_skew_preserves_spread_pct_and_margin(self):
        # proportional shift keeps spread_pct and net margin unchanged
        book = make_book(34, 10000002, bids=[(100, 200)], asks=[(110, 200)])
        snap = make_snapshot(10000002, {34: book})
        ctx0 = make_ctx({10000002: snap},
                        params={"min_spread_pct": 0.02, "max_position_isk": 1_000_000,
                                "inventory_skew": 0.0})
        ctx1 = make_ctx({10000002: snap},
                        params={"min_spread_pct": 0.02, "max_position_isk": 1_000_000,
                                "inventory_skew": 0.5},
                        portfolio=portfolio_holding(34, 10000002, 5000))
        o0 = get_strategy("spread_capture", ctx0.params).scan(ctx0)
        o1 = get_strategy("spread_capture", ctx1.params).scan(ctx1)
        m0 = next(o for o in o0 if o.action == "buy").est_margin_pct
        m1 = next(o for o in o1 if o.action == "buy").est_margin_pct
        self.assertAlmostEqual(m0, m1)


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
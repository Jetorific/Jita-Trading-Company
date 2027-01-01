import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from eve_mm.config import Config
from eve_mm.engine.backtest import (
    SyntheticSource, HistorySource, RecordedSource, BacktestEngine, BacktestStep,
    run_backtest, _max_drawdown,
)
from eve_mm.esi.models import PriceHistoryPoint
from eve_mm.market.book import MarketSnapshot
from eve_mm.storage.db import MarketDB
from eve_mm.strategies import get_strategy, Opportunity, Strategy
from tests.helpers import make_book, make_order


# ---- test helpers ----------------------------------------------------------
class FixedSource:
    """A BacktestSource that yields predetermined steps (for deterministic tests)."""
    def __init__(self, steps):
        self._steps = steps  # list of (timestamp, {region_id: {type_id: OrderBook}})

    def steps(self):
        for ts, snapshots in self._steps:
            yield BacktestStep(timestamp=ts, snapshots=snapshots)


def snap(region_id, books):
    return MarketSnapshot(region_id=region_id, books=books, fetched_at=0.0,
                          order_count=sum(len(b.buys) + len(b.sells) for b in books.values()))


def low_threshold_strategy():
    """spread_capture with thresholds loose enough to fire on simple test books."""
    return get_strategy("spread_capture", {
        "min_spread_pct": 0.0, "max_spread_pct": 10.0, "min_depth": 1,
        "max_position_isk": 1_000_000, "max_opportunities": 10})


class AggressiveBuy(Strategy):
    """Test strategy: emits a BUY one tick ABOVE the best ask, i.e. crossing the
    spread, so the immediate fill models price it with/without improvement."""
    name = "aggressive_buy"

    def scan(self, ctx):
        opps = []
        for region_id, snap in ctx.snapshots.items():
            for type_id, book in snap.books.items():
                if book.best_ask is None:
                    continue
                price = book.best_ask + 1.0
                opps.append(Opportunity(
                    strategy=self.name, type_id=type_id, region_id=region_id,
                    action="buy", price=price, volume=100,
                    est_margin_pct=0.0, est_profit_isk=0.0))
        return opps


# ---- tests -----------------------------------------------------------------
class TestFillModels(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.strat = low_threshold_strategy()

    def test_competitive_fills_touch(self):
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        source = FixedSource([(0, {10000002: snap(10000002, {34: book})})])
        r = run_backtest(self.strat, source, self.cfg, fill_model="competitive")
        self.assertGreater(r.num_trades, 0)  # buy@100 and sell@110 both fill

    def test_match_does_not_fill_touch(self):
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        source = FixedSource([(0, {10000002: snap(10000002, {34: book})})])
        r = run_backtest(self.strat, source, self.cfg, fill_model="match")
        self.assertEqual(r.num_trades, 0)  # buy@100 can't match ask@110

    def test_resting_fills_when_market_moves_through(self):
        # step 0: bid 100 / ask 110 -> buy@100 rests (ask 110 > 100, no fill)
        # step 1: ask drops to 99 <= 100 -> resting buy fills
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        book1 = make_book(34, 10000002, bids=[(95, 500)], asks=[(99, 500)])
        source = FixedSource([
            (0, {10000002: snap(10000002, {34: book0})}),
            (1, {10000002: snap(10000002, {34: book1})}),
        ])
        r = run_backtest(self.strat, source, self.cfg, fill_model="resting")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertGreater(len(buys), 0)
        self.assertEqual(buys[0]["price"], 100)  # filled at the resting price

    def test_resting_does_not_fill_when_market_moves_away(self):
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        book1 = make_book(34, 10000002, bids=[(100, 500)], asks=[(120, 500)])  # ask stays high
        source = FixedSource([
            (0, {10000002: snap(10000002, {34: book0})}),
            (1, {10000002: snap(10000002, {34: book1})}),
        ])
        r = run_backtest(self.strat, source, self.cfg, fill_model="resting")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertEqual(len(buys), 0)  # ask never dropped to the resting buy

    def test_invalid_fill_model_raises(self):
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        source = FixedSource([(0, {10000002: snap(10000002, {34: book})})])
        with self.assertRaises(ValueError):
            BacktestEngine(self.strat, source, self.cfg, fill_model="bogus")


class TestQueueFillModel(unittest.TestCase):
    """The 'queue' fill model adds queue-position awareness on top of 'resting'."""

    def setUp(self):
        self.cfg = Config()
        self.strat = low_threshold_strategy()

    def test_queue_runs_end_to_end(self):
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        source = FixedSource([(0, {10000002: snap(10000002, {34: book})})])
        r = run_backtest(self.strat, source, self.cfg, fill_model="queue")
        self.assertEqual(r.strategy_name, "spread_capture")
        self.assertIsInstance(r.equity_curve, list)

    def test_queue_blocked_by_wall_where_resting_fills(self):
        # buy@100 rests; the market crosses (ask -> 99) but a 500-unit wall sits
        # at 100. resting ignores the queue and fills; queue is blocked by it.
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        book1 = make_book(34, 10000002, bids=[(100, 500)], asks=[(99, 500)])
        source = FixedSource([
            (0, {10000002: snap(10000002, {34: book0})}),
            (1, {10000002: snap(10000002, {34: book1})}),
        ])
        r_rest = run_backtest(self.strat, source, self.cfg, fill_model="resting")
        r_queue = run_backtest(self.strat, source, self.cfg, fill_model="queue")
        buys_rest = [t for t in r_rest.trades if t["action"] == "buy"]
        buys_queue = [t for t in r_queue.trades if t["action"] == "buy"]
        self.assertGreater(len(buys_rest), 0)   # resting fills the buy@100
        self.assertEqual(len(buys_queue), 0)    # queue blocked by the 500-unit wall

    def test_queue_fills_once_wall_consumed(self):
        # Same setup, but a third step drains the wall at 100. The order is now
        # at the front of the queue and fills proportionally to the ask depth.
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        book1 = make_book(34, 10000002, bids=[(100, 500)], asks=[(99, 500)])
        book2 = make_book(34, 10000002, bids=[], asks=[(99, 500)])
        source = FixedSource([
            (0, {10000002: snap(10000002, {34: book0})}),
            (1, {10000002: snap(10000002, {34: book1})}),
            (2, {10000002: snap(10000002, {34: book2})}),
        ])
        r = run_backtest(self.strat, source, self.cfg, fill_model="queue")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertGreaterEqual(len(buys), 1)
        self.assertEqual(buys[0]["price"], 100)  # filled at the resting price

    def test_queue_partial_fills_carry_over(self):
        # buy@100 (volume 10_000) fills 500 at step 1 (thin ask side), then the
        # remaining 9_500 at step 2 when more ask depth appears.
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        book1 = make_book(34, 10000002, bids=[], asks=[(99, 500)])
        book2 = make_book(34, 10000002, bids=[], asks=[(99, 10000)])
        source = FixedSource([
            (0, {10000002: snap(10000002, {34: book0})}),
            (1, {10000002: snap(10000002, {34: book1})}),
            (2, {10000002: snap(10000002, {34: book2})}),
        ])
        r = run_backtest(self.strat, source, self.cfg, fill_model="queue")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertEqual(len(buys), 2)                          # two partial fills
        self.assertEqual(buys[0]["volume"], 500)               # step 1: thin ask side
        self.assertEqual(buys[1]["volume"], 9500)              # step 2: the remainder
        self.assertEqual(sum(t["volume"] for t in buys), 10000)  # total = order volume

    def test_queue_fills_no_more_volume_than_resting(self):
        # On synthetic data, the queue model must fill no more total volume than
        # resting — it only adds constraints (queue position + proportional depth).
        source = SyntheticSource(type_ids=[34], steps=20, seed=3)
        r_rest = run_backtest(self.strat, source, self.cfg, fill_model="resting")
        r_queue = run_backtest(self.strat, source, self.cfg, fill_model="queue")
        vol_rest = sum(t["volume"] for t in r_rest.trades)
        vol_queue = sum(t["volume"] for t in r_queue.trades)
        self.assertLessEqual(vol_queue, vol_rest)


class TestOrderExpiry(unittest.TestCase):
    """Resting orders expire after order_duration_days, freeing their dedup slot."""

    DAY = 86400

    def setUp(self):
        self.cfg = Config()
        self.strat = low_threshold_strategy()

    def _source(self, end_day):
        # step 0: buy@100 rests. step 1 (end_day): market moves up, strategy wants to
        # re-quote buy@105. step 2: market drops so a buy@105 would fill.
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        book1 = make_book(34, 10000002, bids=[(105, 500)], asks=[(115, 500)])
        book2 = make_book(34, 10000002, bids=[(100, 500)], asks=[(104, 500)])
        return FixedSource([
            (0.0, {10000002: snap(10000002, {34: book0})}),
            (end_day * self.DAY, {10000002: snap(10000002, {34: book1})}),
            ((end_day + 1) * self.DAY, {10000002: snap(10000002, {34: book2})}),
        ])

    def test_expired_order_frees_slot_for_requote(self):
        # 91 days > 90-day duration: the step-0 buy@100 expires, so the strategy
        # re-quotes buy@105 at step 1, which fills at step 2 (ask 104 <= 105).
        r = run_backtest(self.strat, self._source(end_day=91), self.cfg,
                         fill_model="resting")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["price"], 105)

    def test_disabled_expiry_keeps_stale_order_blocking_requote(self):
        # With expiry off, the step-0 buy@100 stays pending forever, blocking the
        # buy@105 re-quote; it never fills (ask 104 > 100).
        r = run_backtest(self.strat, self._source(end_day=91), self.cfg,
                         fill_model="resting", order_duration_days=None)
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertEqual(len(buys), 0)

    def test_order_does_not_expire_before_duration(self):
        # 45 days < 90-day duration: the step-0 buy@100 is still pending, so the
        # buy@105 re-quote is blocked and nothing fills (no premature expiry).
        r = run_backtest(self.strat, self._source(end_day=45), self.cfg,
                         fill_model="resting")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertEqual(len(buys), 0)

    def test_expiry_applies_to_queue_model_too(self):
        # Same scenario under the queue fill model: the expired buy@100 frees the
        # slot, the re-quoted buy@105 fills at step 2.
        r = run_backtest(self.strat, self._source(end_day=91), self.cfg,
                         fill_model="queue")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertGreaterEqual(len(buys), 1)
        self.assertEqual(buys[0]["price"], 105)


class TestPriceImprovement(unittest.TestCase):
    """price_improvement fills immediate (crossing) orders at the opposite side's
    best price instead of the emitted price. Resting/queue models are unaffected."""

    def setUp(self):
        self.cfg = Config()

    def _source(self):
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        return FixedSource([(0, {10000002: snap(10000002, {34: book})})])

    def _opp(self, action, price):
        return Opportunity(strategy="t", type_id=34, region_id=10000002, action=action,
                           price=price, volume=100, est_margin_pct=0.0, est_profit_isk=0.0)

    def test_improved_price_helper(self):
        engine = BacktestEngine(AggressiveBuy(), self._source(), self.cfg,
                                fill_model="competitive")
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        # buy at 111, best_ask 110 (better) -> improved to 110
        self.assertEqual(engine._improved_price(self._opp("buy", 111), book), 110)
        # buy at 105, best_ask 110 (not better) -> stays 105
        self.assertEqual(engine._improved_price(self._opp("buy", 105), book), 105)
        # sell at 109, best_bid 100 (not better) -> stays 109
        self.assertEqual(engine._improved_price(self._opp("sell", 109), book), 109)
        # no book -> emitted price
        self.assertEqual(engine._improved_price(self._opp("buy", 111), None), 111)

    def test_end_to_end_buy_fill_price(self):
        # AggressiveBuy emits buy at best_ask+1 = 111. competitive fills it
        # (111 >= best_bid 100). Without improvement: priced 111. With: priced 110.
        r_off = run_backtest(AggressiveBuy(), self._source(), self.cfg,
                             fill_model="competitive", price_improvement=False)
        r_on = run_backtest(AggressiveBuy(), self._source(), self.cfg,
                            fill_model="competitive", price_improvement=True)
        buys_off = [t for t in r_off.trades if t["action"] == "buy"]
        buys_on = [t for t in r_on.trades if t["action"] == "buy"]
        self.assertEqual(len(buys_off), 1)
        self.assertEqual(len(buys_on), 1)
        self.assertEqual(buys_off[0]["price"], 111)
        self.assertEqual(buys_on[0]["price"], 110)

    def test_resting_model_unaffected_by_flag(self):
        # resting prices at the emitted price regardless of the flag
        r = run_backtest(AggressiveBuy(), self._source(), self.cfg,
                         fill_model="resting", price_improvement=True)
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["price"], 111)  # emitted price, not improved


class TestSyntheticSource(unittest.TestCase):
    def test_generates_requested_steps(self):
        source = SyntheticSource(type_ids=[34, 35], steps=10, seed=1)
        steps = list(source.steps())
        self.assertEqual(len(steps), 10)
        for s in steps:
            self.assertIn(10000002, s.snapshots)
            self.assertTrue(s.snapshots[10000002].books)

    def test_deterministic_with_seed(self):
        s1 = list(SyntheticSource(type_ids=[34], steps=5, seed=42).steps())
        s2 = list(SyntheticSource(type_ids=[34], steps=5, seed=42).steps())
        b1 = s1[0].snapshots[10000002].get_book(34)
        b2 = s2[0].snapshots[10000002].get_book(34)
        self.assertEqual(b1.best_bid, b2.best_bid)
        self.assertEqual(b1.best_ask, b2.best_ask)

    def test_books_have_both_sides(self):
        source = SyntheticSource(type_ids=[34], steps=3, seed=7)
        for s in source.steps():
            book = s.snapshots[10000002].get_book(34)
            self.assertIsNotNone(book.best_bid)
            self.assertIsNotNone(book.best_ask)
            self.assertLess(book.best_bid, book.best_ask)


class TestHistorySource(unittest.TestCase):
    def test_builds_books_from_daily_bars(self):
        cache = mock.Mock()
        cache.get_history.return_value = [
            PriceHistoryPoint(date="2026-01-01", average=100, highest=110, lowest=90,
                              volume=100000, order_count=50),
            PriceHistoryPoint(date="2026-01-02", average=105, highest=115, lowest=95,
                              volume=120000, order_count=55),
        ]
        source = HistorySource(cache, 10000002, [34])
        steps = list(source.steps())
        self.assertEqual(len(steps), 2)
        book = steps[0].snapshots[10000002].get_book(34)
        self.assertEqual(book.best_bid, 90)   # day's low
        self.assertEqual(book.best_ask, 110)  # day's high

    def test_no_history_yields_no_steps(self):
        cache = mock.Mock()
        cache.get_history.return_value = []
        source = HistorySource(cache, 10000002, [34])
        self.assertEqual(list(source.steps()), [])


class TestRecordedSource(unittest.TestCase):
    def setUp(self):
        self.fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.db = MarketDB(self.path)

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def test_replays_recorded_snapshots_as_steps(self):
        # two recordings with a market move between them
        self.db.record_snapshot(10000002, [
            make_order(1, 34, 100.0, is_buy=True),
            make_order(2, 34, 110.0, is_buy=False),
        ], ts=1000.0)
        self.db.record_snapshot(10000002, [
            make_order(3, 34, 95.0, is_buy=True),
            make_order(4, 34, 99.0, is_buy=False),
        ], ts=2000.0)
        source = RecordedSource(self.db, 10000002)
        steps = list(source.steps())
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0].timestamp, 1000.0)
        book0 = steps[0].snapshots[10000002].get_book(34)
        self.assertEqual(book0.best_bid, 100.0)
        self.assertEqual(book0.best_ask, 110.0)

    def test_max_snapshots_limits_replay(self):
        for i in range(1, 6):
            self.db.record_snapshot(10000002, [
                make_order(i, 34, 100.0, is_buy=True),
                make_order(i + 100, 34, 110.0, is_buy=False),
            ], ts=float(i * 1000))
        source = RecordedSource(self.db, 10000002, max_snapshots=2)
        steps = list(source.steps())
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[-1].timestamp, 5000.0)  # most recent

    def test_no_recordings_yields_no_steps(self):
        source = RecordedSource(self.db, 10000002)
        self.assertEqual(list(source.steps()), [])

    def test_backtest_on_recorded_data(self):
        # record a book, then a market drop that should fill a resting buy
        self.db.record_snapshot(10000002, [
            make_order(1, 34, 100.0, is_buy=True),
            make_order(2, 34, 110.0, is_buy=False),
        ], ts=1000.0)
        self.db.record_snapshot(10000002, [
            make_order(3, 34, 95.0, is_buy=True),
            make_order(4, 34, 99.0, is_buy=False),  # ask dropped below the resting buy@100
        ], ts=2000.0)
        source = RecordedSource(self.db, 10000002)
        strat = low_threshold_strategy()
        r = run_backtest(strat, source, Config(), fill_model="resting")
        buys = [t for t in r.trades if t["action"] == "buy"]
        self.assertGreater(len(buys), 0)  # the resting buy@100 got hit


class TestAutoBacktestWiring(unittest.TestCase):
    """The `record --auto-backtest` helper runs a backtest over recorded snapshots."""

    def setUp(self):
        self.fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.db = MarketDB(self.path)
        # two recordings with a market drop that should fill a resting buy
        self.db.record_snapshot(10000002, [
            make_order(1, 34, 100.0, is_buy=True),
            make_order(2, 34, 110.0, is_buy=False),
        ], ts=1000.0)
        self.db.record_snapshot(10000002, [
            make_order(3, 34, 95.0, is_buy=True),
            make_order(4, 34, 99.0, is_buy=False),
        ], ts=2000.0)

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def test_run_auto_backtest_produces_summary(self):
        from eve_mm.cli import _run_auto_backtest
        cfg = Config()
        cfg.strategies = {"spread_capture": {"min_spread_pct": 0.0, "max_spread_pct": 10.0,
                                             "min_depth": 1}}
        args = mock.Mock(strategy="spread_capture", fill_model="resting",
                         starting_cash=1_000_000_000, order_duration_days=90.0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _run_auto_backtest(cfg, self.db, 10000002, args)
        out = buf.getvalue()
        self.assertIn("auto-backtest", out)
        self.assertIn("Backtest: spread_capture", out)
        self.assertIn("total P&L", out)

    def test_run_auto_backtest_unknown_strategy_skips(self):
        from eve_mm.cli import _run_auto_backtest
        cfg = Config()
        args = mock.Mock(strategy="no_such_strategy", fill_model="resting",
                         starting_cash=1_000_000_000, order_duration_days=90.0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _run_auto_backtest(cfg, self.db, 10000002, args)
        self.assertIn("skipped", buf.getvalue())


class TestMetrics(unittest.TestCase):
    def test_max_drawdown(self):
        curve = [(0, 100), (1, 120), (2, 90), (3, 110)]
        dd, dd_pct = _max_drawdown(curve)
        self.assertAlmostEqual(dd, 30)          # peak 120 -> trough 90
        self.assertAlmostEqual(dd_pct, 30 / 120)

    def test_max_drawdown_no_decline(self):
        curve = [(0, 100), (1, 110), (2, 120)]
        dd, dd_pct = _max_drawdown(curve)
        self.assertEqual(dd, 0)
        self.assertEqual(dd_pct, 0)

    def test_result_fields(self):
        cfg = Config()
        strat = low_threshold_strategy()
        book = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        source = FixedSource([(0, {10000002: snap(10000002, {34: book})})])
        r = run_backtest(strat, source, cfg, fill_model="competitive",
                         initial_cash=10_000_000)
        self.assertEqual(r.strategy_name, "spread_capture")
        self.assertEqual(r.initial_cash, 10_000_000)
        self.assertGreater(r.final_equity, 0)
        self.assertIsInstance(r.equity_curve, list)
        self.assertTrue(len(r.summary()) > 0)


if __name__ == "__main__":
    unittest.main()
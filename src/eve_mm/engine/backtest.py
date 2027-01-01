"""Backtest harness: run strategies against historical/synthetic data, report P&L.

This is how you evaluate a strategy tweak BEFORE risking real ISK. The engine is
data-source agnostic: any object with a `steps()` iterator of BacktestStep works.

Data sources provided:
  - SyntheticSource: realistic generated order books (random-walk prices, varying
    spreads/depth). Immediately usable; ideal for logic checks + parameter sweeps.
  - HistorySource: real ESI daily bars (average/highest/lowest/volume) converted
    into order books. Real data, but APPROXIMATE — see caveats below.

CAVEAT (HistorySource): ESI only exposes daily AGGREGATES, not historical order
books. We map each day's [lowest, highest] range to a [bid, ask] book, which
assumes you could trade at the day's extremes — an optimistic upper bound. Treat
history-backtest results as directional (comparing strategies/params), not as
absolute profit predictions. For realistic fills, record live order-book snapshots
over time and replay them (future work — see agents.md §9).

The fill model is shared with the paper broker (engine/fills.py) so backtest and
paper-trading behave identically.
"""
from __future__ import annotations

import random
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Iterator

from datetime import datetime, timezone

from ..config import Config
from ..esi.models import Order, OrderBook
from ..market.book import MarketSnapshot, build_books
from ..market.history import HistoryCache
from ..storage.db import MarketDB
from ..market.universe import Universe
from ..strategies.base import Strategy, StrategyContext
from .fills import would_fill, QueuePosition
from .portfolio import Portfolio
from .risk import RiskManager

log = logging.getLogger("eve_mm.engine.backtest")


# ---------------------------------------------------------------------------
# data-source abstraction
# ---------------------------------------------------------------------------
@dataclass
class BacktestStep:
    """One point in backtest time: a set of regional order-book snapshots."""
    timestamp: float | str
    snapshots: dict[int, MarketSnapshot]


def _to_epoch(ts: float | str) -> float:
    """Best-effort conversion of a BacktestStep timestamp to seconds since the epoch.

    Sources differ: `RecordedSource` yields real Unix timestamps (float),
    `HistorySource` yields 'YYYY-MM-DD' date strings, and `SyntheticSource`
    yields small step indices. Order expiry is only meaningful for sources with
    real-time timestamps; for synthetic step indices the computed age stays far
    below any day-based threshold, so orders simply never expire there.
    """
    if isinstance(ts, str):
        try:
            return datetime.strptime(ts, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return 0.0
    return float(ts)


class BacktestSource(ABC):
    @abstractmethod
    def steps(self) -> Iterator[BacktestStep]:
        """Yield BacktestStep objects in chronological order."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# synthetic source
# ---------------------------------------------------------------------------
class SyntheticSource(BacktestSource):
    """Generate realistic synthetic order books for backtesting.

    Prices random-walk; each step each type gets a book with a random spread
    (sometimes wide = opportunity, sometimes tight) and random depth.
    """

    def __init__(self, type_ids: list[int], steps: int,
                 region_id: int = 10000002, seed: int | None = None,
                 start_price: float = 100.0, spread_range: tuple[float, float] = (0.005, 0.10),
                 volatility: float = 0.01, levels: int = 3):
        self.type_ids = type_ids
        self.num_steps = steps
        self.region_id = region_id
        self.seed = seed
        self.start_price = start_price
        self.spread_range = spread_range
        self.volatility = volatility
        self.levels = levels

    def _make_book(self, type_id: int, fair: float, spread_pct: float,
                   rng: random.Random, oid_start: int) -> tuple[OrderBook, int]:
        book = OrderBook(type_id=type_id, region_id=self.region_id)
        half = fair * spread_pct / 2
        level_step = max(fair * 0.001, 0.01)
        oid = oid_start
        for i in range(self.levels):
            bid_price = max(0.01, fair - half - i * level_step)
            ask_price = fair + half + i * level_step
            bid_vol = int(rng.uniform(50, 2000))
            ask_vol = int(rng.uniform(50, 2000))
            book.add(Order(order_id=oid, type_id=type_id, location_id=60003760,
                           system_id=30000142, is_buy_order=True, price=bid_price,
                           volume_total=bid_vol, volume_remain=bid_vol, min_volume=1,
                           range="region", duration=90, issued=""))
            oid += 1
            book.add(Order(order_id=oid, type_id=type_id, location_id=60003760,
                           system_id=30000142, is_buy_order=False, price=ask_price,
                           volume_total=ask_vol, volume_remain=ask_vol, min_volume=1,
                           range="region", duration=90, issued=""))
            oid += 1
        return book.finalize(), oid

    def steps(self) -> Iterator[BacktestStep]:
        rng = random.Random(self.seed)
        fair = {tid: self.start_price * rng.uniform(0.5, 2.0) for tid in self.type_ids}
        oid = 0
        for t in range(self.num_steps):
            for tid in self.type_ids:
                fair[tid] = max(0.01, fair[tid] * (1 + rng.gauss(0, self.volatility)))
            books: dict[int, OrderBook] = {}
            for tid in self.type_ids:
                spread_pct = rng.uniform(*self.spread_range)
                book, oid = self._make_book(tid, fair[tid], spread_pct, rng, oid)
                books[tid] = book
            snap = MarketSnapshot(region_id=self.region_id, books=books,
                                  fetched_at=float(t),
                                  order_count=sum(len(b.buys) + len(b.sells) for b in books.values()))
            yield BacktestStep(timestamp=float(t), snapshots={self.region_id: snap})


# ---------------------------------------------------------------------------
# ESI daily-history source
# ---------------------------------------------------------------------------
class HistorySource(BacktestSource):
    """Backtest against real ESI daily bars (see module caveats).

    Each day's [lowest, highest] range becomes a [bid, ask] book; depth is scaled
    from the day's traded volume.
    """

    def __init__(self, history_cache: HistoryCache, region_id: int, type_ids: list[int],
                 refresh: bool = False, depth_divisor: int = 1000):
        self.cache = history_cache
        self.region_id = region_id
        self.type_ids = type_ids
        self.refresh = refresh
        self.depth_divisor = depth_divisor

    def _book_from_bar(self, type_id: int, point) -> OrderBook | None:
        if point.lowest <= 0 or point.highest <= 0 or point.highest < point.lowest:
            return None
        book = OrderBook(type_id=type_id, region_id=self.region_id)
        depth = max(1, int(point.volume / self.depth_divisor))
        book.add(Order(order_id=1, type_id=type_id, location_id=60003760,
                       system_id=30000142, is_buy_order=True, price=point.lowest,
                       volume_total=depth, volume_remain=depth, min_volume=1,
                       range="region", duration=90, issued=point.date))
        book.add(Order(order_id=2, type_id=type_id, location_id=60003760,
                       system_id=30000142, is_buy_order=False, price=point.highest,
                       volume_total=depth, volume_remain=depth, min_volume=1,
                       range="region", duration=90, issued=point.date))
        return book.finalize()

    def steps(self) -> Iterator[BacktestStep]:
        histories: dict[int, dict[str, object]] = {}
        for tid in self.type_ids:
            pts = self.cache.get_history(self.region_id, tid, refresh=self.refresh)
            if pts:
                histories[tid] = {p.date: p for p in pts}
        if not histories:
            log.warning("HistorySource: no history data for any type")
            return
        all_dates = sorted(set().union(*[set(h.keys()) for h in histories.values()]))
        for date in all_dates:
            books: dict[int, OrderBook] = {}
            for tid, h in histories.items():
                point = h.get(date)
                if point is None:
                    continue
                book = self._book_from_bar(tid, point)
                if book:
                    books[tid] = book
            if books:
                snap = MarketSnapshot(region_id=self.region_id, books=books,
                                      fetched_at=0.0,
                                      order_count=sum(len(b.buys) + len(b.sells) for b in books.values()))
                yield BacktestStep(timestamp=date, snapshots={self.region_id: snap})


# ---------------------------------------------------------------------------
# recorded-snapshot source (the realistic data path)
# ---------------------------------------------------------------------------
class RecordedSource(BacktestSource):
    """Replay real order-book snapshots recorded over time by the `record` command.

    This is the most realistic backtest data path: true order books (with depth and
    spread) captured live while the bot ran, unlike HistorySource's daily aggregates.
    Build up recordings over hours/days, then replay them to evaluate strategies.
    """

    def __init__(self, db: MarketDB, region_id: int, max_snapshots: int | None = None):
        self.db = db
        self.region_id = region_id
        self.max_snapshots = max_snapshots

    def steps(self):
        timestamps = self.db.snapshot_timestamps(self.region_id, limit=self.max_snapshots)
        if not timestamps:
            log.warning("RecordedSource: no recordings for region %d (run `cli record` first)",
                        self.region_id)
            return
        for ts in timestamps:
            orders = self.db.load_recorded_snapshot(self.region_id, ts)
            books = build_books(self.region_id, orders)
            snap = MarketSnapshot(region_id=self.region_id, books=books, fetched_at=ts,
                                  order_count=len(orders))
            yield BacktestStep(timestamp=ts, snapshots={self.region_id: snap})


# ---------------------------------------------------------------------------
# results + metrics
# ---------------------------------------------------------------------------
@dataclass
class BacktestResult:
    strategy_name: str
    initial_cash: float
    final_equity: float
    total_pnl: float
    total_return_pct: float
    num_trades: int
    num_round_trips: int
    win_rate: float
    max_drawdown: float
    max_drawdown_pct: float
    profit_factor: float
    equity_curve: list = field(default_factory=list)   # [(timestamp, equity)]
    trades: list = field(default_factory=list)          # [dict]

    def summary(self) -> str:
        pf = "inf" if self.profit_factor == float("inf") else f"{self.profit_factor:.2f}"
        return (
            f"=== Backtest: {self.strategy_name} ===\n"
            f"  initial cash:   {self.initial_cash:,.0f}\n"
            f"  final equity:   {self.final_equity:,.0f}\n"
            f"  total P&L:      {self.total_pnl:,.0f}  ({self.total_return_pct:.2%})\n"
            f"  trades (fills): {self.num_trades}  round trips: {self.num_round_trips}\n"
            f"  win rate:       {self.win_rate:.1%}\n"
            f"  profit factor:  {pf}\n"
            f"  max drawdown:   {self.max_drawdown:,.0f}  ({self.max_drawdown_pct:.2%})"
        )


def _max_drawdown(equity_curve: list) -> tuple[float, float]:
    peak = float("-inf")
    max_dd = 0.0
    max_dd_pct = 0.0
    for _, eq in equity_curve:
        peak = max(peak, eq)
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = dd / peak if peak > 0 else 0.0
    return max_dd, max_dd_pct


# ---------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------
class BacktestEngine:
    def __init__(self, strategy: Strategy, source: BacktestSource, config: Config,
                 universe: Universe | None = None, fill_model: str = "competitive",
                 initial_cash: float = 1_000_000_000, risk: RiskManager | None = None,
                 order_duration_days: float | None = 90.0,
                 price_improvement: bool = False):
        if fill_model not in ("competitive", "match", "resting", "queue"):
            raise ValueError(f"unknown fill_model '{fill_model}' "
                             "(use competitive | match | resting | queue)")
        self.strategy = strategy
        self.source = source
        self.cfg = config
        self.universe = universe or Universe(cache_path="data/universe_cache.json")
        self.fill_model = fill_model
        self.initial_cash = initial_cash
        self.risk = risk or RiskManager(config)
        # Price improvement: when an order fills by crossing the spread (the immediate
        # competitive/match models), fill it at the opposite side's best price instead of
        # its own emitted price — a better price for the bot. Only applied when that price
        # is genuinely more favorable than the emitted price. Off by default (fills are
        # priced at the emitted price, a conservative simplification).
        self.price_improvement = price_improvement
        # EVE market orders expire after a duration (default 90 days). Resting orders
        # in the resting/queue fill models are dropped once older than this, freeing
        # their (type, region, action) slot so the strategy can re-quote. None (or a
        # non-positive value) disables expiry.
        if order_duration_days is not None and order_duration_days <= 0:
            order_duration_days = None
        self.order_duration_days = order_duration_days
        self.portfolio = Portfolio(broker_fee=config.fees.broker_fee_pct,
                                   sales_tax=config.fees.sales_tax_pct, cash=initial_cash)

    def _mark_to_market(self, snapshots: dict[int, MarketSnapshot]) -> float:
        total = 0.0
        for pos in self.portfolio.positions.values():
            if pos.volume <= 0:
                continue
            snap = snapshots.get(pos.region_id)
            book = snap.get_book(pos.type_id) if snap else None
            price = None
            if book:
                price = book.mid_price or book.best_bid
            if price is None:
                price = pos.avg_cost
            total += pos.volume * price
        return total

    def run(self) -> BacktestResult:
        if self.fill_model == "resting":
            return self._run_resting()
        if self.fill_model == "queue":
            return self._run_queue()
        return self._run_immediate()

    def _apply_fill(self, opp, ts, trades: list, realized_events: list,
                    volume: int | None = None, price: float | None = None) -> None:
        """Apply a filled opportunity to the portfolio and record it.

        `volume` allows partial fills (the queue fill model fills incrementally);
        it defaults to the opportunity's full volume. `price` overrides the fill price
        (used by price improvement); it defaults to the opportunity's emitted price."""
        vol = opp.volume if volume is None else volume
        fill_price = opp.price if price is None else price
        if opp.action == "buy":
            self.portfolio.apply_buy(opp.type_id, opp.region_id, vol, fill_price)
            trades.append({"ts": ts, "type_id": opp.type_id, "region_id": opp.region_id,
                           "action": "buy", "price": fill_price, "volume": vol, "pnl": None})
        else:
            pnl_before = self.portfolio.realized_pnl
            self.portfolio.apply_sell(opp.type_id, opp.region_id, vol, fill_price)
            pnl_delta = self.portfolio.realized_pnl - pnl_before
            realized_events.append((ts, pnl_delta))
            trades.append({"ts": ts, "type_id": opp.type_id, "region_id": opp.region_id,
                           "action": "sell", "price": fill_price, "volume": vol, "pnl": pnl_delta})

    def _improved_price(self, opp, book) -> float:
        """Opposite-side best price for `opp` if it's more favorable than the emitted
        price, else the emitted price. A buy improves at the best ask (pay less); a sell
        improves at the best bid (receive more)."""
        if book is None:
            return opp.price
        if opp.action == "buy":
            if book.best_ask is not None and book.best_ask < opp.price:
                return book.best_ask
        else:
            if book.best_bid is not None and book.best_bid > opp.price:
                return book.best_bid
        return opp.price

    def _run_immediate(self) -> BacktestResult:
        """Fill model: orders fill immediately if competitive/match with the book."""
        equity_curve: list = []
        trades: list = []
        realized_events: list = []

        for step in self.source.steps():
            ctx = StrategyContext(config=self.cfg, universe=self.universe,
                                  snapshots=step.snapshots, params=self.strategy.params, portfolio=self.portfolio)
            opps = self.strategy.scan(ctx)
            for opp in opps:
                decision = self.risk.check(opp, self.portfolio, live=False)
                if not decision.approved:
                    continue
                snap = step.snapshots.get(opp.region_id)
                if not would_fill(opp, snap, self.fill_model):
                    continue
                fill_price = opp.price
                if self.price_improvement:
                    fill_price = self._improved_price(
                        opp, snap.get_book(opp.type_id) if snap else None)
                self._apply_fill(opp, step.timestamp, trades, realized_events, price=fill_price)
            equity = self.portfolio.cash + self._mark_to_market(step.snapshots)
            equity_curve.append((step.timestamp, equity))

        return self._build_result(equity_curve, trades, realized_events)

    def _run_resting(self) -> BacktestResult:
        """Fill model: orders REST on the book at their emitted price and fill only
        when the market moves through them (buy fills when best_ask <= price; sell
        fills when best_bid >= price). Orders are not repriced once resting, so this
        is the realistic 'passive market maker' bound. Dedupes by (type, region, action).
        Resting orders expire after `order_duration_days` (EVE market orders have a
        limited duration), freeing their slot for re-quoting."""
        pending: dict[tuple[int, int, str], tuple] = {}  # key -> (opp, emission_epoch)
        equity_curve: list = []
        trades: list = []
        realized_events: list = []

        for step in self.source.steps():
            now_epoch = _to_epoch(step.timestamp)
            # 0. expire stale orders (they no longer occupy their dedup slot)
            if self.order_duration_days is not None:
                max_age = self.order_duration_days * 86400
                for key, (_opp, emission_epoch) in list(pending.items()):
                    if now_epoch - emission_epoch > max_age:
                        del pending[key]
            ctx = StrategyContext(config=self.cfg, universe=self.universe,
                                  snapshots=step.snapshots, params=self.strategy.params, portfolio=self.portfolio)
            opps = self.strategy.scan(ctx)

            # 1. add newly-emitted orders to the book (skip ones already resting)
            for opp in opps:
                key = (opp.type_id, opp.region_id, opp.action)
                if key in pending:
                    continue
                decision = self.risk.check(opp, self.portfolio, live=False)
                if decision.approved:
                    pending[key] = (opp, now_epoch)

            # 2. check whether resting orders got hit by the market
            for key, (opp, _emission) in list(pending.items()):
                snap = step.snapshots.get(opp.region_id)
                book = snap.get_book(opp.type_id) if snap else None
                if book is None:
                    continue
                if opp.action == "buy":
                    hit = book.best_ask is not None and book.best_ask <= opp.price
                else:
                    hit = book.best_bid is not None and book.best_bid >= opp.price
                if hit:
                    self._apply_fill(opp, step.timestamp, trades, realized_events)
                    del pending[key]

            equity = self.portfolio.cash + self._mark_to_market(step.snapshots)
            equity_curve.append((step.timestamp, equity))

        return self._build_result(equity_curve, trades, realized_events)

    def _run_queue(self) -> BacktestResult:
        """Fill model: orders REST at their emitted price, only start filling once
        the queue ahead of them (same price or better) is consumed, and then fill
        *proportionally* to the opposite-side market depth at their price — partial
        fills carry over across steps (see fills.QueuePosition). More conservative
        and more realistic than `resting`, which ignores queue position and fills
        the whole size at once. Dedupes by (type, region, action). Resting orders
        expire after `order_duration_days`, freeing their slot for re-quoting."""
        pending: dict[tuple[int, int, str], tuple] = {}  # key -> (opp, QueuePosition, emission_epoch)
        equity_curve: list = []
        trades: list = []
        realized_events: list = []

        for step in self.source.steps():
            now_epoch = _to_epoch(step.timestamp)
            # 0. expire stale orders (they no longer occupy their dedup slot)
            if self.order_duration_days is not None:
                max_age = self.order_duration_days * 86400
                for key, (_opp, _qp, emission_epoch) in list(pending.items()):
                    if now_epoch - emission_epoch > max_age:
                        del pending[key]
            ctx = StrategyContext(config=self.cfg, universe=self.universe,
                                  snapshots=step.snapshots, params=self.strategy.params, portfolio=self.portfolio)
            opps = self.strategy.scan(ctx)

            # 1. add newly-emitted orders to the book (skip ones already resting)
            for opp in opps:
                key = (opp.type_id, opp.region_id, opp.action)
                if key in pending:
                    continue
                decision = self.risk.check(opp, self.portfolio, live=False)
                if not decision.approved:
                    continue
                snap = step.snapshots.get(opp.region_id)
                book = snap.get_book(opp.type_id) if snap else None
                if book is None:
                    continue
                pending[key] = (opp, QueuePosition.place(book, opp.action == "buy",
                                                          opp.price, opp.volume), now_epoch)

            # 2. fill resting orders (queue clear + proportional to opposite-side depth)
            for key, (opp, qp, _emission) in list(pending.items()):
                snap = step.snapshots.get(opp.region_id)
                book = snap.get_book(opp.type_id) if snap else None
                if book is None:
                    continue
                fill_qty = qp.update(book)
                if fill_qty > 0:
                    self._apply_fill(opp, step.timestamp, trades, realized_events,
                                     volume=fill_qty)
                    if qp.remaining <= 0:
                        del pending[key]

            equity = self.portfolio.cash + self._mark_to_market(step.snapshots)
            equity_curve.append((step.timestamp, equity))

        return self._build_result(equity_curve, trades, realized_events)

    def _build_result(self, equity_curve, trades, realized_events) -> BacktestResult:
        final_equity = equity_curve[-1][1] if equity_curve else self.initial_cash
        total_pnl = final_equity - self.initial_cash
        total_return_pct = total_pnl / self.initial_cash if self.initial_cash else 0.0
        wins = sum(1 for _, p in realized_events if p > 0)
        win_rate = wins / len(realized_events) if realized_events else 0.0
        max_dd, max_dd_pct = _max_drawdown(equity_curve)
        gross_win = sum(p for _, p in realized_events if p > 0)
        gross_loss = abs(sum(p for _, p in realized_events if p < 0))
        if gross_loss > 0:
            profit_factor = gross_win / gross_loss
        else:
            profit_factor = float("inf") if gross_win > 0 else 0.0
        return BacktestResult(
            strategy_name=self.strategy.name,
            initial_cash=self.initial_cash,
            final_equity=final_equity,
            total_pnl=total_pnl,
            total_return_pct=total_return_pct,
            num_trades=len(trades),
            num_round_trips=len(realized_events),
            win_rate=win_rate,
            max_drawdown=max_dd,
            max_drawdown_pct=max_dd_pct,
            profit_factor=profit_factor,
            equity_curve=equity_curve,
            trades=trades,
        )


def run_backtest(strategy: Strategy, source: BacktestSource, config: Config,
                 fill_model: str = "competitive", initial_cash: float = 1_000_000_000,
                 order_duration_days: float | None = 90.0,
                 price_improvement: bool = False) -> BacktestResult:
    """Convenience wrapper used by the CLI/GUI."""
    engine = BacktestEngine(strategy, source, config, fill_model=fill_model,
                            initial_cash=initial_cash,
                            order_duration_days=order_duration_days,
                            price_improvement=price_improvement)
    return engine.run()
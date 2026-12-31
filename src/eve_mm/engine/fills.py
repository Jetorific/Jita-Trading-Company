"""Shared fill-simulation logic.

Used by both the paper broker (live-ish simulation) and the backtest engine, so
the fill model is defined in exactly one place.

FILL MODEL (v1 heuristic — see agents.md §9):
  An order is assumed to fill if it is "competitive" with the current book:
    - a BUY at price P fills if P >= best_bid  (you're at/above the best bid)
    - a SELL at price P fills if P <= best_ask (you're at/below the best ask)
  This is optimistic (assumes you get filled whenever you quote inside the
  spread). Set fill_model="match" for a conservative view: only count fills that
  would match immediately (buy fills if P >= best_ask; sell fills if P <= best_bid).

QUEUE-POSITION MODEL (backtest fill_model="queue"):
  `resting` is a good *passive* bound but ignores where you sit in the queue at
  your price level and assumes an order fills its whole size at once. The `queue`
  model adds both:
    (a) an order rests at its emitted price and only starts filling once the volume
        queued ahead of it (same price or better) has been consumed (tracked via
        order-book deltas between snapshots);
    (b) it then fills *proportionally* to the opposite-side market depth at its
        price — a thin opposite side yields partial fills that carry over to later
        steps (see `QueuePosition.remaining`).
  This is strictly more conservative and more realistic than `resting`. Known
  approximations (documented on `QueuePosition`): book deltas conflate fills with
  cancellations, the order joins *last* at its price level, and fills are priced at
  the order's own emitted price.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..esi.models import OrderBook
from ..market.book import MarketSnapshot
from ..strategies.base import Opportunity

VALID_FILL_MODELS = ("competitive", "match")


def would_fill(opp: Opportunity, snap: MarketSnapshot | None,
               fill_model: str = "competitive") -> bool:
    """Return True if `opp` would fill against `snap` under the given fill model."""
    if fill_model not in VALID_FILL_MODELS:
        raise ValueError(f"unknown fill_model '{fill_model}' (use one of {VALID_FILL_MODELS})")
    if snap is None:
        return False
    book: OrderBook | None = snap.get_book(opp.type_id)
    if book is None:
        return False
    if opp.action == "buy":
        if fill_model == "match":
            return book.best_ask is not None and opp.price >= book.best_ask
        return book.best_bid is not None and opp.price >= book.best_bid
    else:  # sell
        if fill_model == "match":
            return book.best_bid is not None and opp.price <= book.best_bid
        return book.best_ask is not None and opp.price <= book.best_ask


# ---------------------------------------------------------------------------
# queue-position fill model (backtest fill_model="queue")
# ---------------------------------------------------------------------------
def volume_at_or_better(book: OrderBook, price: float, is_buy: bool) -> int:
    """Total remaining volume queued at `price` or better (i.e. ahead of a resting
    order at `price` under price-time priority).

    For a BUY at P, better = higher-priced bids (price >= P fill before you).
    For a SELL at P, better = lower-priced asks (price <= P fill before you).
    """
    if is_buy:
        return sum(o.volume_remain for o in book.buys if o.price >= price)
    return sum(o.volume_remain for o in book.sells if o.price <= price)


@dataclass
class QueuePosition:
    """Tracks one resting order's queue position and partial fills across snapshots.

    Lifecycle: create with `place()` against the book at the moment the order is
    emitted, then call `update()` once per subsequent snapshot. `update()` returns
    the volume filled in that step (0 if nothing filled).

    Fill model (queue position + proportional fills):
      * The order rests at its emitted price. `ahead` is the volume queued at the
        same price or better (ahead of it under price-time priority); it decreases
        as that volume is consumed (order-book delta between snapshots).
      * The order fills only once it is at the front of the queue (`ahead == 0`).
      * Each step it fills at most the volume available on the *opposite* side of
        the book at or through its price (a buy at P can match sells priced <= P;
        a sell at P can match bids priced >= P). This makes fills *proportional* to
        real market depth: a thin opposite side yields partial fills, and the
        unfilled remainder carries over to later steps (`remaining`).

    Approximations (v1 — see module docstring):
      * "Consumed" volume is inferred from the order-book delta, which conflates
        actual fills with cancellations.
      * The order is assumed to join *last* at its price level, so all same-price
        volume counts as ahead of it (conservative).
      * Fills are priced at the order's own emitted price, not the opposite side's.
    """
    is_buy: bool
    price: float
    remaining: int             # volume not yet filled
    ahead: int                 # volume at-or-better our price still ahead of us
    _prev_ahead_vol: int = 0   # volume at-or-better our price in the previous snapshot

    @classmethod
    def place(cls, book: OrderBook, is_buy: bool, price: float,
              volume: int) -> "QueuePosition":
        """Initialize queue position against the book at emission time."""
        ahead_vol = volume_at_or_better(book, price, is_buy)
        return cls(is_buy=is_buy, price=price, remaining=volume,
                   ahead=ahead_vol, _prev_ahead_vol=ahead_vol)

    def update(self, book: OrderBook | None) -> int:
        """Advance one snapshot; return the volume filled this step (0 if none)."""
        if book is None or self.remaining <= 0:
            return 0
        # advance the queue: volume at-or-better our price that disappeared
        cur = volume_at_or_better(book, self.price, self.is_buy)
        consumed = max(0, self._prev_ahead_vol - cur)
        self.ahead = max(0, self.ahead - consumed)
        self._prev_ahead_vol = cur
        if self.ahead > 0:
            return 0  # still behind a wall of orders at our price or better
        # at the front: fill up to the opposite-side depth at/through our price
        available = volume_at_or_better(book, self.price, is_buy=not self.is_buy)
        fill_qty = min(self.remaining, available)
        self.remaining -= fill_qty
        return fill_qty
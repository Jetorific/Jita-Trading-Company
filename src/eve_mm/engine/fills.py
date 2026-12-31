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
  your price level. The `queue` model adds that: an order rests at its emitted
  price and fills only when BOTH
    (a) the market has crossed its price (buy: best_ask <= P; sell: best_bid >= P), AND
    (b) the volume queued ahead of it (orders at the same price or better) has been
        consumed.
  Queue consumption is estimated from order-book deltas between snapshots (see
  `QueuePosition`). This is strictly more conservative than `resting`. Known
  approximations (documented on `QueuePosition`): book deltas conflate fills with
  cancellations, and the model assumes you join *last* at your price level.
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
    """Tracks one resting order's queue position across a sequence of snapshots.

    Lifecycle: create with `place()` against the book at the moment the order is
    emitted, then call `update()` once per subsequent snapshot. `update()` returns
    True when the order should fill (market has crossed its price AND the volume
    ahead of it has been consumed).

    Approximations (v1 — see module docstring):
      * "Consumed" volume is inferred from the order-book delta between snapshots,
        which conflates actual fills with cancellations.
      * The order is assumed to join *last* at its price level, so all same-price
        volume counts as ahead of it (conservative).
      * `crossed` is sticky: once the market trades through the order's price, the
        order can fill on a later step even if the touch has moved away by then
        (the queue consumption that followed is attributable to that trading).
    """
    is_buy: bool
    price: float
    ahead: int                 # volume at-or-better our price still ahead of us
    crossed: bool = False      # market has traded through our price at least once
    _prev_ahead_vol: int = 0   # volume at-or-better our price in the previous snapshot

    @classmethod
    def place(cls, book: OrderBook, is_buy: bool, price: float) -> "QueuePosition":
        """Initialize queue position against the book at emission time."""
        ahead_vol = volume_at_or_better(book, price, is_buy)
        return cls(is_buy=is_buy, price=price, ahead=ahead_vol,
                   crossed=False, _prev_ahead_vol=ahead_vol)

    def update(self, book: OrderBook | None) -> bool:
        """Advance one snapshot; return True if the order fills now."""
        if book is None:
            return False
        cur = volume_at_or_better(book, self.price, self.is_buy)
        consumed = max(0, self._prev_ahead_vol - cur)
        self.ahead = max(0, self.ahead - consumed)
        self._prev_ahead_vol = cur
        # has the market crossed our price? (sticky)
        if self.is_buy:
            if book.best_ask is not None and book.best_ask <= self.price:
                self.crossed = True
        else:
            if book.best_bid is not None and book.best_bid >= self.price:
                self.crossed = True
        return self.crossed and self.ahead == 0
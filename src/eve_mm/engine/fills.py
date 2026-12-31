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
"""
from __future__ import annotations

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
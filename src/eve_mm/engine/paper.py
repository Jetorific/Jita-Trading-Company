"""Paper-trading broker: simulates fills against live market data, no real orders.

This is the DEFAULT mode. The bot runs the full strategy + risk pipeline but never
touches real ISK until the user explicitly enables live trading (see executor.py
and config.live_trading).

FILL MODEL (v1 heuristic — documented limitation):
  An order is assumed to fill if it is "competitive" with the current book:
    - a BUY at price P fills if P >= best_bid  (you're at/above the best bid)
    - a SELL at price P fills if P <= best_ask (you're at/below the best ask)
  This is optimistic (it assumes you get filled whenever you quote inside the
  spread). A realistic model would simulate queue position and time-based market
  movement — that's a future improvement, not a v1 blocker. The point of v1 paper
  mode is to exercise the strategy/risk/audit machinery safely.

  Set fill_model="match" for a conservative view: only count fills that would
  match immediately (buy fills if P >= best_ask; sell fills if P <= best_bid).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..market.book import MarketSnapshot
from ..strategies.base import Opportunity
from .fills import would_fill, VALID_FILL_MODELS
from .portfolio import Portfolio
from .risk import RiskManager, RiskDecision

log = logging.getLogger("eve_mm.engine.paper")


@dataclass
class PaperResult:
    opportunity: Opportunity
    decision: RiskDecision
    filled: bool = False
    fill_price: float = 0.0


@dataclass
class PaperStats:
    scanned: int = 0
    approved: int = 0
    rejected: int = 0
    filled: int = 0
    by_strategy: dict = field(default_factory=dict)


class PaperBroker:
    def __init__(self, portfolio: Portfolio, risk: RiskManager,
                 fill_model: str = "competitive"):
        self.portfolio = portfolio
        self.risk = risk
        if fill_model not in VALID_FILL_MODELS:
            raise ValueError(f"unknown fill_model '{fill_model}'")
        self.fill_model = fill_model

    # ---- main loop ---------------------------------------------------------
    def process(self, opportunities: list[Opportunity],
                snapshots: dict[int, MarketSnapshot],
                open_orders_by_type: dict[int, int] | None = None) -> tuple[list[PaperResult], PaperStats]:
        stats = PaperStats(scanned=len(opportunities))
        results: list[PaperResult] = []

        for opp in opportunities:
            stats.by_strategy[opp.strategy] = stats.by_strategy.get(opp.strategy, 0) + 1
            decision = self.risk.check(opp, self.portfolio,
                                       open_orders_by_type=open_orders_by_type,
                                       live=False)
            self.risk.log(opp, decision, mode="paper")

            if not decision.approved:
                stats.rejected += 1
                results.append(PaperResult(opp, decision, filled=False))
                continue

            stats.approved += 1
            snap = snapshots.get(opp.region_id)
            if would_fill(opp, snap, self.fill_model):
                stats.filled += 1
                if opp.action == "buy":
                    self.portfolio.apply_buy(opp.type_id, opp.region_id, opp.volume, opp.price)
                else:
                    self.portfolio.apply_sell(opp.type_id, opp.region_id, opp.volume, opp.price)
                results.append(PaperResult(opp, decision, filled=True, fill_price=opp.price))
            else:
                results.append(PaperResult(opp, decision, filled=False))

        log.info("paper run: scanned=%d approved=%d rejected=%d filled=%d cash=%.0f pnl=%.0f",
                 stats.scanned, stats.approved, stats.rejected, stats.filled,
                 self.portfolio.cash, self.portfolio.realized_pnl)
        return results, stats
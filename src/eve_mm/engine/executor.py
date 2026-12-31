"""Live order executor — the ONLY code path that places real orders.

HARD GUARDS (fail-closed, see agents.md §2, §7):
  1. Refuses to run unless config.live_trading_allowed is True
     (live_trading.enabled == True AND risk.kill_switch == False).
  2. Every opportunity still passes RiskManager.check(..., live=True).
  3. Every attempt (approved, rejected, error) is written to the audit log.

Strategies never call this directly. The CLI/engine constructs a LiveExecutor only
when the user has explicitly opted in. If in doubt, it does nothing.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from ..config import Config
from ..esi.client import ESIClient, ESIError
from ..strategies.base import Opportunity
from .portfolio import Portfolio
from .risk import RiskManager, RiskDecision

log = logging.getLogger("eve_mm.engine.executor")


class LiveTradingDisabled(Exception):
    """Raised when an execute() is attempted without the live-trading gate open."""


@dataclass
class LiveResult:
    opportunity: Opportunity
    decision: RiskDecision
    placed: bool = False
    order_id: int | None = None
    error: str | None = None


class LiveExecutor:
    def __init__(self, client: ESIClient, portfolio: Portfolio, risk: RiskManager,
                 config: Config, character_id: int):
        self.client = client
        self.portfolio = portfolio
        self.risk = risk
        self.config = config
        self.character_id = character_id

    def execute(self, opportunities: list[Opportunity],
                open_orders_by_type: dict[int, int] | None = None) -> list[LiveResult]:
        if not self.config.live_trading_allowed:
            raise LiveTradingDisabled(
                "live trading is not allowed (set live_trading.enabled=true AND "
                "risk.kill_switch=false in config to enable). Refusing to place orders."
            )

        results: list[LiveResult] = []
        for opp in opportunities:
            decision = self.risk.check(opp, self.portfolio,
                                       open_orders_by_type=open_orders_by_type,
                                       live=True)
            self.risk.log(opp, decision, mode="live")

            if not decision.approved:
                results.append(LiveResult(opp, decision, placed=False))
                continue

            try:
                resp = self.client.place_order(
                    self.character_id,
                    type_id=opp.type_id,
                    region_id=opp.region_id,
                    is_buy=(opp.action == "buy"),
                    price=opp.price,
                    volume=opp.volume,
                )
                order_id = resp.get("order_id") if isinstance(resp, dict) else None
                log.info("PLACED live order type=%d %s %d @ %.2f (order_id=%s)",
                         opp.type_id, opp.action, opp.volume, opp.price, order_id)
                results.append(LiveResult(opp, decision, placed=True, order_id=order_id))
            except ESIError as e:
                log.error("failed to place order type=%d: %s", opp.type_id, e)
                results.append(LiveResult(opp, decision, placed=False, error=str(e)))

        return results
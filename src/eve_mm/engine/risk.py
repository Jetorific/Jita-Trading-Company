"""Risk management: pre-trade checks + append-only audit log.

EVERY order (paper or live) passes through RiskManager.check() before the engine
acts on it. Rejections are recorded with reasons. The audit log is append-only
JSONL so there's a permanent record of every decision the bot made or refused.

Guardrails (config.risk):
  - max_isk_per_item     : notional cap on a single order
  - max_total_exposure   : cap on total inventory cost basis
  - max_orders_per_type  : cap on concurrent orders per type
  - min_buy_price/max_sell_price : sanity bounds
  - per_region_budget    : optional per-region ISK caps
  - kill_switch          : runtime global stop for LIVE orders
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field

from ..config import Config
from ..strategies.base import Opportunity
from .portfolio import Portfolio


@dataclass
class RiskDecision:
    approved: bool
    reasons: list[str] = field(default_factory=list)


class RiskManager:
    def __init__(self, config: Config, audit_path: str = "data/audit.log"):
        self.cfg = config
        self.audit_path = audit_path

    # ---- checks -----------------------------------------------------------
    def check(
        self,
        opp: Opportunity,
        portfolio: Portfolio,
        open_orders_by_type: dict[int, int] | None = None,
        live: bool = False,
    ) -> RiskDecision:
        reasons: list[str] = []
        risk = self.cfg.risk
        open_orders_by_type = open_orders_by_type or {}

        # kill-switch blocks LIVE orders only (paper may continue for testing)
        if live and risk.kill_switch:
            reasons.append("kill-switch is ON: live trading blocked")

        # price sanity bounds
        if opp.action == "buy" and opp.price < risk.min_buy_price:
            reasons.append(f"buy price {opp.price:,.2f} < min_buy_price {risk.min_buy_price:,.2f}")
        if opp.action == "sell" and opp.price > risk.max_sell_price:
            reasons.append(f"sell price {opp.price:,.2f} > max_sell_price {risk.max_sell_price:,.2f}")

        # per-item notional cap
        if opp.notional_isk > risk.max_isk_per_item:
            reasons.append(
                f"notional {opp.notional_isk:,.0f} > max_isk_per_item {risk.max_isk_per_item:,.0f}")

        # concurrent orders per type
        if open_orders_by_type.get(opp.type_id, 0) >= risk.max_orders_per_type:
            reasons.append(
                f"type {opp.type_id} already has {open_orders_by_type[opp.type_id]} orders "
                f"(max {risk.max_orders_per_type})")

        # total exposure cap
        if portfolio.total_exposure() + opp.notional_isk > risk.max_total_exposure:
            reasons.append(
                f"exposure {portfolio.total_exposure() + opp.notional_isk:,.0f} > "
                f"max_total_exposure {risk.max_total_exposure:,.0f}")

        # per-region budget
        budget = risk.per_region_budget.get(str(opp.region_id))
        if budget is not None:
            region_exp = portfolio.region_exposure(opp.region_id) + opp.notional_isk
            if region_exp > budget:
                reasons.append(
                    f"region {opp.region_id} exposure {region_exp:,.0f} > budget {budget:,.0f}")

        return RiskDecision(approved=not reasons, reasons=reasons)

    # ---- audit log ---------------------------------------------------------
    def log(self, opp: Opportunity, decision: RiskDecision, mode: str,
            extra: dict | None = None) -> None:
        """Append one decision to the audit log (JSONL). Never raises."""
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "mode": mode,                      # "paper" | "live"
            "strategy": opp.strategy,
            "type_id": opp.type_id,
            "region_id": opp.region_id,
            "action": opp.action,
            "price": opp.price,
            "volume": opp.volume,
            "notional_isk": opp.notional_isk,
            "est_margin_pct": opp.est_margin_pct,
            "approved": decision.approved,
            "reasons": decision.reasons,
            "rationale": opp.rationale,
        }
        if extra:
            entry.update(extra)
        try:
            os.makedirs(os.path.dirname(self.audit_path) or ".", exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass  # never let logging crash the bot
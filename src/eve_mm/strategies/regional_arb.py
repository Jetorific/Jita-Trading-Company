"""Strategy C: regional arbitrage.

Buy at the best ask in one region, sell at the best bid in another. Profit is the
cross-region price gap minus fees (and an optional per-m3 haul cost). Emits a
linked buy+sell pair (same pair_id) so the engine/audit can treat it as one trade.

This is the strategy that motivates hauling — the tool tells you WHERE the gap is;
the human flies the ship (see agents.md §2: no gameplay automation).
"""
from __future__ import annotations

from .base import Opportunity, Strategy, StrategyContext, register, round_trip_margin


@register
class RegionalArb(Strategy):
    name = "regional_arb"
    description = "Buy at ask in one region, sell at bid in another (cross-region arb)."

    @classmethod
    def default_params(cls) -> dict:
        return {
            "min_margin_pct": 0.05,
            "haul_cost_per_m3": 0.0,
            "max_position_isk": 50_000_000,
            "max_opportunities": 50,
        }

    @classmethod
    def param_schema(cls) -> dict:
        return {
            "min_margin_pct": {"type": float, "default": 0.05, "min": 0.0, "max": 1.0,
                               "help": "Minimum net margin (fraction) to act on."},
            "haul_cost_per_m3": {"type": float, "default": 0.0, "min": 0.0,
                                 "help": "Estimated transport cost per m3 (ISK)."},
            "max_position_isk": {"type": float, "default": 50_000_000, "min": 0,
                                 "help": "Max ISK per trade."},
            "max_opportunities": {"type": int, "default": 50, "min": 1,
                                  "help": "Cap on emitted pairs (best first)."},
        }

    def scan(self, ctx: StrategyContext) -> list[Opportunity]:
        fee = ctx.config.fees.broker_fee_pct
        tax = ctx.config.fees.sales_tax_pct
        haul = self.params["haul_cost_per_m3"]
        region_ids = list(ctx.snapshots.keys())
        pairs: list[Opportunity] = []

        for buy_region in region_ids:
            buy_snap = ctx.snapshots[buy_region]
            for sell_region in region_ids:
                if sell_region == buy_region:
                    continue
                sell_snap = ctx.snapshots[sell_region]
                # iterate the smaller side for efficiency
                small, large = (buy_snap.books, sell_snap.books) \
                    if len(buy_snap.books) < len(sell_snap.books) else (sell_snap.books, buy_snap.books)

                for type_id in small:
                    buy_book = buy_snap.get_book(type_id)
                    sell_book = sell_snap.get_book(type_id)
                    if not buy_book or not sell_book:
                        continue
                    if buy_book.best_ask is None or sell_book.best_bid is None:
                        continue

                    info = ctx.universe._types.get(type_id)
                    haul_cost = (info.volume * haul) if (info and haul) else 0.0
                    margin_pct, profit_per_unit = round_trip_margin(
                        buy_book.best_ask, sell_book.best_bid, fee, tax, haul_cost)
                    if margin_pct < self.params["min_margin_pct"]:
                        continue

                    volume = int(self.params["max_position_isk"] / buy_book.best_ask)
                    if volume <= 0:
                        continue

                    pair_id = f"{self.name}:{buy_region}->{sell_region}:{type_id}"
                    rationale = (f"buy r{buy_region} ask {buy_book.best_ask:,.0f} -> "
                                 f"sell r{sell_region} bid {sell_book.best_bid:,.0f} | "
                                 f"net margin {margin_pct:.2%}")
                    pairs.append(Opportunity(
                        strategy=self.name, type_id=type_id, region_id=buy_region,
                        action="buy", price=buy_book.best_ask, volume=volume,
                        est_margin_pct=margin_pct, est_profit_isk=profit_per_unit * volume,
                        rationale=rationale,
                        metadata={"pair_id": pair_id, "leg": "buy",
                                  "sell_region": sell_region, "sell_price": sell_book.best_bid}))
                    pairs.append(Opportunity(
                        strategy=self.name, type_id=type_id, region_id=sell_region,
                        action="sell", price=sell_book.best_bid, volume=volume,
                        est_margin_pct=margin_pct, est_profit_isk=profit_per_unit * volume,
                        rationale=rationale,
                        metadata={"pair_id": pair_id, "leg": "sell",
                                  "buy_region": buy_region, "buy_price": buy_book.best_ask}))

        pairs.sort(key=lambda o: o.est_profit_isk, reverse=True)
        return pairs[: self.params["max_opportunities"] * 2]
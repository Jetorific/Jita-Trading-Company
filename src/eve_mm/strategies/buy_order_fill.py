"""Demand-driven strategy: fill the strongest buy orders.

This is the user's core idea ("visit wherever the buy orders are and fulfill
those orders"). It scans buy orders across the configured regions, ranks them by
DEMAND strength (how much ISK is chasing an item: best_bid * bid_depth), and for
the strongest demand checks whether sourcing the item (cheapest ask anywhere)
leaves a profitable margin after fees + haul. Emits a linked buy(source)+sell(into
the bid) pair.

Difference from regional_arb: that one ranks by raw profit margin across all type
pairs; this one is demand-first and focused on supplying existing buy orders.
"""
from __future__ import annotations

from .base import Opportunity, Strategy, StrategyContext, register, round_trip_margin


@register
class BuyOrderFill(Strategy):
    name = "buy_order_fill"
    description = "Find the strongest buy orders and sell into them profitably."

    @classmethod
    def default_params(cls) -> dict:
        return {
            "min_margin_pct": 0.03,
            "min_bid_depth": 50,
            "haul_cost_per_m3": 0.0,
            "max_position_isk": 50_000_000,
            "max_opportunities": 50,
        }

    @classmethod
    def param_schema(cls) -> dict:
        return {
            "min_margin_pct": {"type": float, "default": 0.03, "min": 0.0, "max": 1.0,
                               "help": "Minimum net margin (fraction) to act on."},
            "min_bid_depth": {"type": int, "default": 50, "min": 0,
                              "help": "Minimum buy-order volume to count as real demand."},
            "haul_cost_per_m3": {"type": float, "default": 0.0, "min": 0.0,
                                 "help": "Estimated transport cost per m3 (ISK)."},
            "max_position_isk": {"type": float, "default": 50_000_000, "min": 0,
                                 "help": "Max ISK per trade."},
            "max_opportunities": {"type": int, "default": 50, "min": 1,
                                  "help": "Cap on emitted pairs (best demand first)."},
        }

    def scan(self, ctx: StrategyContext) -> list[Opportunity]:
        fee = ctx.config.fees.broker_fee_pct
        tax = ctx.config.fees.sales_tax_pct
        haul = self.params["haul_cost_per_m3"]
        region_ids = list(ctx.snapshots.keys())

        # 1. Collect demand: strongest buy orders across all regions.
        demand: list[tuple[float, int, int, float]] = []  # (score, region, type, bid_price)
        for region_id in region_ids:
            snap = ctx.snapshots[region_id]
            for type_id, book in snap.books.items():
                if book.best_bid is None or not book.buys:
                    continue
                depth = book.bid_depth()
                if depth < self.params["min_bid_depth"]:
                    continue
                score = book.best_bid * depth  # ISK chasing this item
                demand.append((score, region_id, type_id, book.best_bid))

        # 2. Rank by demand, then check sourcing profitability.
        demand.sort(reverse=True)
        pairs: list[Opportunity] = []
        seen_types: set[tuple[int, int]] = set()

        for score, sell_region, type_id, bid_price in demand:
            if len(pairs) >= self.params["max_opportunities"] * 2:
                break
            if (sell_region, type_id) in seen_types:
                continue

            # Find cheapest ask (sourcing) across all regions.
            best_source: tuple[float, int] | None = None  # (ask_price, region)
            for region_id in region_ids:
                book = ctx.snapshots[region_id].get_book(type_id)
                if book and book.best_ask is not None:
                    if best_source is None or book.best_ask < best_source[0]:
                        best_source = (book.best_ask, region_id)
            if best_source is None:
                continue
            source_price, source_region = best_source

            info = ctx.universe._types.get(type_id)
            haul_cost = (info.volume * haul) if (info and haul) else 0.0
            margin_pct, profit_per_unit = round_trip_margin(
                source_price, bid_price, fee, tax, haul_cost)
            if margin_pct < self.params["min_margin_pct"]:
                continue

            volume = int(self.params["max_position_isk"] / source_price)
            if volume <= 0:
                continue

            seen_types.add((sell_region, type_id))
            pair_id = f"{self.name}:{source_region}->{sell_region}:{type_id}"
            rationale = (f"demand score {score:,.0f} | source r{source_region} "
                         f"ask {source_price:,.0f} -> fill r{sell_region} bid "
                         f"{bid_price:,.0f} | net margin {margin_pct:.2%}")
            pairs.append(Opportunity(
                strategy=self.name, type_id=type_id, region_id=source_region,
                action="buy", price=source_price, volume=volume,
                est_margin_pct=margin_pct, est_profit_isk=profit_per_unit * volume,
                rationale=rationale,
                metadata={"pair_id": pair_id, "leg": "buy",
                          "sell_region": sell_region, "sell_price": bid_price}))
            pairs.append(Opportunity(
                strategy=self.name, type_id=type_id, region_id=sell_region,
                action="sell", price=bid_price, volume=volume,
                est_margin_pct=margin_pct, est_profit_isk=profit_per_unit * volume,
                rationale=rationale,
                metadata={"pair_id": pair_id, "leg": "sell",
                          "buy_region": source_region, "buy_price": source_price}))

        return pairs
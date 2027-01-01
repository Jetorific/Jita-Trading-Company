"""Strategy A: spread capture (market making).

Quote both sides of the bid/ask spread in a single region. For each type with a
wide-enough, liquid spread, emit a BUY at the best bid and a SELL at the best ask.
If both fill, the round-trip margin is the spread minus fees.

This is the classic market-making starter. Inventory-aware repricing is now
available: set `inventory_skew` > 0 (and run in a context that exposes a
portfolio, e.g. backtest/paper) to shift both quotes down in proportion to how
much of the type you already hold — a full position makes you a more aggressive
seller and a less aggressive buyer. Default 0.0 quotes at the touch.

Other improvements the user can try:
  - quote inside the spread for priority (vs. joining the touch)
  - skip types where you'd be stuck holding inventory
"""
from __future__ import annotations

from .base import Opportunity, Strategy, StrategyContext, register, round_trip_margin


@register
class SpreadCapture(Strategy):
    name = "spread_capture"
    description = "Quote both sides of the spread in one region (market making)."

    @classmethod
    def default_params(cls) -> dict:
        return {
            "min_spread_pct": 0.02,
            "max_spread_pct": 0.5,   # sanity cap: spreads beyond this are usually bait/scams
            "min_depth": 100,
            "max_position_isk": 50_000_000,
            "max_opportunities": 50,
            "inventory_skew": 0.0,   # 0 = quote at the touch; >0 shifts quotes down with inventory
        }

    @classmethod
    def param_schema(cls) -> dict:
        return {
            "min_spread_pct": {"type": float, "default": 0.02, "min": 0.0, "max": 10.0,
                               "help": "Minimum bid-ask spread (fraction of mid) to quote."},
            "max_spread_pct": {"type": float, "default": 0.5, "min": 0.0, "max": 100.0,
                               "help": "Sanity cap: ignore spreads wider than this (fraction of "
                                       "mid). Extreme spreads are usually bait orders or illiquid "
                                       "traps, not real profit. Tune/experiment from here."},
            "min_depth": {"type": int, "default": 100, "min": 0,
                          "help": "Minimum volume remaining on each side to consider."},
            "max_position_isk": {"type": float, "default": 50_000_000, "min": 0,
                                 "help": "Max ISK to allocate per type."},
            "max_opportunities": {"type": int, "default": 50, "min": 1,
                                  "help": "Cap on emitted opportunities (best first)."},
            "inventory_skew": {"type": float, "default": 0.0, "min": 0.0, "max": 1.0,
                               "help": "Inventory-aware repricing strength. 0 quotes at the touch; "
                                       ">0 shifts both quotes down in proportion to how much of the "
                                       "type you hold (full position => sell harder, buy softer). "
                                       "Only active when a portfolio is available (backtest/paper)."},
        }

    def scan(self, ctx: StrategyContext) -> list[Opportunity]:
        fee = ctx.config.fees.broker_fee_pct
        tax = ctx.config.fees.sales_tax_pct
        opps: list[Opportunity] = []

        for region_id, snap in ctx.snapshots.items():
            for type_id, book in snap.books.items():
                if book.best_bid is None or book.best_ask is None:
                    continue
                spread_pct = book.spread_pct
                if spread_pct is None or spread_pct < self.params["min_spread_pct"]:
                    continue
                if spread_pct > self.params["max_spread_pct"]:
                    continue  # likely bait/scam or illiquid trap — skip
                if book.bid_depth() < self.params["min_depth"]:
                    continue
                if book.ask_depth() < self.params["min_depth"]:
                    continue

                # Inventory-aware repricing: shift both quotes down in proportion to
                # how much of the type we already hold (sell harder, buy softer).
                buy_price = book.best_bid
                sell_price = book.best_ask
                skew = self.params.get("inventory_skew", 0.0)
                if skew > 0 and ctx.portfolio is not None:
                    ref_volume = (self.params["max_position_isk"] / book.best_bid
                                  if book.best_bid > 0 else 0.0)
                    inv_volume = ctx.held_volume(type_id, region_id)
                    pos_frac = min(1.0, inv_volume / ref_volume) if ref_volume > 0 else 0.0
                    shift = skew * pos_frac
                    buy_price = book.best_bid * (1.0 - shift)
                    sell_price = book.best_ask * (1.0 - shift)

                margin_pct, profit_per_unit = round_trip_margin(
                    buy_price, sell_price, fee, tax)
                if margin_pct <= 0:
                    continue

                volume = int(self.params["max_position_isk"] / book.best_bid)
                if volume <= 0:
                    continue

                pair_id = f"{self.name}:{region_id}:{type_id}"
                rationale = (f"spread {spread_pct:.2%} | bid {buy_price:,.0f} "
                             f"ask {sell_price:,.0f} | net margin {margin_pct:.2%}")
                opps.append(Opportunity(
                    strategy=self.name, type_id=type_id, region_id=region_id,
                    action="buy", price=buy_price, volume=volume,
                    est_margin_pct=margin_pct, est_profit_isk=profit_per_unit * volume,
                    rationale=rationale, metadata={"pair_id": pair_id, "leg": "buy"}))
                opps.append(Opportunity(
                    strategy=self.name, type_id=type_id, region_id=region_id,
                    action="sell", price=sell_price, volume=volume,
                    est_margin_pct=margin_pct, est_profit_isk=profit_per_unit * volume,
                    rationale=rationale, metadata={"pair_id": pair_id, "leg": "sell"}))

        # best-first by estimated profit, then cap
        opps.sort(key=lambda o: o.est_profit_isk, reverse=True)
        return opps[: self.params["max_opportunities"]]
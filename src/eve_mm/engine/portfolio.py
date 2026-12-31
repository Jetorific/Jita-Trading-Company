"""Portfolio: positions, cash, and P&L tracking.

Used by both paper and live engines. Positions are keyed by (type_id, region_id)
because the same item held in different regions is economically distinct (hauling
costs, separate order books).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Position:
    type_id: int
    region_id: int
    volume: int = 0
    avg_cost: float = 0.0  # per-unit average acquisition cost (incl. buy fees)

    def market_value(self, price: float) -> float:
        return self.volume * price


@dataclass
class Portfolio:
    broker_fee: float = 0.02
    sales_tax: float = 0.015
    cash: float = 0.0
    realized_pnl: float = 0.0
    positions: dict[tuple[int, int], Position] = field(default_factory=dict)

    # ---- exposure ---------------------------------------------------------
    def total_exposure(self) -> float:
        """Sum of position cost basis (ISK tied up in inventory)."""
        return sum(p.avg_cost * p.volume for p in self.positions.values())

    def region_exposure(self, region_id: int) -> float:
        return sum(p.avg_cost * p.volume
                   for p in self.positions.values() if p.region_id == region_id)

    def position(self, type_id: int, region_id: int) -> Position:
        return self.positions.setdefault((type_id, region_id),
                                         Position(type_id, region_id))

    # ---- fills ------------------------------------------------------------
    def apply_buy(self, type_id: int, region_id: int, volume: int, price: float) -> float:
        """Record a filled buy. Returns total cost (incl. broker fee)."""
        gross = price * volume
        fee = gross * self.broker_fee
        total = gross + fee
        pos = self.position(type_id, region_id)
        new_volume = pos.volume + volume
        pos.avg_cost = ((pos.avg_cost * pos.volume) + total) / new_volume if new_volume else 0.0
        pos.volume = new_volume
        self.cash -= total
        return total

    def apply_sell(self, type_id: int, region_id: int, volume: int, price: float) -> float:
        """Record a filled sell. Returns net proceeds (after sales tax + broker fee)."""
        gross = price * volume
        tax = gross * self.sales_tax
        fee = gross * self.broker_fee
        net = gross - tax - fee
        pos = self.position(type_id, region_id)
        sold_volume = min(volume, pos.volume)
        cost_basis = pos.avg_cost * sold_volume
        self.realized_pnl += net - cost_basis
        pos.volume -= sold_volume
        if pos.volume == 0:
            pos.avg_cost = 0.0
        self.cash += net
        return net

    def snapshot(self) -> dict:
        return {
            "cash": self.cash,
            "realized_pnl": self.realized_pnl,
            "total_exposure": self.total_exposure(),
            "positions": [
                {"type_id": p.type_id, "region_id": p.region_id,
                 "volume": p.volume, "avg_cost": p.avg_cost}
                for p in self.positions.values() if p.volume > 0
            ],
        }
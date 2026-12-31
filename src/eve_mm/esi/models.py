"""Data models for EVE market objects.

These are plain dataclasses (no ORM, no heavy deps). They give strategies a
clean, typed interface instead of raw dicts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Order:
    """A single market order (buy or sell) as returned by ESI."""
    order_id: int
    type_id: int
    location_id: int          # station id
    system_id: int
    is_buy_order: bool
    price: float
    volume_total: int
    volume_remain: int
    min_volume: int
    range: str                # "region" | "station" | ...
    duration: int             # days remaining when issued; 0 == invalid/corp
    issued: str               # ISO timestamp

    @property
    def volume_sold(self) -> int:
        return max(0, self.volume_total - self.volume_remain)

    @classmethod
    def from_esi(cls, d: dict) -> "Order":
        return cls(
            order_id=d["order_id"],
            type_id=d["type_id"],
            location_id=d["location_id"],
            system_id=d["system_id"],
            is_buy_order=bool(d["is_buy_order"]),
            price=float(d["price"]),
            volume_total=int(d["volume_total"]),
            volume_remain=int(d["volume_remain"]),
            min_volume=int(d.get("min_volume", 1)),
            range=d.get("range", "region"),
            duration=int(d.get("duration", 0)),
            issued=d.get("issued", ""),
        )


@dataclass
class OrderBook:
    """Aggregated buy/sell side for one type_id in one region."""
    type_id: int
    region_id: int
    buys: list[Order] = field(default_factory=list)   # sorted best (highest) first
    sells: list[Order] = field(default_factory=list)  # sorted best (lowest) first

    @property
    def best_bid(self) -> float | None:
        return self.buys[0].price if self.buys else None

    @property
    def best_ask(self) -> float | None:
        return self.sells[0].price if self.sells else None

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    @property
    def spread_pct(self) -> float | None:
        """Spread as a fraction of the mid price."""
        if self.best_bid is None or self.best_ask is None:
            return None
        mid = (self.best_bid + self.best_ask) / 2
        if mid <= 0:
            return None
        return (self.best_ask - self.best_bid) / mid

    @property
    def mid_price(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    def bid_depth(self, levels: int = 10) -> int:
        return sum(o.volume_remain for o in self.buys[:levels])

    def ask_depth(self, levels: int = 10) -> int:
        return sum(o.volume_remain for o in self.sells[:levels])

    def add(self, order: Order) -> None:
        if order.is_buy_order:
            self.buys.append(order)
        else:
            self.sells.append(order)

    def finalize(self) -> "OrderBook":
        """Sort both sides into best-first order. Call after adding all orders."""
        self.buys.sort(key=lambda o: o.price, reverse=True)
        self.sells.sort(key=lambda o: o.price)
        return self


@dataclass
class PriceHistoryPoint:
    date: str
    average: float
    highest: float
    lowest: float
    volume: int
    order_count: int

    @classmethod
    def from_esi(cls, d: dict) -> "PriceHistoryPoint":
        return cls(
            date=d["date"],
            average=float(d["average"]),
            highest=float(d["highest"]),
            lowest=float(d["lowest"]),
            volume=int(d["volume"]),
            order_count=int(d["order_count"]),
        )


@dataclass
class TypeInfo:
    type_id: int
    name: str = ""
    volume: float = 0.0            # m3 per unit
    packaged_volume: float = 0.0
    mass: float = 0.0
    description: str = ""

    @classmethod
    def from_esi(cls, d: dict) -> "TypeInfo":
        return cls(
            type_id=d.get("type_id", 0),
            name=d.get("name", ""),
            volume=float(d.get("volume", 0.0)),
            packaged_volume=float(d.get("packaged_volume", 0.0)),
            mass=float(d.get("mass", 0.0)),
            description=d.get("description", ""),
        )


@dataclass
class RegionInfo:
    region_id: int
    name: str = ""
    constellation_ids: list[int] = field(default_factory=list)

    @classmethod
    def from_esi(cls, d: dict) -> "RegionInfo":
        return cls(
            region_id=d.get("region_id", 0),
            name=d.get("name", ""),
            constellation_ids=list(d.get("constellations", [])),
        )
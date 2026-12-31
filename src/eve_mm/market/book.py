"""Order-book construction and per-region market snapshots.

A MarketSnapshot fetches the full order dump for a region ONCE and builds an
OrderBook for every type_id present. Strategies then query the snapshot instead
of re-hitting ESI. This is the model real market makers use: one expensive
refresh, many cheap reads.
"""
from __future__ import annotations

import time
import logging
from collections import defaultdict
from dataclasses import dataclass, field

from ..esi.client import ESIClient
from ..esi.models import Order, OrderBook

log = logging.getLogger("eve_mm.market.book")


def build_books(region_id: int, orders: list[Order]) -> dict[int, OrderBook]:
    """Group a flat list of orders into per-type OrderBooks (pure function)."""
    grouped: dict[int, list[Order]] = defaultdict(list)
    for o in orders:
        grouped[o.type_id].append(o)

    books: dict[int, OrderBook] = {}
    for type_id, olist in grouped.items():
        book = OrderBook(type_id=type_id, region_id=region_id)
        for o in olist:
            book.add(o)
        books[type_id] = book.finalize()
    return books


@dataclass
class MarketSnapshot:
    region_id: int
    books: dict[int, OrderBook] = field(default_factory=dict)
    fetched_at: float = 0.0
    order_count: int = 0

    def refresh(self, client: ESIClient, order_type: str = "all") -> "MarketSnapshot":
        """Fetch the full region order dump and rebuild all books."""
        t0 = time.monotonic()
        orders = client.get_region_order_pages(self.region_id, order_type=order_type)
        self.books = build_books(self.region_id, orders)
        self.order_count = len(orders)
        self.fetched_at = time.monotonic()
        log.info("snapshot region=%d types=%d orders=%d in %.1fs",
                 self.region_id, len(self.books), self.order_count,
                 self.fetched_at - t0)
        return self

    # ---- read API for strategies -----------------------------------------
    def get_book(self, type_id: int) -> OrderBook | None:
        return self.books.get(type_id)

    def type_ids(self) -> list[int]:
        return list(self.books.keys())

    def age_seconds(self) -> float:
        return time.monotonic() - self.fetched_at if self.fetched_at else float("inf")

    def is_stale(self, max_age_seconds: float) -> bool:
        return self.age_seconds() > max_age_seconds
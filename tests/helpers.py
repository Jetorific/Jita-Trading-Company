"""Synthetic market-data helpers for tests (no network needed)."""
from eve_mm.esi.models import Order, OrderBook, TypeInfo
from eve_mm.market.book import MarketSnapshot


def make_order(
    order_id: int,
    type_id: int,
    price: float,
    is_buy: bool,
    volume_total: int = 100,
    volume_remain: int = 100,
    region_id: int = 10000002,
    location_id: int = 60003760,
    system_id: int = 30000142,
) -> Order:
    return Order(
        order_id=order_id,
        type_id=type_id,
        location_id=location_id,
        system_id=system_id,
        is_buy_order=is_buy,
        price=price,
        volume_total=volume_total,
        volume_remain=volume_remain,
        min_volume=1,
        range="region",
        duration=90,
        issued="2026-01-01T00:00:00Z",
    )


def make_book(type_id: int, region_id: int,
              bids: list[tuple[float, int]],
              asks: list[tuple[float, int]]) -> OrderBook:
    """bids/asks are lists of (price, volume_remain)."""
    book = OrderBook(type_id=type_id, region_id=region_id)
    for i, (price, vol) in enumerate(bids):
        book.add(make_order(order_id=hash((type_id, "b", i)) % 10**9,
                            type_id=type_id, price=price, is_buy=True,
                            volume_total=vol, volume_remain=vol, region_id=region_id))
    for i, (price, vol) in enumerate(asks):
        book.add(make_order(order_id=hash((type_id, "s", i)) % 10**9,
                            type_id=type_id, price=price, is_buy=False,
                            volume_total=vol, volume_remain=vol, region_id=region_id))
    return book.finalize()


def make_snapshot(region_id: int, books: dict[int, OrderBook]) -> MarketSnapshot:
    snap = MarketSnapshot(region_id=region_id, books=books,
                          fetched_at=1e18, order_count=sum(len(b.buys) + len(b.sells) for b in books.values()))
    return snap


def make_universe(type_infos: dict[int, TypeInfo]):
    from eve_mm.market.universe import Universe
    u = Universe(cache_path=":memory:")  # won't be used; we inject directly
    u._types.update(type_infos)
    return u
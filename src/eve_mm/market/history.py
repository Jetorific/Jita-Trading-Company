"""Daily price history: fetch from ESI + cache in SQLite.

ESI's history endpoint gives one day's aggregate per request:
  {date, average, highest, lowest, volume, order_count}
We cache these so repeated backtests don't re-hit ESI for the same types.
"""
from __future__ import annotations

import logging

from ..esi.client import ESIClient
from ..esi.models import PriceHistoryPoint
from ..storage.db import MarketDB

log = logging.getLogger("eve_mm.market.history")


class HistoryCache:
    def __init__(self, client: ESIClient, db: MarketDB):
        self.client = client
        self.db = db

    def get_history(self, region_id: int, type_id: int,
                    refresh: bool = False) -> list[PriceHistoryPoint]:
        """Return daily history for a type, using the cache when available."""
        if not refresh and self.db.history_is_cached(region_id, type_id):
            rows = self.db.load_history(region_id, type_id)
            return [PriceHistoryPoint.from_esi(r) for r in rows]
        log.info("fetching history region=%d type=%d from ESI", region_id, type_id)
        points = self.client.get_history(region_id, type_id)
        if points:
            self.db.save_history(region_id, type_id, points)
        return points
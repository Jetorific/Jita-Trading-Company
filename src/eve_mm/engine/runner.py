"""Shared run logic used by both the CLI and the GUI.

Keeps snapshot fetching/caching, name resolution, and strategy execution in one
place so the two front-ends stay consistent.
"""
from __future__ import annotations

import time
import logging

from ..config import Config
from ..esi.client import ESIClient, ESIError
from ..esi.models import TypeInfo
from ..market.book import MarketSnapshot, build_books
from ..market.universe import Universe
from ..storage.db import MarketDB
from ..strategies import available_strategies, get_strategy, StrategyContext

log = logging.getLogger("eve_mm.runner")


def get_snapshots(client: ESIClient, db: MarketDB, region_ids: list[int],
                  refresh: bool = False, cache_minutes: float = 10.0) -> dict[int, MarketSnapshot]:
    """Load (or fetch+cache) a MarketSnapshot per region."""
    snaps: dict[int, MarketSnapshot] = {}
    for rid in region_ids:
        if not refresh and db.is_fresh(rid, cache_minutes * 60):
            orders = db.load_snapshot(rid)
            log.info("region %d: cached snapshot (%d orders, age %.0fs)",
                     rid, len(orders), db.snapshot_age(rid))
        else:
            log.info("region %d: fetching full order dump...", rid)
            t0 = time.monotonic()
            orders = client.get_region_order_pages(rid)
            db.save_snapshot(rid, orders)
            log.info("region %d: fetched %d orders in %.1fs", rid, len(orders), time.monotonic() - t0)
        snaps[rid] = MarketSnapshot(region_id=rid, books=build_books(rid, orders),
                                    fetched_at=time.monotonic(), order_count=len(orders))
    return snaps


def resolve_names(client: ESIClient, universe: Universe, type_ids: list[int]) -> dict[int, str]:
    """Batch-resolve type names for display (cached in universe)."""
    missing = [t for t in set(type_ids) if t not in universe._types]
    if missing:
        try:
            names = client.ids_to_names(missing)
            for tid, name in names.items():
                universe._types[tid] = TypeInfo(type_id=tid, name=name)
        except ESIError as e:
            log.warning("name resolution failed: %s", e)
    return {t: universe._types[t].name for t in type_ids if t in universe._types}


def run_strategies(cfg: Config, client: ESIClient, db: MarketDB, region_ids: list[int],
                   strategy_names: list[str] | None = None, refresh: bool = False,
                   cache_minutes: float = 10.0):
    """Fetch snapshots and run the requested strategies. Returns (snaps, universe, opps)."""
    snaps = get_snapshots(client, db, region_ids, refresh=refresh, cache_minutes=cache_minutes)
    universe = Universe(cache_path="data/universe_cache.json")
    if strategy_names is None:
        strategy_names = list(available_strategies().keys())
    all_opps = []
    for name in strategy_names:
        params = cfg.strategies.get(name, {})
        try:
            strat = get_strategy(name, params)
        except KeyError as e:
            log.warning("skipping %s", e)
            continue
        ctx = StrategyContext(config=cfg, universe=universe, snapshots=snaps, params=strat.params)
        opps = strat.scan(ctx)
        log.info("strategy %s: %d opportunities", name, len(opps))
        all_opps.extend(opps)
    return snaps, universe, all_opps
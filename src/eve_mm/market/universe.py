"""Universe data: type/region/station resolution with on-disk caching.

Type info (name, volume) is needed by strategies to compute per-unit economics
and by the GUI to show readable names. We cache it to disk so repeated runs
don't re-hit ESI for thousands of types.
"""
from __future__ import annotations

import json
import os
import logging
from dataclasses import asdict

from ..esi.client import ESIClient
from ..esi.models import TypeInfo

log = logging.getLogger("eve_mm.market.universe")

DEFAULT_CACHE = "data/universe_cache.json"


class Universe:
    def __init__(self, cache_path: str = DEFAULT_CACHE):
        self.cache_path = cache_path
        self._types: dict[int, TypeInfo] = {}
        self._names_to_ids: dict[str, int] = {}
        self._load_cache()

    # ---- persistence ------------------------------------------------------
    def _load_cache(self) -> None:
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for tid_str, info in data.get("types", {}).items():
                    self._types[int(tid_str)] = TypeInfo(**info)
                self._names_to_ids = {k: int(v) for k, v in data.get("names", {}).items()}
                log.info("loaded universe cache: %d types", len(self._types))
            except (json.JSONDecodeError, OSError, TypeError) as e:
                log.warning("could not load universe cache: %s", e)

    def save_cache(self) -> None:
        os.makedirs(os.path.dirname(self.cache_path) or ".", exist_ok=True)
        data = {
            "types": {str(t.type_id): asdict(t) for t in self._types.values()},
            "names": self._names_to_ids,
        }
        with open(self.cache_path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    # ---- resolution -------------------------------------------------------
    def name_to_id(self, name: str) -> int | None:
        return self._names_to_ids.get(name)

    def resolve_names(self, client: ESIClient, names: list[str]) -> dict[str, int]:
        """Resolve names -> ids via ESI and cache the mapping."""
        resolved = client.names_to_ids(names)
        self._names_to_ids.update(resolved)
        return resolved

    def get_type(self, client: ESIClient, type_id: int) -> TypeInfo:
        """Return cached TypeInfo, fetching from ESI if missing."""
        if type_id in self._types:
            return self._types[type_id]
        info = client.get_type_info(type_id)
        self._types[type_id] = info
        return info

    def preload_types(self, client: ESIClient, type_ids: list[int],
                      delay_each: bool = True) -> None:
        """Fetch type info for a list of ids (respects client throttle)."""
        missing = [t for t in type_ids if t not in self._types]
        log.info("preloading %d type infos (%d already cached)", len(missing),
                 len(type_ids) - len(missing))
        for i, tid in enumerate(missing):
            try:
                self._types[tid] = client.get_type_info(tid)
            except Exception as e:  # noqa: BLE001 - keep going on individual failures
                log.warning("failed to fetch type %d: %s", tid, e)
            if delay_each and (i + 1) % 50 == 0:
                self.save_cache()  # periodic checkpoint
        self.save_cache()
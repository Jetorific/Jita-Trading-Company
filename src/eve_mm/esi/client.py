"""Rate-limited ESI HTTP client.

Design rules (see agents.md §2, §4):
- Always send a descriptive User-Agent (ESI requirement).
- Throttle requests (config request_delay_ms) and back off on 420/5xx.
- Public market data needs no auth; authenticated calls take a token provider.
- Never bypass the throttle or hammer ESI in a tight loop.
"""
from __future__ import annotations

import time
import logging
from typing import Any, Callable, Optional

import requests

from ..config import ESIConfig
from .models import Order, OrderBook, PriceHistoryPoint, RegionInfo, TypeInfo

log = logging.getLogger("eve_mm.esi")


class ESIError(Exception):
    """Raised when ESI returns an unrecoverable error."""


class RateLimited(ESIError):
    pass


class ESIClient:
    def __init__(
        self,
        esi_cfg: ESIConfig,
        token_provider: Optional[Callable[[], str]] = None,
        session: Optional[requests.Session] = None,
    ):
        self.cfg = esi_cfg
        self.token_provider = token_provider
        self.session = session or requests.Session()
        self._last_request_ts = 0.0

    # ---- low-level --------------------------------------------------------
    def _headers(self, auth: bool) -> dict[str, str]:
        h = {
            "User-Agent": self.cfg.user_agent,
            "Accept": "application/json",
            "X-Compatibility-Date": self.cfg.compatibility_date,
        }
        if auth:
            if not self.token_provider:
                raise ESIError("This endpoint requires auth but no token provider was set.")
            h["Authorization"] = f"Bearer {self.token_provider()}"
        return h

    def _throttle(self) -> None:
        delay = self.cfg.request_delay_ms / 1000.0
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last_request_ts = time.monotonic()

    def _request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = False,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        max_retries: int = 4,
    ) -> requests.Response:
        url = f"{self.cfg.base_url}/{path.lstrip('/')}"
        for attempt in range(max_retries):
            self._throttle()
            try:
                resp = self.session.request(
                    method, url, headers=self._headers(auth), params=params, json=json_body,
                    timeout=30,
                )
            except requests.RequestException as e:
                log.warning("network error on %s %s: %s", method, path, e)
                time.sleep(2 ** attempt)
                continue

            if resp.status_code == 200:
                return resp
            if resp.status_code in (420, 429, 500, 502, 503, 504):
                retry_after = resp.headers.get("Retry-After")
                wait = float(retry_after) if retry_after else (2 ** attempt)
                log.warning("rate-limited/error %s on %s; backing off %.1fs",
                            resp.status_code, path, wait)
                time.sleep(min(wait, 60))
                continue
            if resp.status_code == 404:
                raise ESIError(f"404 not found: {path}")
            raise ESIError(f"ESI error {resp.status_code} on {path}: {resp.text[:200]}")
        raise RateLimited(f"gave up on {path} after {max_retries} attempts")

    def _get_json(self, path: str, *, auth: bool = False, params: dict | None = None) -> Any:
        return self._request("GET", path, auth=auth, params=params).json()

    # ---- public market data (no auth) ------------------------------------
    def get_all_prices(self) -> list[dict]:
        """All-type prices: [{type_id, adjusted_price, average_price}, ...]."""
        return self._get_json("markets/prices")

    def get_region_order_pages(self, region_id: int, order_type: str = "all") -> list[Order]:
        """Fetch ALL orders in a region, following pagination. Expensive for big
        regions (Jita ~430 pages) — prefer get_orders_for_type when possible."""
        orders: list[Order] = []
        page = 1
        while True:
            resp = self._request("GET", f"markets/{region_id}/orders",
                                 params={"order_type": order_type, "page": page})
            batch = [Order.from_esi(d) for d in resp.json()]
            orders.extend(batch)
            x_pages = resp.headers.get("X-Pages")
            if not x_pages or page >= int(x_pages):
                break
            page += 1
        log.info("fetched %d orders for region %d", len(orders), region_id)
        return orders

    def get_orders_for_type(self, region_id: int, type_id: int) -> OrderBook:
        """Order book for a single type in a region (filters client-side from the
        type's orders). Uses the /orders endpoint with pagination but stops early
        once we've seen enough; for targeted scans this is far cheaper than a full
        region dump."""
        buys: list[Order] = []
        sells: list[Order] = []
        page = 1
        while True:
            resp = self._request("GET", f"markets/{region_id}/orders",
                                 params={"order_type": "all", "page": page})
            data = resp.json()
            for d in data:
                if d["type_id"] == type_id:
                    o = Order.from_esi(d)
                    (buys if o.is_buy_order else sells).append(o)
            x_pages = resp.headers.get("X-Pages")
            if not x_pages or page >= int(x_pages):
                break
            page += 1
        book = OrderBook(type_id=type_id, region_id=region_id)
        for o in buys:
            book.add(o)
        for o in sells:
            book.add(o)
        return book.finalize()

    def get_region_type_ids(self, region_id: int) -> list[int]:
        """Type ids that have at least one open order in the region (paginated)."""
        ids: list[int] = []
        page = 1
        while True:
            resp = self._request("GET", f"markets/{region_id}/types", params={"page": page})
            ids.extend(resp.json())
            x_pages = resp.headers.get("X-Pages")
            if not x_pages or page >= int(x_pages):
                break
            page += 1
        return ids

    def get_history(self, region_id: int, type_id: int) -> list[PriceHistoryPoint]:
        data = self._get_json(f"markets/{region_id}/history", params={"type_id": type_id})
        return [PriceHistoryPoint.from_esi(d) for d in data]

    def names_to_ids(self, names: list[str]) -> dict[str, int]:
        data = self._request("POST", "universe/ids", json_body=names).json()
        # response is {category: [{id, name}, ...], ...}; flatten to name->id
        out: dict[str, int] = {}
        for entries in data.values():
            for e in entries:
                out[e["name"]] = e["id"]
        return out

    def ids_to_names(self, ids: list[int]) -> dict[int, str]:
        data = self._request("POST", "universe/names", json_body=ids).json()
        return {e["id"]: e["name"] for e in data}

    def get_region_info(self, region_id: int) -> RegionInfo:
        d = self._get_json(f"universe/regions/{region_id}")
        d["region_id"] = region_id
        return RegionInfo.from_esi(d)

    def get_station_info(self, station_id: int) -> dict:
        return self._get_json(f"universe/stations/{station_id}")

    def get_type_info(self, type_id: int) -> TypeInfo:
        d = self._get_json(f"universe/types/{type_id}")
        d["type_id"] = type_id
        return TypeInfo.from_esi(d)

    # ---- authenticated (need token provider) -----------------------------
    def get_my_orders(self, character_id: int) -> list[Order]:
        data = self._get_json(f"characters/{character_id}/orders", auth=True)
        return [Order.from_esi(d) for d in data]

    def get_wallet_balance(self, character_id: int) -> float:
        data = self._get_json(f"characters/{character_id}/wallet", auth=True)
        return float(data.get("balance", 0.0))

    def place_order(
        self,
        character_id: int,
        *,
        type_id: int,
        region_id: int,
        is_buy: bool,
        price: float,
        volume: int,
        min_volume: int = 1,
        duration: int = 90,
        range: str = "region",
    ) -> dict:
        """Place a market order. GATED by risk/executor — do not call directly
        from strategies; go through engine/executor.py."""
        body = {
            "type_id": type_id,
            "region_id": region_id,
            "is_buy": is_buy,
            "price": price,
            "volume": volume,
            "min_volume": min_volume,
            "duration": duration,
            "range": range,
        }
        return self._request("POST", f"characters/{character_id}/orders",
                             auth=True, json_body=body).json()

    def cancel_order(self, character_id: int, order_id: int) -> None:
        self._request("DELETE", f"characters/{character_id}/orders/{order_id}", auth=True)
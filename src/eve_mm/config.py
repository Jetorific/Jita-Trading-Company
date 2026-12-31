"""Configuration loading and validation.

Config is a plain JSON file (see config/config.example.json). We load it into a
lightweight `Config` object with attribute access and sensible defaults so a
partial config still works. Secrets (client_secret, tokens) live in config.json /
auth_tokens.json and are gitignored — never hard-code or commit them.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

# Default ESI settings. The user-agent MUST identify the app + contact per ESI
# guidelines; override it in config.json with a real contact.
DEFAULT_USER_AGENT = "JitaTradingCompany/0.1 (https://github.com/Jetorific/Jita-Trading-Company)"
DEFAULT_COMPAT_DATE = "2026-07-21"
DEFAULT_REQUEST_DELAY_MS = 1000  # be polite to ESI

# Scopes needed for a fully-functional bot (market data is public; these are for
# placing/cancelling orders and reading wallet/assets).
DEFAULT_SCOPES = [
    "esi-market.orders.read",
    "esi-market.orders.write",
    "esi-assets.read_assets",
    "esi-wallet.read_wallet",
    "esi-search.read_structures_search",
]


@dataclass
class ESIConfig:
    compatibility_date: str = DEFAULT_COMPAT_DATE
    user_agent: str = DEFAULT_USER_AGENT
    request_delay_ms: int = DEFAULT_REQUEST_DELAY_MS
    base_url: str = "https://esi.evetech.net/latest"


@dataclass
class AuthConfig:
    client_id: str = ""
    client_secret: str = ""
    scopes: list[str] = field(default_factory=lambda: list(DEFAULT_SCOPES))
    character_id: int | None = None
    redirect_uri: str = "http://localhost:8080/callback"
    tokens_file: str = "data/auth_tokens.json"


@dataclass
class FeesConfig:
    # EVE market fees. Defaults are conservative placeholders — the user should
    # set these to their actual broker fee / sales tax (depends on skills,
    # standings, and station owner). Values are fractions (0.02 == 2%).
    broker_fee_pct: float = 0.02
    sales_tax_pct: float = 0.015


@dataclass
class RiskConfig:
    max_isk_per_item: float = 100_000_000
    max_total_exposure: float = 1_000_000_000
    max_orders_per_type: int = 5
    min_buy_price: float = 0.01
    max_sell_price: float = 1_000_000_000
    # optional per-region ISK budgets: {"10000002": 500_000_000}
    per_region_budget: dict[str, float] = field(default_factory=dict)
    kill_switch: bool = False  # runtime global stop; True = refuse all live orders


@dataclass
class LiveConfig:
    enabled: bool = False  # HARD GATE: real orders only if True AND kill_switch False


@dataclass
class Config:
    esi: ESIConfig = field(default_factory=ESIConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    fees: FeesConfig = field(default_factory=FeesConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    live: LiveConfig = field(default_factory=LiveConfig)
    regions: list[int] = field(default_factory=lambda: [10000002])  # Jita/The Citadel
    strategies: dict[str, dict[str, Any]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    # ---- convenience -------------------------------------------------------
    @property
    def live_trading_allowed(self) -> bool:
        """True only when live trading is enabled AND the kill-switch is off."""
        return self.live.enabled and not self.risk.kill_switch


def _build(dc_cls, data: dict):
    """Instantiate a dataclass from a dict, ignoring unknown keys."""
    valid = {f for f in dc_cls.__dataclass_fields__}
    return dc_cls(**{k: v for k, v in data.items() if k in valid})


def load_config(path: str | None = None) -> Config:
    """Load config from JSON. Falls back to defaults for missing sections."""
    path = path or os.environ.get("EVE_MM_CONFIG", "config/config.json")
    data: dict[str, Any] = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

    cfg = Config(raw=data)
    cfg.esi = _build(ESIConfig, data.get("esi", {}))
    cfg.auth = _build(AuthConfig, data.get("auth", {}))
    cfg.fees = _build(FeesConfig, data.get("fees", {}))
    cfg.risk = _build(RiskConfig, data.get("risk", {}))
    cfg.live = _build(LiveConfig, data.get("live_trading", {}))
    cfg.regions = data.get("regions", cfg.regions)
    cfg.strategies = data.get("strategies", {})
    return cfg


def set_kill_switch(path: str, value: bool) -> None:
    """Persist risk.kill_switch to the config file (used by the GUI kill button).
    Creates the file if missing; preserves other sections."""
    data: dict[str, Any] = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError:
            data = {}
    data.setdefault("risk", {})["kill_switch"] = value
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def save_example(path: str = "config/config.example.json") -> None:
    """Write a fully-populated example config (no secrets)."""
    example = {
        "esi": {
            "compatibility_date": DEFAULT_COMPAT_DATE,
            "user_agent": "JitaTradingCompany/0.1 (contact: you@example.com)",
            "request_delay_ms": DEFAULT_REQUEST_DELAY_MS,
        },
        "auth": {
            "client_id": "PASTE_YOUR_CLIENT_ID",
            "client_secret": "PASTE_YOUR_CLIENT_SECRET",
            "scopes": DEFAULT_SCOPES,
            "character_id": None,
        },
        "regions": [10000002],
        "fees": {"broker_fee_pct": 0.02, "sales_tax_pct": 0.015},
        "risk": {
            "max_isk_per_item": 100_000_000,
            "max_total_exposure": 1_000_000_000,
            "max_orders_per_type": 5,
            "min_buy_price": 0.01,
            "max_sell_price": 1_000_000_000,
            "per_region_budget": {},
            "kill_switch": False,
        },
        "live_trading": {"enabled": False},
        "strategies": {
            "spread_capture": {"min_spread_pct": 0.02, "max_spread_pct": 0.5,
                               "min_depth": 100, "max_position_isk": 50_000_000},
            "regional_arb": {"min_margin_pct": 0.05, "haul_cost_per_m3": 0.0,
                             "max_position_isk": 50_000_000},
            "buy_order_fill": {"min_margin_pct": 0.03, "min_bid_depth": 50,
                               "haul_cost_per_m3": 0.0, "max_position_isk": 50_000_000},
        },
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(example, f, indent=2)
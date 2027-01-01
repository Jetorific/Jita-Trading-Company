"""Strategy framework: the pluggable core of the project.

DESIGN GOAL (agents.md §1, §6): adding a new trading algorithm should be a small,
isolated change. A strategy is a pure function that reads market data via a
StrategyContext and emits a list of Opportunity objects. Strategies NEVER place
orders or mutate state — the engine handles paper/live execution, risk checks,
and logging. This keeps strategies side-effect-free, easy to test, and easy to
backtest against historical snapshots.

To add a strategy:
    1. Subclass Strategy, set `name`.
    2. Implement `scan(ctx) -> list[Opportunity]`.
    3. (Optional) override `param_schema()` to expose tunable knobs to config/GUI.
    4. Decoring with @register is automatic if you add it to strategies/__init__.py.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config import Config
    from ..engine.portfolio import Portfolio
    from ..market.book import MarketSnapshot
    from ..market.universe import Universe


# ---------------------------------------------------------------------------
# Opportunity: the output of a strategy scan
# ---------------------------------------------------------------------------
@dataclass
class Opportunity:
    """A single proposed trade. The engine decides whether to paper-trade it,
    risk-reject it, or (if live trading is enabled) execute it."""
    strategy: str            # name of the strategy that produced it
    type_id: int
    region_id: int           # where the order would be placed
    action: str              # "buy" | "sell"
    price: float             # limit price per unit (ISK)
    volume: int              # units
    est_margin_pct: float    # expected net margin as a fraction (after fees)
    est_profit_isk: float    # expected net profit in ISK
    rationale: str = ""      # human-readable explanation (shown in GUI/audit)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def notional_isk(self) -> float:
        return self.price * self.volume


# ---------------------------------------------------------------------------
# StrategyContext: read-only market data handed to strategies
# ---------------------------------------------------------------------------
@dataclass
class StrategyContext:
    config: "Config"
    universe: "Universe"
    snapshots: dict[int, "MarketSnapshot"]   # region_id -> snapshot
    params: dict[str, Any] = field(default_factory=dict)
    # Read-only position tracking, available in backtest/paper runs. None for
    # stateless scans (e.g. the CLI/GUI `scan` path), so inventory-aware strategies
    # must tolerate it being absent.
    portfolio: "Portfolio | None" = None

    def book(self, region_id: int, type_id: int):
        """Convenience: order book for a type in a region, or None."""
        snap = self.snapshots.get(region_id)
        return snap.get_book(type_id) if snap else None

    def type_name(self, type_id: int) -> str:
        info = self.universe._types.get(type_id)
        return info.name if info else f"type#{type_id}"

    def held_volume(self, type_id: int, region_id: int) -> int:
        """Units of `type_id` currently held in `region_id` (0 if no portfolio)."""
        if self.portfolio is None:
            return 0
        return self.portfolio.position(type_id, region_id).volume


# ---------------------------------------------------------------------------
# Strategy base class + registry
# ---------------------------------------------------------------------------
class Strategy(ABC):
    name: str = "base"
    description: str = ""

    def __init__(self, params: dict[str, Any] | None = None):
        merged = self.default_params()
        if params:
            merged.update(params)
        self.params = merged

    @classmethod
    def default_params(cls) -> dict[str, Any]:
        """Default parameter values (overridable via config)."""
        return {}

    @classmethod
    def param_schema(cls) -> dict[str, dict[str, Any]]:
        """Declare tunable knobs for the GUI/config.
        Format: {param_name: {"type": float|int|bool|str, "default": ...,
                              "min": ..., "max": ..., "help": "..."}}"""
        return {}

    @abstractmethod
    def scan(self, ctx: StrategyContext) -> list[Opportunity]:
        """Pure scan: read ctx, return opportunities. No side effects."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Shared economics helpers (fee-aware margin math)
# ---------------------------------------------------------------------------
def round_trip_margin(
    buy_price: float,
    sell_price: float,
    broker_fee: float,
    sales_tax: float,
    haul_cost: float = 0.0,
) -> tuple[float, float]:
    """Compute (margin_pct, profit_per_unit) for a buy->sell round trip.

    EVE fees: broker fee is charged on order fill value (both sides); sales tax
    is charged on the sell side. haul_cost is an optional per-unit transport cost.
    Returns (0.0, 0.0) if the buy cost is non-positive.
    """
    cost = buy_price * (1.0 + broker_fee) + haul_cost
    rev = sell_price * (1.0 - sales_tax - broker_fee)
    if cost <= 0:
        return 0.0, 0.0
    return (rev - cost) / cost, rev - cost


_REGISTRY: dict[str, type[Strategy]] = {}


def register(cls: type[Strategy]) -> type[Strategy]:
    """Class decorator: add a Strategy to the registry."""
    _REGISTRY[cls.name] = cls
    return cls


def get_strategy(name: str, params: dict[str, Any] | None = None) -> Strategy:
    if name not in _REGISTRY:
        raise KeyError(f"unknown strategy '{name}'. Available: {sorted(_REGISTRY)}")
    return _REGISTRY[name](params)


def available_strategies() -> dict[str, type[Strategy]]:
    return dict(_REGISTRY)
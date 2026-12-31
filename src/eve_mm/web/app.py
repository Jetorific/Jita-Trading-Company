"""Web dashboard application logic.

`WebApp` wraps the engine (config, ESI client, storage, strategies, paper/backtest)
and exposes it as plain methods that return JSON-serializable dicts. Keeping the
logic here (separate from the HTTP plumbing in server.py) makes it unit-testable
without a network or a browser.

Long-running operations (scan/paper/backtest) are submitted to a JobManager and
return a job id; the browser polls `get_job()` for the result.
"""
from __future__ import annotations

import json
import logging
import os

from ..config import load_config, set_kill_switch
from ..esi.client import ESIClient
from ..market.history import HistoryCache
from ..market.universe import Universe
from ..storage.db import MarketDB
from ..strategies import available_strategies, get_strategy
from ..engine.backtest import (SyntheticSource, HistorySource, RecordedSource,
                               run_backtest)
from ..engine.paper import PaperBroker
from ..engine.portfolio import Portfolio
from ..engine.risk import RiskManager
from ..engine.runner import run_strategies, resolve_names
from .jobs import JobManager

log = logging.getLogger("eve_mm.web.app")

# Default backtest universe: the seven basic minerals (liquid, well-defined books).
DEFAULT_BACKTEST_TYPES = [34, 35, 36, 37, 38, 39, 40]


# ---------------------------------------------------------------------------
# serialization helpers (pure functions, easy to test)
# ---------------------------------------------------------------------------
def serialize_opp(opp, names: dict[int, str]) -> dict:
    """Turn an Opportunity into a JSON-friendly dict for the frontend."""
    return {
        "strategy": opp.strategy,
        "type_id": opp.type_id,
        "type_name": names.get(opp.type_id, f"#{opp.type_id}"),
        "region_id": opp.region_id,
        "action": opp.action,
        "price": opp.price,
        "volume": opp.volume,
        "est_margin_pct": opp.est_margin_pct,
        "est_profit_isk": opp.est_profit_isk,
        "rationale": opp.rationale,
    }


def serialize_backtest_result(result) -> dict:
    """Turn a BacktestResult into a JSON-friendly dict (inf profit_factor -> null)."""
    pf = result.profit_factor
    return {
        "strategy_name": result.strategy_name,
        "initial_cash": result.initial_cash,
        "final_equity": result.final_equity,
        "total_pnl": result.total_pnl,
        "total_return_pct": result.total_return_pct,
        "num_trades": result.num_trades,
        "num_round_trips": result.num_round_trips,
        "win_rate": result.win_rate,
        "max_drawdown": result.max_drawdown,
        "max_drawdown_pct": result.max_drawdown_pct,
        "profit_factor": pf if pf != float("inf") else None,
        "equity_curve": [{"ts": ts, "equity": eq} for ts, eq in result.equity_curve],
        "trades": result.trades,
    }


# ---------------------------------------------------------------------------
# WebApp
# ---------------------------------------------------------------------------
class WebApp:
    def __init__(self, config_path: str = "config/config.json",
                 db_path: str = "data/market.db",
                 universe_path: str = "data/universe_cache.json",
                 audit_path: str = "data/audit.log"):
        self.config_path = config_path
        self.cfg = load_config(config_path)
        self.client = ESIClient(self.cfg.esi)
        # check_same_thread=False: the web server serves requests from many threads
        # and runs jobs in the background, all sharing this one connection.
        self.db = MarketDB(db_path, check_same_thread=False)
        self.universe = Universe(cache_path=universe_path)
        self.audit_path = audit_path
        self.jobs = JobManager()

    # --- read-only status --------------------------------------------------
    def status(self) -> dict:
        return {
            "live_trading_allowed": self.cfg.live_trading_allowed,
            "live_enabled": self.cfg.live.enabled,
            "kill_switch": self.cfg.risk.kill_switch,
            "regions": self.cfg.regions,
            "fees": {
                "broker_fee_pct": self.cfg.fees.broker_fee_pct,
                "sales_tax_pct": self.cfg.fees.sales_tax_pct,
            },
            "risk": {
                "max_isk_per_item": self.cfg.risk.max_isk_per_item,
                "max_total_exposure": self.cfg.risk.max_total_exposure,
                "max_orders_per_type": self.cfg.risk.max_orders_per_type,
            },
            "recordings": {str(rid): self.db.recording_count(rid)
                           for rid in self.cfg.regions},
        }

    def strategies(self) -> dict:
        out = {}
        for name, cls in available_strategies().items():
            out[name] = {
                "description": cls.description,
                "param_schema": self._jsonify_schema(cls.param_schema()),
                "defaults": cls.default_params(),
            }
        return out

    @staticmethod
    def _jsonify_schema(schema: dict) -> dict:
        """param_schema stores Python type objects (float/int/...) for validation;
        convert them to strings so the schema is JSON-serializable for the web API."""
        out = {}
        for param, spec in schema.items():
            spec = dict(spec)
            if isinstance(spec.get("type"), type):
                spec["type"] = spec["type"].__name__
            out[param] = spec
        return out

    # --- job endpoints (return a job id) ----------------------------------
    def start_scan(self, params: dict) -> str:
        region_ids = params.get("regions") or self.cfg.regions
        strategy_names = params.get("strategies") or None
        refresh = bool(params.get("refresh", False))
        cache_minutes = float(params.get("cache_minutes", 10.0))

        def run():
            snaps, universe, opps = run_strategies(
                self.cfg, self.client, self.db, region_ids, strategy_names,
                refresh=refresh, cache_minutes=cache_minutes)
            names = resolve_names(self.client, universe, [o.type_id for o in opps])
            return {"opportunities": [serialize_opp(o, names) for o in opps]}

        return self.jobs.submit("scan", run)

    def start_paper(self, params: dict) -> str:
        region_ids = params.get("regions") or self.cfg.regions
        strategy_names = params.get("strategies") or None
        cash = float(params.get("starting_cash", 1_000_000_000))
        fill_model = params.get("fill_model", "competitive")

        def run():
            snaps, universe, opps = run_strategies(
                self.cfg, self.client, self.db, region_ids, strategy_names)
            portfolio = Portfolio(broker_fee=self.cfg.fees.broker_fee_pct,
                                  sales_tax=self.cfg.fees.sales_tax_pct, cash=cash)
            risk = RiskManager(self.cfg, audit_path=self.audit_path)
            broker = PaperBroker(portfolio, risk, fill_model=fill_model)
            _results, stats = broker.process(opps, snaps)
            names = resolve_names(self.client, universe, [o.type_id for o in opps])
            return {
                "stats": {"scanned": stats.scanned, "approved": stats.approved,
                          "rejected": stats.rejected, "filled": stats.filled},
                "portfolio": portfolio.snapshot(),
                "opportunities": [serialize_opp(o, names) for o in opps],
            }

        return self.jobs.submit("paper", run)

    def start_backtest(self, params: dict) -> str:
        strategy_name = params.get("strategy")
        if not strategy_name:
            raise ValueError("backtest requires a 'strategy'")
        source_kind = params.get("source", "synthetic")
        region_id = params.get("region") or (self.cfg.regions[0] if self.cfg.regions
                                             else 10000002)
        type_ids = params.get("type_ids") or DEFAULT_BACKTEST_TYPES
        fill_model = params.get("fill_model", "resting")
        cash = float(params.get("starting_cash", 1_000_000_000))
        steps = int(params.get("steps", 200))
        seed = params.get("seed")

        def run():
            if source_kind == "synthetic":
                src = SyntheticSource(type_ids=type_ids, steps=steps,
                                      region_id=region_id, seed=seed)
            elif source_kind == "recorded":
                src = RecordedSource(self.db, region_id)
            elif source_kind == "history":
                src = HistorySource(HistoryCache(self.client, self.db),
                                    region_id, type_ids)
            else:
                raise ValueError(f"unknown backtest source '{source_kind}'")
            strat = get_strategy(strategy_name, self.cfg.strategies.get(strategy_name, {}))
            result = run_backtest(strat, src, self.cfg, fill_model=fill_model,
                                  initial_cash=cash)
            return serialize_backtest_result(result)

        return self.jobs.submit("backtest", run)

    # --- job polling -------------------------------------------------------
    def get_job(self, job_id: str) -> dict | None:
        job = self.jobs.get(job_id)
        return job.to_dict() if job else None

    def list_jobs(self) -> list[dict]:
        return [j.to_dict() for j in self.jobs.list_jobs()]

    # --- control -----------------------------------------------------------
    def set_killswitch(self, value: bool) -> dict:
        set_kill_switch(self.config_path, value)
        self.cfg.risk.kill_switch = value
        return {"kill_switch": value,
                "live_trading_allowed": self.cfg.live_trading_allowed}

    # --- audit -------------------------------------------------------------
    def audit(self, lines: int = 100) -> list[dict]:
        """Return the most recent audit-log entries (newest last), parsed as JSON."""
        if not os.path.exists(self.audit_path):
            return []
        with open(self.audit_path, "r", encoding="utf-8") as f:
            raw = f.readlines()
        out = []
        for line in raw[-lines:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append({"raw": line})
        return out
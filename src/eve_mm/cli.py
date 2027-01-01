"""Headless command-line entry point.

Usage:
    python -m eve_mm.cli init-config          # write config/config.example.json
    python -m eve_mm.cli auth                 # one-time EVE SSO login
    python -m eve_mm.cli scan [options]       # scan for opportunities (print)
    python -m eve_mm.cli paper [options]      # paper-trade a strategy
    python -m eve_mm.cli backtest [options]   # backtest a strategy on synthetic/history/recorded data
    python -m eve_mm.cli record [options]     # record order-book snapshots for realistic backtests
    python -m eve_mm.cli gui                  # launch desktop dashboard
    python -m eve_mm.cli web [options]        # launch web dashboard (browser UI)

Market data is public (no auth needed for scan/paper). Auth is only required for
live order placement, wallet, and assets.
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from .config import load_config, save_example
from .esi.client import ESIClient, ESIError
from .storage.db import MarketDB
from .strategies import available_strategies, get_strategy
from .engine.runner import run_strategies, resolve_names

# Default backtest universe: the seven basic minerals (liquid, well-defined books).
DEFAULT_BACKTEST_TYPES = [34, 35, 36, 37, 38, 39, 40]

log = logging.getLogger("eve_mm.cli")


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_init_config(_args) -> int:
    save_example("config/config.example.json")
    print("Wrote config/config.example.json — copy to config/config.json and edit.")
    return 0


def cmd_auth(_args) -> int:
    from .esi.auth import AuthManager
    cfg = load_config(_args.config)
    auth = AuthManager(cfg.auth)
    token = auth.get_access_token()
    cid = auth.character_id()
    print("Authenticated. token=%s... character_id=%s" % (token[:12], cid))
    if cid and not cfg.auth.character_id:
        print("Tip: set auth.character_id=%d in config.json to skip re-resolution." % cid)
    return 0


def fmt_isk(v: float) -> str:
    """Abbreviate large ISK values for readable tables (1.2B / 45.6M / 7,890)."""
    av = abs(v)
    if av >= 1e9:
        return f"{v / 1e9:.2f}B"
    if av >= 1e6:
        return f"{v / 1e6:.2f}M"
    if av >= 1e3:
        return f"{v / 1e3:.1f}K"
    return f"{v:,.0f}"


def cmd_scan(args) -> int:
    cfg = load_config(args.config)
    client = ESIClient(cfg.esi)
    db = MarketDB(args.db)
    region_ids = args.region or cfg.regions
    strategy_names = args.strategy or list(available_strategies().keys())

    _, universe, opps = run_strategies(cfg, client, db, region_ids, strategy_names,
                                        refresh=args.refresh, cache_minutes=args.cache_minutes)

    if not opps:
        print("No opportunities found.")
        return 0

    names = resolve_names(client, universe, [o.type_id for o in opps])
    print(f"\n{len(opps)} opportunities (top {min(len(opps), args.limit)} by est. profit):\n")
    hdr = (f"{'strategy':<16}{'type':<30}{'region':<10}{'act':<6}"
           f"{'price':>12}{'vol':>10}{'margin':>9}{'est profit':>13}")
    print(hdr)
    print("-" * len(hdr))
    for o in sorted(opps, key=lambda x: x.est_profit_isk, reverse=True)[: args.limit]:
        tname = names.get(o.type_id, f"#{o.type_id}")[:28]
        print(f"{o.strategy:<16}{tname:<30}{o.region_id:<10}{o.action:<6}"
              f"{fmt_isk(o.price):>12}{fmt_isk(o.volume):>10}"
              f"{o.est_margin_pct:>8.1%}{fmt_isk(o.est_profit_isk):>13}")
    return 0


def cmd_paper(args) -> int:
    from .engine.portfolio import Portfolio
    from .engine.risk import RiskManager
    from .engine.paper import PaperBroker

    cfg = load_config(args.config)
    client = ESIClient(cfg.esi)
    db = MarketDB(args.db)
    region_ids = args.region or cfg.regions
    strategy_names = args.strategy or list(cfg.strategies.keys()) or list(available_strategies().keys())

    snaps, universe, opps = run_strategies(cfg, client, db, region_ids, strategy_names,
                                            refresh=args.refresh, cache_minutes=args.cache_minutes)

    portfolio = Portfolio(broker_fee=cfg.fees.broker_fee_pct, sales_tax=cfg.fees.sales_tax_pct,
                          cash=args.starting_cash)
    risk = RiskManager(cfg, audit_path="data/audit.log")
    broker = PaperBroker(portfolio, risk, fill_model=args.fill_model)

    results, stats = broker.process(opps, snaps)

    print(f"\n=== Paper run ({args.fill_model} fill model) ===")
    print(f"scanned={stats.scanned} approved={stats.approved} rejected={stats.rejected} filled={stats.filled}")
    print(f"cash={portfolio.cash:,.0f}  realized_pnl={portfolio.realized_pnl:,.0f}  "
          f"exposure={portfolio.total_exposure():,.0f}")
    print(f"\nopen positions:")
    for p in portfolio.positions.values():
        if p.volume > 0:
            tname = universe._types[p.type_id].name if p.type_id in universe._types else f"#{p.type_id}"
            print(f"  {tname[:28]:<28} r{p.region_id}  vol={p.volume:,}  avg_cost={p.avg_cost:,.2f}")
    print("\n(rejected/filled decisions logged to data/audit.log)")
    return 0


def cmd_gui(args) -> int:
    try:
        from .gui.app import run_gui
    except ImportError as e:
        print("GUI requires tkinter (python3-tk). On Debian/Ubuntu: sudo apt install python3-tk")
        print(f"Import error: {e}")
        return 1
    return run_gui(args.config)


def cmd_web(args) -> int:
    from .web.server import run_web
    return run_web(config_path=args.config, host=args.host, port=args.port)


def _parse_type_ids(s: str | None) -> list[int] | None:
    if not s:
        return None
    out = []
    for part in s.split(","):
        part = part.strip()
        if part:
            out.append(int(part))
    return out or None


def cmd_backtest(args) -> int:
    from .engine.backtest import SyntheticSource, HistorySource, RecordedSource, run_backtest
    from .market.history import HistoryCache

    cfg = load_config(args.config)
    client = ESIClient(cfg.esi)
    db = MarketDB(args.db)
    type_ids = _parse_type_ids(args.type_ids) or DEFAULT_BACKTEST_TYPES
    region_id = args.region or (cfg.regions[0] if cfg.regions else 10000002)

    if args.source == "synthetic":
        source = SyntheticSource(type_ids=type_ids, steps=args.steps,
                                 region_id=region_id, seed=args.seed)
    elif args.source == "recorded":
        source = RecordedSource(db, region_id, max_snapshots=args.max_snapshots)
    else:  # history
        cache = HistoryCache(client, db)
        source = HistorySource(cache, region_id, type_ids, refresh=args.refresh)

    strat = get_strategy(args.strategy, cfg.strategies.get(args.strategy, {}))
    print(f"Backtesting '{args.strategy}' on {args.source} data "
          f"(fill_model={args.fill_model})...\n")
    result = run_backtest(strat, source, cfg, fill_model=args.fill_model,
                          initial_cash=args.starting_cash,
                          order_duration_days=args.order_duration_days,
                          price_improvement=args.price_improvement)
    print(result.summary())
    return 0


def _run_auto_backtest(cfg, db, region_id: int, args) -> None:
    """Run a backtest against the recorded snapshots for one region and print it."""
    from .engine.backtest import RecordedSource, run_backtest
    try:
        strat = get_strategy(args.strategy, cfg.strategies.get(args.strategy, {}))
    except KeyError as e:
        print(f"auto-backtest skipped: {e}")
        return
    source = RecordedSource(db, region_id)
    result = run_backtest(strat, source, cfg, fill_model=args.fill_model,
                          initial_cash=args.starting_cash,
                          order_duration_days=args.order_duration_days,
                          price_improvement=args.price_improvement)
    print(f"\n--- auto-backtest: {args.strategy} on recorded data (region {region_id}, "
          f"{db.recording_count(region_id)} snapshots) ---")
    print(result.summary())


def cmd_record(args) -> int:
    if args.auto_backtest and not args.strategy:
        print("--auto-backtest requires --strategy NAME", file=sys.stderr)
        return 2

    cfg = load_config(args.config)
    client = ESIClient(cfg.esi)
    db = MarketDB(args.db)
    region_ids = args.region or cfg.regions
    type_ids = _parse_type_ids(args.type_ids)

    def record_once() -> None:
        for rid in region_ids:
            orders = client.get_region_order_pages(rid)
            if type_ids:
                orders = [o for o in orders if o.type_id in type_ids]
            db.record_snapshot(rid, orders)
            if args.prune:
                deleted = db.prune_snapshots(rid, args.prune)
                if deleted:
                    print(f"  pruned {deleted} old recordings (region {rid})")
            print(f"recorded {len(orders)} orders for region {rid} "
                  f"({db.recording_count(rid)} total recordings)")

    def maybe_backtest(count: int) -> None:
        if not args.auto_backtest:
            return
        if args.backtest_every and count % args.backtest_every != 0:
            return
        for rid in region_ids:
            _run_auto_backtest(cfg, db, rid, args)

    if args.loop:
        print(f"Recording every {args.interval:.0f}s (Ctrl-C to stop)..."
              + (f" auto-backtesting '{args.strategy}' every {args.backtest_every} recording(s)"
                 if args.auto_backtest else ""))
        count = 0
        try:
            while True:
                record_once()
                count += 1
                maybe_backtest(count)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nStopped recording.")
    else:
        record_once()
        maybe_backtest(1)
    return 0


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="eve_mm", description="EVE Online automated market maker")
    p.add_argument("--config", default="config/config.json", help="path to config.json")
    p.add_argument("--db", default="data/market.db", help="path to sqlite cache")
    p.add_argument("--log-level", default="INFO",
                   choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                   help="console + full-log verbosity (error log always captures WARNING+)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init-config", help="write config/config.example.json")
    sub.add_parser("auth", help="run EVE SSO login")

    for name in ("scan", "paper"):
        sp = sub.add_parser(name)
        sp.add_argument("--region", type=int, action="append",
                        help="region id to scan (repeatable; default: config regions)")
        sp.add_argument("--strategy", action="append",
                        help="strategy name (repeatable; default: all/configured)")
        sp.add_argument("--refresh", action="store_true", help="force re-fetch, ignore cache")
        sp.add_argument("--cache-minutes", type=float, default=10.0, help="snapshot cache freshness")
        sp.add_argument("--limit", type=int, default=25, help="max rows to print (scan)")
        if name == "paper":
            sp.add_argument("--starting-cash", type=float, default=1_000_000_000)
            sp.add_argument("--fill-model", choices=["competitive", "match"], default="competitive")

    bt = sub.add_parser("backtest", help="backtest a strategy on synthetic/history/recorded data")
    bt.add_argument("--strategy", required=True, help="strategy name to backtest")
    bt.add_argument("--source", choices=["synthetic", "history", "recorded"], default="synthetic",
                    help="data source (default: synthetic)")
    bt.add_argument("--steps", type=int, default=200, help="number of time steps (synthetic)")
    bt.add_argument("--seed", type=int, default=None, help="random seed (synthetic, for reproducibility)")
    bt.add_argument("--region", type=int, default=None, help="region id (default: first config region)")
    bt.add_argument("--type-ids", type=str, default=None,
                    help="comma-separated type ids (default: the 7 basic minerals)")
    bt.add_argument("--max-snapshots", type=int, default=None,
                    help="limit how many recorded snapshots to replay (recorded source)")
    bt.add_argument("--fill-model", choices=["competitive", "match", "resting", "queue"], default="resting",
                    help="fill simulation model (default: resting = realistic; queue adds queue-position)")
    bt.add_argument("--order-duration-days", type=float, default=90.0,
                    help="resting orders expire after this many days (EVE market orders have a "
                         "limited duration; default 90). Pass 0 or a negative value to disable expiry.")
    bt.add_argument("--price-improvement", action="store_true",
                    help="fill immediate (competitive/match) orders at the opposite side's best "
                         "price (price improvement) instead of their emitted price")
    bt.add_argument("--starting-cash", type=float, default=1_000_000_000)
    bt.add_argument("--refresh", action="store_true", help="re-fetch history, ignore cache")

    rec = sub.add_parser("record", help="record order-book snapshots for realistic backtests")
    rec.add_argument("--region", type=int, action="append",
                     help="region id to record (repeatable; default: config regions)")
    rec.add_argument("--type-ids", type=str, default=None,
                     help="comma-separated type ids to keep (default: all orders)")
    rec.add_argument("--loop", action="store_true", help="keep recording on an interval")
    rec.add_argument("--interval", type=float, default=600.0, help="seconds between recordings (loop)")
    rec.add_argument("--prune", type=int, default=None,
                     help="keep only the last N recordings per region")
    rec.add_argument("--auto-backtest", action="store_true",
                     help="run a backtest against the recorded data after recording")
    rec.add_argument("--strategy", type=str, default=None,
                     help="strategy to auto-backtest (required with --auto-backtest)")
    rec.add_argument("--backtest-every", type=int, default=1,
                     help="run the auto-backtest every N recordings (default: every one)")
    rec.add_argument("--fill-model", choices=["competitive", "match", "resting", "queue"], default="resting",
                     help="fill model for the auto-backtest (default: resting)")
    rec.add_argument("--order-duration-days", type=float, default=90.0,
                     help="resting orders expire after this many days in the auto-backtest "
                          "(default 90). Pass 0 or a negative value to disable expiry.")
    rec.add_argument("--price-improvement", action="store_true",
                     help="fill immediate orders at the opposite side's best price (price "
                          "improvement) in the auto-backtest")
    rec.add_argument("--starting-cash", type=float, default=1_000_000_000)

    sub.add_parser("gui", help="launch desktop dashboard")

    web = sub.add_parser("web", help="launch web dashboard (browser UI)")
    web.add_argument("--host", default="127.0.0.1",
                     help="bind address (default: 127.0.0.1, local only)")
    web.add_argument("--port", type=int, default=8777, help="port (default: 8777)")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    from .logging_setup import setup_logging
    setup_logging(level=getattr(logging, args.log_level))

    handlers = {
        "init-config": cmd_init_config,
        "auth": cmd_auth,
        "scan": cmd_scan,
        "paper": cmd_paper,
        "backtest": cmd_backtest,
        "record": cmd_record,
        "gui": cmd_gui,
        "web": cmd_web,
    }
    try:
        return handlers[args.command](args)
    except ESIError as e:
        log.error("ESI error in %s: %s", args.command, e)
        print(f"ESI error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception:  # noqa: BLE001 - last-resort: log the full traceback, then exit
        log.exception("unexpected error in %s", args.command)
        print("Unexpected error — see data/logs/eve_mm_error.log for the traceback.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
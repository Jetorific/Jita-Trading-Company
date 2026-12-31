"""Tkinter desktop dashboard (v1).

Tabs:
  - Market Scan: pick regions + strategies, scan live ESI, view opportunities.
  - Paper Trade: run a strategy in paper mode, view fills + portfolio P&L.
  - Control: config summary, LIVE-trading gate status, kill switch.
  - Audit Log: tail data/audit.log.

Threading: scans/paper runs happen in a background worker thread (ESI fetches are
slow). Results are posted to a queue and applied on the main thread via after().
Never touch tkinter widgets from a worker thread.

NOTE: requires tkinter (python3-tk on Debian/Ubuntu). Cannot run headless.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

from ..config import load_config, set_kill_switch
from ..esi.client import ESIClient
from ..storage.db import MarketDB
from ..strategies import available_strategies
from ..engine.runner import run_strategies, resolve_names
from ..engine.portfolio import Portfolio
from ..engine.risk import RiskManager
from ..engine.paper import PaperBroker

log = logging.getLogger("eve_mm.gui")

AUDIT_PATH = "data/audit.log"


def fmt_isk(v: float) -> str:
    av = abs(v)
    if av >= 1e9:
        return f"{v / 1e9:.2f}B"
    if av >= 1e6:
        return f"{v / 1e6:.2f}M"
    if av >= 1e3:
        return f"{v / 1e3:.1f}K"
    return f"{v:,.0f}"


class App(tk.Tk):
    def __init__(self, config_path: str = "config/config.json"):
        super().__init__()
        self.title("Jita Trading Company — Automated Market Maker")
        self.geometry("1150x720")
        self.config_path = config_path
        self.cfg = load_config(config_path)
        self.client = ESIClient(self.cfg.esi)
        self.db = MarketDB("data/market.db")
        self.q: queue.Queue = queue.Queue()
        self._busy = False
        self._build_ui()
        self.after(100, self._poll_queue)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        notebook = ttk.Notebook(self)
        notebook.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        self._build_scan_tab(notebook)
        self._build_paper_tab(notebook)
        self._build_backtest_tab(notebook)
        self._build_control_tab(notebook)
        self._build_audit_tab(notebook)

        self.status_var = tk.StringVar(value="Ready. (paper mode — no real orders)")
        bar = ttk.Label(self, textvariable=self.status_var, relief=tk.SUNKEN,
                        anchor=tk.W, padding=4)
        bar.pack(fill=tk.X, side=tk.BOTTOM)

    def _build_scan_tab(self, notebook):
        tab = ttk.Frame(notebook)
        notebook.add(tab, text="Market Scan")

        controls = ttk.Frame(tab)
        controls.pack(fill=tk.X, padx=8, pady=8)

        ttk.Label(controls, text="Regions (comma-separated ids):").grid(row=0, column=0, sticky="w")
        self.region_var = tk.StringVar(value=",".join(str(r) for r in self.cfg.regions))
        ttk.Entry(controls, textvariable=self.region_var, width=30).grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(controls, text="Strategies:").grid(row=1, column=0, sticky="w", pady=4)
        strat_frame = ttk.Frame(controls)
        strat_frame.grid(row=1, column=1, sticky="w", padx=4)
        self.strategy_vars = {}
        for i, name in enumerate(available_strategies().keys()):
            var = tk.BooleanVar(value=True)
            self.strategy_vars[name] = var
            ttk.Checkbutton(strat_frame, text=name, variable=var).grid(row=0, column=i, padx=4)

        self.scan_btn = ttk.Button(controls, text="Scan", command=self._start_scan)
        self.scan_btn.grid(row=0, column=2, rowspan=2, padx=8, sticky="ns")

        cols = ("strategy", "type", "region", "action", "price", "vol", "margin", "profit", "rationale")
        self.scan_tree = ttk.Treeview(tab, columns=cols, show="headings", height=20)
        widths = {"strategy": 110, "type": 200, "region": 70, "action": 50,
                  "price": 90, "vol": 80, "margin": 70, "profit": 100, "rationale": 320}
        for c in cols:
            self.scan_tree.heading(c, text=c.title())
            self.scan_tree.column(c, width=widths[c], anchor="w")
        self.scan_tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

    def _build_paper_tab(self, notebook):
        tab = ttk.Frame(notebook)
        notebook.add(tab, text="Paper Trade")

        controls = ttk.Frame(tab)
        controls.pack(fill=tk.X, padx=8, pady=8)

        ttk.Label(controls, text="Starting cash (ISK):").grid(row=0, column=0, sticky="w")
        self.cash_var = tk.StringVar(value="1000000000")
        ttk.Entry(controls, textvariable=self.cash_var, width=16).grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(controls, text="Fill model:").grid(row=0, column=2, sticky="w", padx=(12, 0))
        self.fill_var = tk.StringVar(value="competitive")
        ttk.Combobox(controls, textvariable=self.fill_var, width=13,
                     values=("competitive", "match"), state="readonly").grid(row=0, column=3, sticky="w", padx=4)

        self.paper_btn = ttk.Button(controls, text="Run Paper Trade", command=self._start_paper)
        self.paper_btn.grid(row=0, column=4, padx=12)

        self.paper_summary = ttk.Label(tab, text="No paper run yet.", anchor="w", padding=4)
        self.paper_summary.pack(fill=tk.X, padx=8)

        cols = ("type", "region", "volume", "avg_cost")
        self.pos_tree = ttk.Treeview(tab, columns=cols, show="headings", height=12)
        for c in cols:
            self.pos_tree.heading(c, text=c.title())
            self.pos_tree.column(c, width=150, anchor="w")
        self.pos_tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

    def _build_backtest_tab(self, notebook):
        tab = ttk.Frame(notebook)
        notebook.add(tab, text="Backtest")

        controls = ttk.Frame(tab)
        controls.pack(fill=tk.X, padx=8, pady=8)
        strat_names = list(available_strategies().keys())

        ttk.Label(controls, text="Strategy:").grid(row=0, column=0, sticky="w")
        self.bt_strategy_var = tk.StringVar(value=strat_names[0] if strat_names else "")
        ttk.Combobox(controls, textvariable=self.bt_strategy_var, width=16, values=strat_names,
                     state="readonly").grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(controls, text="Source:").grid(row=0, column=2, sticky="w", padx=(12, 0))
        self.bt_source_var = tk.StringVar(value="synthetic")
        ttk.Combobox(controls, textvariable=self.bt_source_var, width=11,
                     values=("synthetic", "history", "recorded"),
                     state="readonly").grid(row=0, column=3, sticky="w", padx=4)

        ttk.Label(controls, text="Fill model:").grid(row=0, column=4, sticky="w", padx=(12, 0))
        self.bt_fill_var = tk.StringVar(value="resting")
        ttk.Combobox(controls, textvariable=self.bt_fill_var, width=12,
                     values=("competitive", "match", "resting"),
                     state="readonly").grid(row=0, column=5, sticky="w", padx=4)

        ttk.Label(controls, text="Steps:").grid(row=1, column=0, sticky="w", pady=4)
        self.bt_steps_var = tk.StringVar(value="200")
        ttk.Entry(controls, textvariable=self.bt_steps_var, width=8).grid(row=1, column=1, sticky="w", padx=4)

        ttk.Label(controls, text="Seed:").grid(row=1, column=2, sticky="w", padx=(12, 0))
        self.bt_seed_var = tk.StringVar(value="42")
        ttk.Entry(controls, textvariable=self.bt_seed_var, width=8).grid(row=1, column=3, sticky="w", padx=4)

        ttk.Label(controls, text="Region:").grid(row=1, column=4, sticky="w", padx=(12, 0))
        self.bt_region_var = tk.StringVar(value=str(self.cfg.regions[0]) if self.cfg.regions else "10000002")
        ttk.Entry(controls, textvariable=self.bt_region_var, width=10).grid(row=1, column=5, sticky="w", padx=4)

        ttk.Label(controls, text="Type ids:").grid(row=2, column=0, sticky="w")
        self.bt_types_var = tk.StringVar(value="34,35,36,37,38,39,40")
        ttk.Entry(controls, textvariable=self.bt_types_var, width=24).grid(row=2, column=1, columnspan=3, sticky="w", padx=4)

        ttk.Label(controls, text="Starting cash:").grid(row=2, column=4, sticky="w", padx=(12, 0))
        self.bt_cash_var = tk.StringVar(value="1000000000")
        ttk.Entry(controls, textvariable=self.bt_cash_var, width=14).grid(row=2, column=5, sticky="w", padx=4)

        self.bt_btn = ttk.Button(controls, text="Run Backtest", command=self._start_backtest)
        self.bt_btn.grid(row=0, column=6, rowspan=3, padx=12, sticky="ns")

        self.bt_summary = ttk.Label(tab, text="No backtest run yet.", anchor="w",
                                    padding=4, justify="left")
        self.bt_summary.pack(fill=tk.X, padx=8)

        self.bt_canvas = tk.Canvas(tab, height=180, bg="white", highlightthickness=1,
                                    highlightbackground="gray")
        self.bt_canvas.pack(fill=tk.X, padx=8, pady=4)

        cols = ("ts", "type", "region", "action", "price", "volume", "pnl")
        self.bt_tree = ttk.Treeview(tab, columns=cols, show="headings", height=8)
        for c in cols:
            self.bt_tree.heading(c, text=c.title())
            self.bt_tree.column(c, width=110, anchor="w")
        self.bt_tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

    def _build_control_tab(self, notebook):
        tab = ttk.Frame(notebook)
        notebook.add(tab, text="Control")

        body = ttk.Frame(tab)
        body.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        ttk.Label(body, text="Configuration", font=("TkDefaultFont", 11, "bold")).grid(row=0, column=0, sticky="w")
        info = (
            f"Config file:      {self.config_path}\n"
            f"Regions:          {', '.join(str(r) for r in self.cfg.regions)}\n"
            f"Broker fee:       {self.cfg.fees.broker_fee_pct:.2%}\n"
            f"Sales tax:        {self.cfg.fees.sales_tax_pct:.2%}\n"
            f"Max ISK / item:   {fmt_isk(self.cfg.risk.max_isk_per_item)}\n"
            f"Max total exposure: {fmt_isk(self.cfg.risk.max_total_exposure)}\n"
        )
        ttk.Label(body, text=info, justify="left").grid(row=1, column=0, sticky="w", pady=6)

        live = self.cfg.live_trading_allowed
        gate_text = ("LIVE TRADING: ENABLED  ⚠ real orders will be placed"
                     if live else
                     "LIVE TRADING: DISABLED (paper mode — safe)")
        self.gate_var = tk.StringVar(value=gate_text)
        gate_label = ttk.Label(body, textvariable=self.gate_var,
                               font=("TkDefaultFont", 11, "bold"),
                               foreground="red" if live else "green")
        gate_label.grid(row=2, column=0, sticky="w", pady=10)

        ttk.Label(body, text="To enable live trading, edit config.json:\n"
                             "  live_trading.enabled = true  AND  risk.kill_switch = false\n"
                             "The kill switch below blocks live orders for this session and persists to config.",
                  justify="left").grid(row=3, column=0, sticky="w")

        self.kill_var = tk.BooleanVar(value=self.cfg.risk.kill_switch)
        ttk.Checkbutton(body, text="KILL SWITCH (block all live orders)",
                        variable=self.kill_var, command=self._toggle_kill).grid(row=4, column=0, sticky="w", pady=10)

    def _build_audit_tab(self, notebook):
        tab = ttk.Frame(notebook)
        notebook.add(tab, text="Audit Log")
        top = ttk.Frame(tab)
        top.pack(fill=tk.X, padx=8, pady=4)
        ttk.Button(top, text="Refresh", command=self._load_audit).pack(side=tk.LEFT)
        self.audit_text = scrolledtext.ScrolledText(tab, height=30, wrap=tk.NONE)
        self.audit_text.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self._load_audit()

    # ------------------------------------------------------------- actions
    def _set_busy(self, busy: bool, msg: str = ""):
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.scan_btn.config(state=state)
        self.paper_btn.config(state=state)
        self.bt_btn.config(state=state)
        if msg:
            self.status_var.set(msg)

    def _parse_regions(self) -> list[int]:
        out = []
        for part in self.region_var.get().split(","):
            part = part.strip()
            if part:
                try:
                    out.append(int(part))
                except ValueError:
                    messagebox.showerror("Invalid region", f"'{part}' is not an integer region id.")
                    return []
        return out

    def _start_scan(self):
        if self._busy:
            return
        regions = self._parse_regions()
        if not regions:
            return
        strategies = [n for n, v in self.strategy_vars.items() if v.get()]
        if not strategies:
            messagebox.showwarning("No strategies", "Select at least one strategy.")
            return
        self._set_busy(True, "Scanning live ESI data... (first Jita fetch can take a few minutes)")
        threading.Thread(target=self._scan_worker, args=(regions, strategies), daemon=True).start()

    def _scan_worker(self, regions, strategies):
        try:
            _, universe, opps = run_strategies(self.cfg, self.client, self.db, regions, strategies)
            names = resolve_names(self.client, universe, [o.type_id for o in opps])
            self.q.put(("scan_done", (opps, names)))
        except Exception as e:  # noqa: BLE001
            log.exception("scan failed")
            self.q.put(("error", f"Scan failed: {e}"))

    def _start_paper(self):
        if self._busy:
            return
        regions = self._parse_regions()
        if not regions:
            return
        strategies = [n for n, v in self.strategy_vars.items() if v.get()]
        try:
            cash = float(self.cash_var.get())
        except ValueError:
            messagebox.showerror("Invalid cash", "Starting cash must be a number.")
            return
        self._set_busy(True, "Running paper trade...")
        threading.Thread(target=self._paper_worker,
                         args=(regions, strategies, cash, self.fill_var.get()),
                         daemon=True).start()

    def _paper_worker(self, regions, strategies, cash, fill_model):
        try:
            snaps, universe, opps = run_strategies(self.cfg, self.client, self.db, regions, strategies)
            portfolio = Portfolio(broker_fee=self.cfg.fees.broker_fee_pct,
                                  sales_tax=self.cfg.fees.sales_tax_pct, cash=cash)
            risk = RiskManager(self.cfg, audit_path=AUDIT_PATH)
            broker = PaperBroker(portfolio, risk, fill_model=fill_model)
            results, stats = broker.process(opps, snaps)
            self.q.put(("paper_done", (stats, portfolio, universe)))
        except Exception as e:  # noqa: BLE001
            log.exception("paper trade failed")
            self.q.put(("error", f"Paper trade failed: {e}"))

    def _parse_type_ids(self, s: str) -> list[int]:
        out = []
        for part in s.split(","):
            part = part.strip()
            if part:
                try:
                    out.append(int(part))
                except ValueError:
                    pass
        return out or [34, 35, 36, 37, 38, 39, 40]

    def _start_backtest(self):
        if self._busy:
            return
        try:
            steps = int(self.bt_steps_var.get())
            seed = int(self.bt_seed_var.get()) if self.bt_seed_var.get().strip() else None
            cash = float(self.bt_cash_var.get())
            region = int(self.bt_region_var.get())
        except ValueError:
            messagebox.showerror("Invalid input", "Steps / seed / cash / region must be valid numbers.")
            return
        type_ids = self._parse_type_ids(self.bt_types_var.get())
        self._set_busy(True, "Running backtest...")
        threading.Thread(target=self._backtest_worker,
                         args=(self.bt_strategy_var.get(), self.bt_source_var.get(),
                               self.bt_fill_var.get(), steps, seed, region, type_ids, cash),
                         daemon=True).start()

    def _backtest_worker(self, strategy_name, source, fill_model, steps, seed, region,
                         type_ids, cash):
        try:
            from ..engine.backtest import (SyntheticSource, HistorySource, RecordedSource,
                                           run_backtest)
            from ..market.history import HistoryCache
            from ..strategies import get_strategy

            if source == "synthetic":
                src = SyntheticSource(type_ids=type_ids, steps=steps, region_id=region, seed=seed)
            elif source == "recorded":
                src = RecordedSource(self.db, region)
            else:  # history
                src = HistorySource(HistoryCache(self.client, self.db), region, type_ids)
            strat = get_strategy(strategy_name, self.cfg.strategies.get(strategy_name, {}))
            result = run_backtest(strat, src, self.cfg, fill_model=fill_model, initial_cash=cash)
            self.q.put(("backtest_done", result))
        except Exception as e:  # noqa: BLE001
            log.exception("backtest failed")
            self.q.put(("error", f"Backtest failed: {e}"))

    def _draw_equity_curve(self, equity_curve):
        canvas = self.bt_canvas
        canvas.delete("all")
        if not equity_curve or len(equity_curve) < 2:
            canvas.create_text(10, 10, anchor="nw", text="(not enough data to plot)", fill="gray")
            return
        w = max(canvas.winfo_width(), 600)
        h = 180
        pad = 34
        vals = [eq for _, eq in equity_curve]
        vmin, vmax = min(vals), max(vals)
        if vmax == vmin:
            vmax = vmin + 1
        n = len(vals)
        coords = []
        for i, eq in enumerate(vals):
            x = pad + (w - 2 * pad) * i / (n - 1)
            y = h - pad - (h - 2 * pad) * (eq - vmin) / (vmax - vmin)
            coords.extend([x, y])
        canvas.create_line(pad, h - pad, w - pad, h - pad, fill="black")   # x-axis
        canvas.create_line(pad, pad, pad, h - pad, fill="black")           # y-axis
        canvas.create_line(*coords, fill="blue", width=2)                  # equity line
        canvas.create_text(pad + 2, 8, anchor="nw", text=f"peak {fmt_isk(vmax)}", fill="gray")
        canvas.create_text(pad + 2, h - pad - 14, anchor="nw", text=f"trough {fmt_isk(vmin)}", fill="gray")

    def _on_backtest_done(self, result):
        self._set_busy(False)
        self.bt_summary.config(text=result.summary())
        self._draw_equity_curve(result.equity_curve)
        self.bt_tree.delete(*self.bt_tree.get_children())
        for t in result.trades:
            pnl = f"{t['pnl']:,.0f}" if t["pnl"] is not None else "-"
            self.bt_tree.insert("", tk.END, values=(
                t["ts"], t["type_id"], t["region_id"], t["action"],
                f"{t['price']:,.2f}", f"{t['volume']:,}", pnl))
        self.status_var.set(f"Backtest complete: {result.num_trades} trades, "
                            f"P&L {fmt_isk(result.total_pnl)}.")

    def _toggle_kill(self):
        val = self.kill_var.get()
        try:
            set_kill_switch(self.config_path, val)
        except OSError as e:
            messagebox.showerror("Kill switch", f"Could not persist kill switch: {e}")
        self.cfg.risk.kill_switch = val
        live = self.cfg.live_trading_allowed
        self.gate_var.set("LIVE TRADING: ENABLED  ⚠ real orders will be placed" if live
                          else "LIVE TRADING: DISABLED (paper mode — safe)")
        self.status_var.set(f"Kill switch {'ON (live blocked)' if val else 'OFF'}.")

    def _load_audit(self):
        self.audit_text.delete("1.0", tk.END)
        if not os.path.exists(AUDIT_PATH):
            self.audit_text.insert(tk.END, "(no audit log yet)")
            return
        with open(AUDIT_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        for line in lines[-200:]:
            self.audit_text.insert(tk.END, line)
        self.audit_text.see(tk.END)

    # ------------------------------------------------------ queue polling
    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "scan_done":
                    self._on_scan_done(*payload)
                elif kind == "paper_done":
                    self._on_paper_done(*payload)
                elif kind == "backtest_done":
                    self._on_backtest_done(payload)
                elif kind == "error":
                    self._set_busy(False)
                    self.status_var.set(payload)
                    messagebox.showerror("Error", payload)
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _on_scan_done(self, opps, names):
        self._set_busy(False)
        self.scan_tree.delete(*self.scan_tree.get_children())
        for o in sorted(opps, key=lambda x: x.est_profit_isk, reverse=True):
            tname = names.get(o.type_id, f"#{o.type_id}")
            self.scan_tree.insert("", tk.END, values=(
                o.strategy, tname, o.region_id, o.action,
                fmt_isk(o.price), fmt_isk(o.volume),
                f"{o.est_margin_pct:.1%}", fmt_isk(o.est_profit_isk), o.rationale))
        self.status_var.set(f"Scan complete: {len(opps)} opportunities.")

    def _on_paper_done(self, stats, portfolio, universe):
        self._set_busy(False)
        self.paper_summary.config(
            text=(f"scanned={stats.scanned}  approved={stats.approved}  "
                  f"rejected={stats.rejected}  filled={stats.filled}  |  "
                  f"cash={fmt_isk(portfolio.cash)}  realized P&L={fmt_isk(portfolio.realized_pnl)}  "
                  f"exposure={fmt_isk(portfolio.total_exposure())}"))
        self.pos_tree.delete(*self.pos_tree.get_children())
        for p in portfolio.positions.values():
            if p.volume > 0:
                tname = universe._types[p.type_id].name if p.type_id in universe._types else f"#{p.type_id}"
                self.pos_tree.insert("", tk.END, values=(tname, p.region_id, f"{p.volume:,}", f"{p.avg_cost:,.2f}"))
        self.status_var.set("Paper trade complete.")


def run_gui(config_path: str = "config/config.json") -> int:
    from ..logging_setup import setup_logging
    setup_logging()
    log.info("starting GUI (config=%s)", config_path)
    try:
        app = App(config_path)
        app.mainloop()
    except Exception:  # noqa: BLE001 - last-resort: capture the traceback to the error log
        log.exception("GUI crashed")
        raise
    return 0
# Jita Trading Company

An **automated market-making bot for EVE Online**. It pulls live market data from
EVE's official API (ESI), finds profitable buy/sell opportunities with pluggable
strategies, and can place/cancel/reprice market orders — **paper-trading by
default**, with real trading gated behind an explicit opt-in and a kill switch.

The primary goal is **experimentation**: tweak and test trading algorithms to learn
how real market makers and quant firms operate.

> ⚠️ **Safety / EULA:** this bot trades markets only. It does **not** automate
> gameplay (no ship control, autopilot, or input injection) — that would violate
> CCP's EULA. The human flies; the bot trades. See `agents.md` §2.

## Quick start

```bash
# 1. set up the environment with uv (recommended): creates .venv from
#    pyproject.toml + uv.lock and installs the project + its one dependency
uv sync
#    ...or with plain pip (Python 3.10+):
#    python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt

# 2. create your config (then edit regions, fees, risk limits)
uv run python -m eve_mm.cli init-config
cp config/config.example.json config/config.json

# 3. (optional, only for LIVE trading) one-time EVE SSO login
#    register an app at https://developers.eveonline.com first — see agents.md §5
uv run python -m eve_mm.cli auth

# 4. scan for opportunities (public market data, no auth needed)
uv run python -m eve_mm.cli scan --region 10000002

# 5. paper-trade a strategy (simulated fills, zero real ISK)
uv run python -m eve_mm.cli paper --region 10000002 --strategy spread_capture

# 6. backtest a strategy on synthetic or real historical data (P&L + drawdown)
uv run python -m eve_mm.cli backtest --strategy spread_capture --source synthetic --steps 200 --seed 42
uv run python -m eve_mm.cli backtest --strategy spread_capture --source history --region 10000002 --type-ids 34,35,36

# 7. record real order books over time, then backtest against them (most realistic)
uv run python -m eve_mm.cli record --region 10000002 --loop --interval 600 --prune 200
uv run python -m eve_mm.cli backtest --strategy spread_capture --source recorded --region 10000002

# 8. web dashboard (Scan / Paper / Backtest / Control / Audit tabs, in your browser)
uv run python -m eve_mm.cli web          # -> http://127.0.0.1:8777

# 9. desktop dashboard (same tabs, tkinter; needs a display + python3-tk)
uv run python -m eve_mm.cli gui
```

Run everything from the repo root. `uv run` uses the project's `.venv` (where
`uv sync` installed `eve_mm`), so no `PYTHONPATH` fiddling is needed. Without uv,
prefix commands with `PYTHONPATH=src` (e.g. `PYTHONPATH=src python -m eve_mm.cli scan`).

## Strategies

Built-in (see `src/eve_mm/strategies/`):

| Name | Idea |
|---|---|
| `spread_capture` | Quote both sides of the bid/ask spread in one region (market making). Tunable `inventory_skew` (default 0.0): when > 0 and a portfolio is available (backtest/paper), both quotes shift down in proportion to how much of the type is held — sell harder, buy softer as inventory builds. |
| `regional_arb` | Buy at the ask in one region, sell at the bid in another (cross-region arb). |
| `buy_order_fill` | Find the strongest buy orders and sell into them profitably (demand-driven). |

**Adding your own:** subclass `Strategy`, implement `scan(ctx)`, decorate with
`@register`, and import it in `strategies/__init__.py`. Strategies are pure
(side-effect-free) — they emit `Opportunity` objects; the engine handles risk
checks, paper/live execution, and audit logging. Full walkthrough in `agents.md` §6.

## Backtesting

Evaluate a strategy tweak before risking ISK:

```bash
python -m eve_mm.cli backtest --strategy spread_capture --source synthetic --steps 200 --seed 42 --fill-model resting
```

- **Data sources:** `synthetic` (generated order books, great for parameter sweeps),
  `history` (real ESI daily bars — approximate), or `recorded` (real order books you
  captured with `cli record` — the most realistic path).
- **Fill models:** `competitive` (optimistic), `match` (conservative), `resting`
  (realistic passive bound — orders fill only when the market moves through them), or
  `queue` (resting **plus queue position and proportional fills**: an order fills only
  once the volume queued ahead of it is consumed, then fills incrementally capped by the
  opposite-side book depth — the most conservative/realistic model).
- **Order expiry:** `--order-duration-days` (default 90 = EVE's standard order duration;
  pass 0/negative to disable). In the `resting`/`queue` models an unfilled order expires
  after this long, freeing its (type, region, action) slot so the strategy can re-quote
  instead of being blocked by a stale order.
- **Price improvement:** `--price-improvement` makes immediate (crossing) orders in the
  `competitive`/`match` models fill at the opposite side's best price rather than the
  order's own emitted price (more realistic for taker-style fills).
- **Metrics reported:** total P&L, win rate, max drawdown, profit factor, equity curve
  (plotted in the dashboards' Backtest tab).

To build the most realistic data, record live order books over time and auto-backtest
as they accumulate:

```bash
python -m eve_mm.cli record --region 10000002 --loop --interval 600 --prune 200 \
    --auto-backtest --strategy spread_capture --backtest-every 6
```

Details + known limitations in `agents.md` §9.

## Dashboards

Two UIs over the same UI-agnostic engine (`engine/runner.py`):

| | Command | Notes |
|---|---|---|
| **Web** | `python -m eve_mm.cli web` | Open http://127.0.0.1:8777. Stdlib HTTP server + single-file frontend — no tkinter, no build step, no JS dependencies. Long operations (scan/paper/backtest) run as background jobs the page polls. `--host` / `--port` to change binding (defaults to local-only). |
| **Desktop** | `python -m eve_mm.cli gui` | tkinter; needs a display + `python3-tk`. |

Both expose the same five views: **Scan** (live opportunities), **Paper**
(simulated run + positions), **Backtest** (equity curve + metrics + trades),
**Control** (config summary, live-trading gate, kill switch), and **Audit**
(every decision the bot made or refused).

## Risk & safety

- **Paper mode is the default.** Real orders require `live_trading.enabled = true`
  AND `risk.kill_switch = false` in config.
- Every order passes risk checks (per-item caps, exposure caps, price bounds,
  per-region budgets) before execution.
- Every decision — approved, rejected, or errored — is appended to `data/audit.log`.
- Both dashboards have a kill switch that blocks live orders for the session and
  persists it to config.

## Tests

```bash
uv run python run_tests.py   # stdlib unittest, no pytest required
# or, without uv:
python3 run_tests.py
```

## Logs

The app writes rotating logs under `data/logs/` (gitignored):
- `eve_mm.log` — full trail (INFO+): what the bot is doing.
- `eve_mm_error.log` — **WARNING+ only: check this first when something breaks** (has the traceback).

Console output mirrors `eve_mm.log`. Use `--log-level DEBUG|INFO|WARNING|ERROR` to
change verbosity. The trading-decision audit trail is separate: `data/audit.log`.

## Layout

```
src/eve_mm/          the engine (all new work lives here)
  esi/               ESI client, SSO auth, data models
  market/            order books, universe cache, snapshots, history
  strategies/        pluggable strategy framework + built-ins
  engine/            paper broker, live executor, risk, portfolio, backtest, runner
  storage/           SQLite snapshot cache + history + recorded snapshots + trades
  gui/               tkinter dashboard (Scan / Paper / Backtest / Control / Audit)
  web/               web dashboard (stdlib HTTP server + job manager + single-file frontend)
  cli.py             headless entry point
tests/               unittest suite
config/              config template (config.json is gitignored)
legacy/              old flat scripts, kept for reference (see legacy/README.md)
agents.md            architecture, ESI reference, conventions, guardrails
STARTUP.md           how to get it running
pyproject.toml       project metadata + deps (uv / pip install -e .)
uv.lock              locked environment (uv sync)
```

The original flat scripts (`esi_helpers.py`, `eve_oauth.py`, `gui_tools.py`, etc.)
now live in `legacy/` and are **reference only** — the engine does not import them.
Note `legacy/gui_tools.py` injects keystrokes to control the game (EULA risk); the
bot deliberately does not do that. See `agents.md` §2–3 and `legacy/README.md`.
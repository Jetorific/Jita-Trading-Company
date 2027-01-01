# agents.md — Jita Trading Company

Guidance for AI agents (and humans) working on this codebase. Read this before
changing anything.

## 1. What this project is

An **automated market-making bot for EVE Online**. It pulls live market data from
EVE's official API (ESI), finds profitable buy/sell opportunities, and (once the
user explicitly enables live trading) places, cancels, and reprices market orders
on the user's behalf.

The **primary goal is experimentation**: the user wants to tweak and test new
trading algorithms to learn how real market makers / quant firms (e.g. Jane
Street) operate. Therefore the architecture prioritizes:

1. **Pluggable strategies** — adding a new algorithm should be a small, isolated
   change (subclass + register), never a rewrite of the engine.
2. **Config-driven parameters** — strategy knobs live in config files, not hard-coded.
3. **Paper-trading by default** — the bot simulates fills against live data and
   touches **zero real ISK** until the user flips an explicit switch.
4. **Backtestability** — strategies consume a clean market-data interface so they
   can run against historical snapshots later.

## 2. HARD SAFETY / EULA GUARDRAILS (do not violate)

- **NO gameplay automation.** The bot must never control the ship: no autopilot,
  no flying, no docking, no fitting, no keystroke/mouse injection, no reading game
  memory. ESI has no endpoints for this, and building it would violate CCP's EULA
  and risk a ban. The human flies; the bot trades.
  - `legacy/gui_tools.py` (pyautogui) and the `set_autopilot_waypoint` /
    `get_current_location` helpers in `legacy/esi_helpers.py` are **legacy/dead code
    from the old API**. They have been moved to `legacy/` and kept for reference only.
    Do NOT extend, revive, or import them. The engine must never do gameplay automation.
- **Live trading is opt-in and gated.** Real order placement requires BOTH a config
  flag (`live_trading.enabled = true`) AND a runtime kill-switch that is OFF.
  Default state must always be paper mode.
- **Every real action is logged** to an append-only audit log (see `engine/risk.py`).
- **Respect ESI rate limits.** The client throttles itself; never bypass the throttle
  or hammer ESI in a tight loop.

## 3. Repository layout

```
Jita-Trading-Company/
  agents.md              <- this file
  README.md
  requirements.txt       <- minimal deps (requests only for core)
  config/
    config.example.json  <- template; copy to config.json and edit
  src/
    eve_mm/              <- THE NEW ENGINE (work here)
      config.py          <- config load/validate
      logging_setup.py   <- central logging (console + data/logs/*.log, rotating)
      esi/
        client.py        <- rate-limited ESI HTTP client (public + auth)
        auth.py          <- EVE SSO OAuth2 flow (token refresh, local callback)
        models.py        <- dataclasses: Order, MarketOrder, Type, Region, ...
      market/
        universe.py      <- region/station/type id resolution + on-disk cache
        book.py          <- build & analyze order books from raw orders
        history.py       <- daily price history fetch/cache
      strategies/
        base.py          <- Strategy ABC, Opportunity, registry, params schema
        spread_capture.py<- Strategy A: capture the bid/ask spread
        regional_arb.py  <- Strategy C: buy low region, sell high region
        buy_order_fill.py<- demand-driven: supply into existing buy orders
      engine/
        paper.py         <- paper-trading fill simulation
        fills.py         <- shared fill-model logic (paper + backtest)
        executor.py      <- real order execution (guarded by risk + config)
        risk.py          <- limits, kill-switch, audit log
        portfolio.py     <- positions, wallet, P&L tracking
        backtest.py      <- backtest harness (sources + fill models + metrics)
        runner.py        <- shared scan/run logic (CLI + GUI)
      storage/
        db.py            <- SQLite snapshots, history cache, recorded snapshots, trades
      gui/
        app.py           <- tkinter desktop dashboard (Scan/Paper/Backtest/Control/Audit)
      web/
        app.py           <- WebApp: engine wrapper returning JSON-serializable dicts
        server.py        <- stdlib ThreadingHTTPServer + routes (cli `web` command)
        jobs.py          <- background job manager (scan/paper/backtest are async)
        static/index.html<- single-file frontend (no build step, no JS deps)
      cli.py             <- headless entry point (scan/paper/backtest/record/gui/web)
  legacy/                <- OLD flat scripts, kept for reference (see legacy/README.md)
    esi_helpers.py, eve_oauth.py, market_tools.py, get_item_data.py,
    universe_data.py, type_id_parse.py, time_of_flight.py, test.py,
    gui_tools.py         <- ⚠ EULA-risky input injection; do NOT run/extend
    data/                <- reference CSVs the old scripts used
    algorithm_dev/       <- an algorithm design PDF
  data/                  <- runtime cache + sqlite db + logs/ (gitignored)
```

### Logging
`logging_setup.setup_logging()` configures the `eve_mm` logger hierarchy with three
sinks: a console handler (INFO+), a full rotating log at `data/logs/eve_mm.log`
(INFO+), and an error-only rotating log at `data/logs/eve_mm_error.log` (WARNING+).
It is called once from the CLI `main()` and the GUI `run_gui()`; module code just uses
`logging.getLogger("eve_mm.<area>")`. **When something breaks, `data/logs/eve_mm_error.log`
is the first place to look** — it has the traceback without the INFO noise. The
trading-decision audit trail is separate (`data/audit.log`, see `engine/risk.py`).
Logs are under `data/` and are gitignored — never commit them.

The old flat scripts now live in `legacy/` and are **reference only** — they are not
imported by the engine and are not covered by the test suite. **All new work goes in
`src/eve_mm/`.** See `legacy/README.md` for per-file notes (especially the EULA risk
in `gui_tools.py`).

## 4. ESI API reference (verified against live API, 2026-12)

- **Base URL:** `https://esi.evetech.net/latest/`  (the `/latest/` prefix is
  REQUIRED; bare paths 404).
- **User-Agent:** ESI requires a descriptive `User-Agent` header with contact info.
  `esi/client.py` sets this. Do not remove it.
- **Rate limits:** ESI returns `X-Esi-Error-Limit-Remain` / `Retry-After` headers.
  The client throttles and backs off on 420/5xx. Public market data is cheap;
  authenticated calls are more limited.
- **Compatibility date:** some endpoints honor `X-Compatibility-Date`. The client
  sends a pinned date from config for reproducibility.

### Key endpoints (all verified working)

| Purpose | Method & path | Notes |
|---|---|---|
| All-type prices | `GET /markets/prices` | `{type_id, adjusted_price, average_price}` |
| Orders in a region | `GET /markets/{region_id}/orders` | **paginated**, `X-Pages` header, 1000/page. Jita ≈ 430 pages. |
| Types with open orders | `GET /markets/{region_id}/types` | paginated list of type_ids |
| Daily price history | `GET /markets/{region_id}/history?type_id=X` | `{date, average, highest, lowest, volume, order_count}` |
| Name → id | `POST /universe/ids` | body = list of names |
| id → name | `POST /universe/names` | body = list of ids |
| Region info | `GET /universe/regions/{region_id}` | |
| Station info | `GET /universe/stations/{station_id}` | |
| Type info | `GET /universe/types/{type_id}` | volume, mass, group, etc. |

### Authenticated endpoints (need SSO token + scopes)

| Purpose | Method & path | Scope |
|---|---|---|
| My orders | `GET /characters/{id}/orders` | `esi-market.orders.read` |
| Place order | `POST /characters/{id}/orders` | `esi-market.orders.write` |
| Cancel order | `DELETE /characters/{id}/orders/{order_id}` | `esi-market.orders.write` |
| Wallet balance | `GET /characters/{id}/wallet` | `esi-wallet.read_wallet` |
| Assets | `GET /characters/{id}/assets` | `esi-assets.read_assets` |

### Order object shape (from `/markets/{region}/orders`)

```json
{
  "duration": 90,            // days; 0 = invalid/corp, >0 = character order
  "is_buy_order": false,     // true = buy, false = sell
  "issued": "2026-11-01T18:23:36Z",
  "location_id": 60003760,   // station id
  "min_volume": 1,
  "order_id": 7460618240,
  "price": 1000000.0,
  "range": "region",          // "region" | "station" | varies
  "system_id": 30000142,
  "type_id": 85773,
  "volume_remain": 5,
  "volume_total": 5
}
```

## 5. Authentication setup (one-time, user does this)

1. Register an app at https://developers.eveonline.com → get **Client ID + Secret**.
   (Free. No purchase needed. The old "legacy API key" is dead — ignore it.)
2. Set the app's callback URL to `http://localhost:8080/callback`.
3. Request these scopes: `esi-market.orders.read esi-market.orders.write
   esi-assets.read_assets esi-wallet.read_wallet esi-search.read_structures_search`.
4. Put `client_id`, `client_secret`, and `scopes` into `config/config.json`
   (copy from `config.example.json`). `config.json` and `auth_tokens.json` are
   gitignored — never commit secrets.
5. Run `python -m eve_mm.cli auth` once; a browser opens, log in, tokens are saved
   and auto-refreshed thereafter.

## 6. How to add a new strategy (the core workflow)

Strategies live in `src/eve_mm/strategies/`. To add one:

1. Create `my_strategy.py` subclassing `Strategy` from `base.py`.
2. Implement `scan(ctx) -> list[Opportunity]`. `ctx` gives read-only access to the
   market data (order books, prices, history, portfolio). **Strategies must not
   place orders directly** — they only emit `Opportunity` objects.
3. Declare tunable parameters as a dict schema (name, type, default, min, max) so the
   GUI/config can expose them.
4. Register it in `strategies/__init__.py`.
5. Add a default parameter block to `config.example.json`.

The engine then handles paper-trading those opportunities, risk checks, and (if
enabled) live execution. **Keep strategies pure and side-effect-free** so they're
easy to test and backtest.

## 7. Risk management (engine/risk.py)

Before ANY order (paper or live) is acted on, it passes risk checks:
- `maxISKPerItem`, `maxTotalExposure`, `maxOrdersPerType`
- price floors/ceilings (`minBuyPrice`, `maxSellPrice`)
- per-region budgets
- global kill-switch (config + runtime)
Every decision (including rejects) is appended to `data/audit.log`.

## 8. Running & testing

```bash
# core needs only: python3 + requests
python -m eve_mm.cli auth            # one-time SSO login
python -m eve_mm.cli scan --region 10000002 --strategy spread_capture
python -m eve_mm.cli paper --region 10000002     # paper-trade a strategy
python -m eve_mm.cli gui             # desktop dashboard (needs a display)
python -m eve_mm.cli web             # web dashboard (browser; default 127.0.0.1:8777)
```

- **Headless-testable:** ESI client, order books, strategies, paper engine, risk.
  Test these against live public ESI (no auth needed for market data).
- **GUI:** tkinter; requires a display + `python3-tk` on the user's machine. Cannot
  be tested in this headless container — write carefully and syntax-check.
- **Web dashboard:** stdlib-only HTTP server + single-file frontend; testable
  headlessly (see `tests/test_web_server.py` — real server on a free port).
- **Tests:** `tests/` holds a stdlib unittest suite (126 tests); run with
  `python3 run_tests.py` (no pytest required).

## 9. Current state / TODO

- [x] ESI endpoints verified against live API
- [x] agents.md written
- [x] core ESI client + models (`esi/client.py`, `esi/models.py`, `esi/auth.py`)
- [x] order book analysis (`market/book.py`, `market/universe.py`)
- [x] strategy framework + 3 starter strategies (`strategies/`)
- [x] paper-trading engine + risk + audit log (`engine/paper.py`, `engine/risk.py`)
- [x] live executor with hard gates (`engine/executor.py`)
- [x] portfolio tracking (`engine/portfolio.py`)
- [x] CLI (`cli.py`: init-config / auth / scan / paper / backtest / record / gui / web)
- [x] tkinter GUI v1 (`gui/app.py`) — Scan / Paper / **Backtest** / Control / Audit tabs;
      headless-testable parts covered by the test suite; needs a display + python3-tk to run
- [x] SQLite snapshot cache + trade history + recorded-snapshot store (`storage/db.py`)
- [x] test suite (126 tests, `python3 run_tests.py`, stdlib unittest)
- [x] backtest harness (`engine/backtest.py`): pluggable data sources + fill models
      (competitive / match / resting / queue) + performance metrics; CLI `backtest` command
- [x] daily price history fetch + SQLite cache (`market/history.py`, `storage/db.py`)
- [x] snapshot recorder (`cli record`) + `RecordedSource` replay — the realistic data path
- [x] recorder ↔ backtest wiring: `record --auto-backtest --strategy X [--backtest-every N]`
      runs a backtest over the accumulated recordings on a schedule
- [x] old flat scripts moved to `legacy/` (kept for reference; see `legacy/README.md`)
- [x] centralized logging (`logging_setup.py`): console + rotating full/error logs in
      `data/logs/`; wired into CLI + GUI; background-thread exceptions captured
- [x] web dashboard (`web/`): stdlib HTTP server + job manager + single-file
      frontend (Status/Scan/Paper/Backtest/Control/Audit); `cli web --host --port`;
      engine is UI-agnostic via runner.py
- [x] queue-position fill model (`engine/fills.py` `QueuePosition` + backtest
      `--fill-model queue`): an order rests at its emitted price and only starts filling
      once the volume queued ahead (same price or better) has been consumed (tracked via
      order-book deltas). Strictly more conservative than `resting`.
- [x] proportional (partial) fills in the `queue` model: an order fills incrementally,
      capped by the opposite-side book depth at its price; the unfilled remainder carries
      over across steps. (First swing at inventory-aware fill simulation.)
- [x] inventory-aware fill simulation — price improvement: immediate (crossing) orders in the
      `competitive`/`match` fill models now fill at the opposite side's best price rather than
      the order's own emitted price (`--price-improvement`, default off). Resting/queue models
      are unaffected (they already price at the emitted price).
- [ ] inventory-aware fill simulation — book impact: model how the bot's own resting orders
      impact the book (strategies currently read a book that excludes the bot's own orders).
- [ ] trade-flow-based fill simulation: drive fills from actual traded volume instead of
      order-book deltas (deltas conflate fills with cancellations).
- [x] inventory-aware repricing: `spread_capture` gained an `inventory_skew` param (default
      0.0 = quote at the touch). When > 0 and a portfolio is available (backtest/paper), both
      quotes shift down in proportion to how much of the type is held (full position => sell
      harder, buy softer). `StrategyContext` now exposes a read-only `portfolio` + `held_volume()`.
- [x] order duration / expiry: resting orders in the `resting`/`queue` fill models now
      expire after `order_duration_days` (default 90 = EVE's standard; `--order-duration-days`,
      pass 0/negative to disable). Expiry frees the order's (type, region, action) slot so
      the strategy can re-quote instead of being blocked by a stale unfilled order.

Keep this section updated as work lands.

### Backtest harness (engine/backtest.py)
Run a strategy against data and get P&L + metrics (win rate, max drawdown, profit
factor, equity curve) WITHOUT risking ISK. This is the primary tool for evaluating
strategy tweaks.

**Data sources** (pluggable via the `BacktestSource` interface):
- `SyntheticSource` — generated order books (random-walk prices, varying spreads).
  Immediately usable; best for logic checks and parameter sweeps. Seedable.
- `HistorySource` — real ESI daily bars (`average/highest/lowest/volume`) mapped to
  `[bid=lowest, ask=highest]` books. Real data but APPROXIMATE (assumes you trade at
  the day's extremes — an optimistic upper bound). Use for directional comparisons.
- `RecordedSource` — replays real order-book snapshots recorded over time by
  `cli record` (the `recorded_snapshots` table). The MOST realistic path: true books
  with depth/spread captured live. Requires recording first (see below).

**Fill models** (`--fill-model`):
- `competitive` — orders fill if at/inside the touch. Optimistic upper bound.
- `match` — orders fill only on immediate match. Conservative lower bound (market-making
  touch orders rarely fill → often 0 trades).
- `resting` (default) — orders rest at their emitted price and fill only when the market
  moves through them. Realistic passive-market-maker bound; shows inventory drawdown.
- `queue` — `resting` **plus queue position and proportional fills**: an order rests at its
  emitted price, only starts filling once the volume queued ahead of it (same price or
  better) has been consumed (tracked via order-book deltas between snapshots), and then
  fills incrementally, capped by the opposite-side book depth at its price (partial fills
  carry over across steps). The most conservative/realistic model; see `engine/fills.py`
  `QueuePosition` for the documented approximations.

**Known limitation:** the resting model's realized win rate is structurally biased high
(a sell only fills when the market rises to it). Inventory risk shows up in the equity
curve / drawdown instead. Don't trust the win-rate number alone; read P&L + drawdown.

**Order expiry:** in the `resting`/`queue` models, resting orders expire after
`--order-duration-days` (default 90, EVE's standard; pass 0/negative to disable). This
frees the order's (type, region, action) slot so the strategy can re-quote rather than be
blocked forever by a stale unfilled order. Expiry uses each source's timestamps (real
seconds for `recorded`, parsed dates for `history`; synthetic step indices never reach a
day-based threshold, so orders simply don't expire there).

**Price improvement:** with `--price-improvement`, immediate (crossing) orders in the
`competitive`/`match` models fill at the opposite side's best price rather than the order's
own emitted price (a buy at/above the ask fills at the ask; a sell at/below the bid fills at
the bid). More realistic for taker-style fills. Off by default; the `resting`/`queue` models
are unaffected (they already price at the emitted price).

```bash
python -m eve_mm.cli backtest --strategy spread_capture --source synthetic --steps 200 --seed 42
python -m eve_mm.cli backtest --strategy spread_capture --source history --region 10000002 --type-ids 34,35,36
```

### Snapshot recorder (the realistic data path)
ESI only exposes daily AGGREGATES, not historical order books. To backtest against
real books, record them yourself over time:

```bash
# one recording pass (fetch + store the region's full order book)
python -m eve_mm.cli record --region 10000002

# keep recording every 10 min, pruning to the last 200 snapshots
python -m eve_mm.cli record --region 10000002 --loop --interval 600 --prune 200

# then replay the recordings in a backtest
python -m eve_mm.cli backtest --strategy spread_capture --source recorded --region 10000002

# OR wire them together: record on a schedule AND auto-backtest as data accumulates
python -m eve_mm.cli record --region 10000002 --loop --interval 600 --prune 200 \
    --auto-backtest --strategy spread_capture --backtest-every 6 --fill-model resting
```

`--auto-backtest` runs a backtest over the recorded snapshots after every
`--backtest-every` recordings (default: every one), printing P&L/drawdown. This is
the "set it running and watch how the strategy would have done" workflow.
Recordings land in `data/market.db` (`recorded_snapshots` table). The more you
record (hours/days), the more meaningful resting-model backtests become. Use
`--type-ids` to record a watchlist instead of the whole region (smaller DB).

### Known data-quality gotcha (found during live testing)
Some order books contain **bait/scam orders** (e.g. buy at 1.00 ISK, sell at 1.2M)
that produce absurd "margins." `spread_capture` now has a `max_spread_pct` sanity
cap (default 0.5 = 50%) to filter these. Other strategies may need similar guards
as they're tuned — this is exactly the kind of thing to experiment with.
# Startup Manual — Jita Trading Company

A practical guide to getting the bot running. Read `agents.md` for the full
architecture; this is just "how do I actually start."

---

## 0. What this is (and isn't)

An **automated market-making bot for EVE Online**. It reads live market data from
EVE's official API (ESI), finds buy/sell opportunities with pluggable strategies,
and can place orders — **but it starts in paper mode (simulated fills, zero real
ISK)**. Real trading is opt-in and gated behind a kill switch.

It does **not** automate gameplay (no ship control / autopilot / input injection).
That would violate CCP's EULA. The human flies; the bot trades.

---

## 1. Prerequisites

- **Python 3.10+** (built and tested on 3.13) — uv can provision it for you
- **uv** — the recommended way to manage the environment (see below); plain
  `pip` + `venv` also works
- **requests** — the only dependency for the core engine (and the web dashboard;
  it's stdlib-only on purpose)
- **tkinter** — only needed for the desktop GUI (`python3-tk` on Debian/Ubuntu,
  `python3-tkinter` on Fedora, bundled with the python.org installer on
  Windows/macOS). The **web dashboard needs none of this** — just a browser.
- **git** — to check the code into GitHub (not required to run it)

### Set up with uv (recommended)

```bash
# install uv once (https://docs.astral.sh/uv/)
curl -LsSf https://astral.sh/uv/install.sh | sh

# from the repo root: creates .venv/ from pyproject.toml + uv.lock,
# installs the project (editable) and its dependencies
uv sync

# run anything through the project environment — no PYTHONPATH needed
uv run python -m eve_mm.cli scan --region 10000002
uv run python run_tests.py
```

### Or with plain pip

```bash
# Debian/Ubuntu
sudo apt install python3-tk
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=src python -m eve_mm.cli scan --region 10000002
```

---

## 2. First run (no account needed)

Market data is public — you can scan, paper-trade, and backtest **without any EVE
account or API key**. From the repo root:

```bash
# create your config, then edit regions / fees / risk limits
uv run python -m eve_mm.cli init-config
cp config/config.example.json config/config.json

# scan for opportunities (try Curse — small region, fast; Jita is ~430 pages)
uv run python -m eve_mm.cli scan --region 10000012

# paper-trade a strategy (simulated fills, zero real ISK)
uv run python -m eve_mm.cli paper --region 10000012 --strategy spread_capture

# backtest on synthetic data (instant, no network)
uv run python -m eve_mm.cli backtest --strategy spread_capture --source synthetic --steps 200 --seed 42

# run the test suite (should be all green)
uv run python run_tests.py
```

> With plain pip instead of uv, prefix commands with `PYTHONPATH=src` (or
> `pip install -e .` once) and drop the `uv run` part.

---

## 3. Enable live trading (optional, your choice)

**Default is paper mode. Do this only when you're ready to risk real ISK.**

1. Register a **free** app at https://developers.eveonline.com
   (no purchase needed — the old "legacy API key" is dead; ignore it).
2. Set the app's callback URL to `http://localhost:8080/callback`.
3. Request these scopes:
   `esi-market.orders.read esi-market.orders.write esi-assets.read_assets esi-wallet.read_wallet esi-search.read_structures_search`
4. Put the `client_id` + `client_secret` into `config/config.json` (the `auth`
   section). **Never commit `config.json` or `auth_tokens.json`** — they're
   gitignored.
5. Log in once:
   ```bash
   uv run python -m eve_mm.cli auth
   ```
6. To actually place orders, set **both** in `config.json`:
   ```json
   "live_trading": { "enabled": true },
   "risk": { "kill_switch": false }
   ```
   The bot refuses to place real orders unless `enabled=true` AND `kill_switch=false`.
   The dashboards' Control tab (web or GUI) has a kill-switch button that blocks
   live orders instantly.

---

## 4. Build realistic backtests (record real order books)

ESI only exposes daily price *aggregates*, not historical order books. For the most
realistic backtests, record live books over time, then replay them:

```bash
# record the region's full order book now, and every 10 min, keeping the last 200
uv run python -m eve_mm.cli record --region 10000012 --loop --interval 600 --prune 200

# later, backtest against what you recorded
uv run python -m eve_mm.cli backtest --strategy spread_capture --source recorded --region 10000012

# OR wire them together: record on a schedule AND auto-backtest as data accumulates
uv run python -m eve_mm.cli record --region 10000012 --loop --interval 600 --prune 200 \
    --auto-backtest --strategy spread_capture --backtest-every 6
```

The more you record (hours/days), the more meaningful the results. Use `--type-ids`
to record a watchlist instead of a whole region (smaller database).
`--auto-backtest` runs a backtest over the recordings every `--backtest-every`
snapshots and prints P&L/drawdown — the "set it running and watch" workflow.

Tune the backtest itself with:
- `--fill-model` — `resting` (realistic default) or `queue` (most conservative:
  queue position + proportional fills); `competitive`/`match` are the optimistic /
  pessimistic bounds.
- `--order-duration-days` — how long an unfilled order rests before it expires and
  frees its slot for re-quoting (default 90 = EVE's standard; 0 disables).
- `--price-improvement` — fill crossing orders at the opposite side's best price
  instead of their emitted price.

Full fill-model reference + known limitations in `agents.md` §9.

---

## 5. Run the web dashboard (recommended)

```bash
uv run python -m eve_mm.cli web            # -> http://127.0.0.1:8777
uv run python -m eve_mm.cli web --port 9000
```

Tabs: **Status** (config summary, live-trading gate, recording counts, recent
jobs), **Scan** (live opportunities), **Paper** (simulated run + positions),
**Backtest** (equity curve + metrics + trades), **Control** (kill switch,
strategy parameter schemas), **Audit** (every decision the bot made or refused).

No tkinter or display needed — just a browser. The server is stdlib-only
(`ThreadingHTTPServer`), and the frontend is a single HTML file with no build
step or JS dependencies. Long operations (scan/paper/backtest) run as background
jobs; the page polls for results. Binds to 127.0.0.1 by default (local only);
use `--host 0.0.0.0` to expose it on your network — and mind the kill switch.

---

## 6. Run the desktop GUI (alternative)

```bash
uv run python -m eve_mm.cli gui
```

Same views as the web dashboard, in tkinter. Requires a display + `python3-tk`
(see §1).

---

## 7. Safety checklist before going live

- [ ] `run_tests.py` is all green
- [ ] You've paper-traded the strategy and understand its fill assumptions
- [ ] You've backtested it (synthetic + recorded) and read the **drawdown**, not just P&L
- [ ] Risk limits in `config.json` are set to amounts you can afford to lose
- [ ] You know where the kill switch is (dashboard Control tab, or `risk.kill_switch=true`)
- [ ] `config.json` and `auth_tokens.json` are NOT committed to git

---

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `No module named 'eve_mm'` | Use `uv run python -m eve_mm.cli ...`, or `PYTHONPATH=src`, or `pip install -e .` |
| `No module named 'tkinter'` | `sudo apt install python3-tk` (desktop GUI only — the web dashboard doesn't need it) |
| Web dashboard won't start / port busy | Another process owns the port: `cli web --port <other>` |
| Scan is very slow | You're fetching a big region (Jita ≈ 430 pages). Use a smaller region, or rely on the SQLite cache (second run is fast). |
| `420` / rate-limit warnings | Normal — the client backs off automatically. Don't hammer ESI. |
| Backtest shows 100% win rate | The `resting` fill model's win rate is structurally biased high. Read **P&L + drawdown** instead. |
| Live orders won't place | Check `live_trading.enabled=true` AND `risk.kill_switch=false`, and that you've run `cli auth`. |
| Something broke / want to see errors | Check `data/logs/eve_mm_error.log` (WARNING+ with tracebacks). Full activity trail is in `data/logs/eve_mm.log`. Use `--log-level DEBUG` for more detail. |

---

## 9. Where things live

```
src/eve_mm/        the engine (all active development happens here)
  web/             web dashboard (server.py + app.py + jobs.py + static/index.html)
  gui/             desktop dashboard (tkinter)
tests/             unittest suite  ->  uv run python run_tests.py
config/            config template (config.json is gitignored)
data/              runtime cache + sqlite db + logs/ (gitignored)
  data/logs/       eve_mm.log (full) + eve_mm_error.log (errors only)
data/audit.log     trading-decision audit trail (separate from app logs)
legacy/            old flat scripts, kept for reference (see legacy/README.md)
pyproject.toml     project metadata + deps (uv / pip install -e .)
uv.lock            locked environment (uv sync)
agents.md          architecture, ESI reference, conventions, guardrails
README.md          overview + quick start
STARTUP.md         this manual
```

The original flat scripts (`esi_helpers.py`, `eve_oauth.py`, `gui_tools.py`, etc.)
now live in `legacy/` and are **reference only** — the engine does not import them.
Heads-up: `legacy/gui_tools.py` injects keystrokes to control the game (EULA risk);
the bot deliberately does not do that. See `agents.md` §2 before touching anything
in `legacy/`.
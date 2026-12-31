# legacy/ — deprecated reference code (kept for history)

This folder contains the **original flat scripts** that predate the `src/eve_mm/`
engine. They are kept for reference and history, but **all active development
happens in `src/eve_mm/`** — do not extend these files.

## What's here

| File | Original purpose | Status |
|---|---|---|
| `esi_helpers.py` | First ESI API wrapper | Superseded by `eve_mm/esi/client.py`. Contains **dead legacy-API calls** (`set_autopilot_waypoint`, `get_current_location`) that no longer work. |
| `eve_oauth.py` | First EVE SSO OAuth flow | Superseded by `eve_mm/esi/auth.py` (the new one is config-driven and packaged). |
| `market_tools.py` | Fetch market prices, join with type names | Superseded by `eve_mm/market/`. |
| `get_item_data.py` | Bulk-fetch item info for all type ids | Superseded by `eve_mm/market/universe.py`. |
| `universe_data.py` | Fetch/save region data | Superseded by `eve_mm/market/universe.py`. |
| `type_id_parse.py` | Parse a type-id text dump into CSV | One-off utility. |
| `time_of_flight.py` | Placeholder ship travel-time calc | Not used by the engine. |
| `test.py` | Scratch test for location/region lookup | Uses dead legacy-API endpoints. |
| `gui_tools.py` | ⚠️ **pyautogui keystroke injection** | **EULA RISK.** Automates gameplay input (autopilot/alt-tab). The engine deliberately does NOT do this — see `agents.md` §2. Kept only for history; **do not run or extend.** |
| `data/` | Reference CSVs (type ids, regions, stations, item info) | Read by the scripts above. The new engine fetches its own data from ESI and caches it in the root `data/` (gitignored). |
| `algorithm_dev/` | An algorithm design PDF | Reference only. |

## Notes

- Internal file paths were updated from `src/data/` to `legacy/data/` when this
  folder was created, so the scripts are only coherent if run **from the repo root**
  (e.g. `python legacy/market_tools.py`). They are reference code and are not
  covered by the test suite.
- The new engine is fully self-contained and does **not** import anything from here.

See the root `agents.md` §3 for the current architecture and §2 for the safety
guardrails (especially why `gui_tools.py`-style automation is out of scope).
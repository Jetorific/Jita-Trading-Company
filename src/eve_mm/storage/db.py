"""SQLite storage: market-order snapshot cache + trade history.

The snapshot cache is what makes strategy iteration fast: fetching the full Jita
order dump is ~430 pages (~1-2 min). We cache it to SQLite with a timestamp and
reuse it while fresh, so repeated `scan`/`paper` runs are near-instant.

Also stores a trades table for paper/live fill history (audit is the JSONL log;
this is the queryable record).
"""
from __future__ import annotations

import sqlite3
import time
import logging

from ..esi.models import Order

log = logging.getLogger("eve_mm.storage.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot_meta (
    region_id   INTEGER PRIMARY KEY,
    fetched_at  REAL NOT NULL,
    order_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    region_id     INTEGER NOT NULL,
    order_id      INTEGER NOT NULL,
    type_id       INTEGER NOT NULL,
    is_buy        INTEGER NOT NULL,
    price         REAL NOT NULL,
    volume_total  INTEGER NOT NULL,
    volume_remain INTEGER NOT NULL,
    location_id   INTEGER,
    system_id     INTEGER,
    rng           TEXT,
    duration      INTEGER,
    issued        TEXT,
    PRIMARY KEY (region_id, order_id)
);
CREATE INDEX IF NOT EXISTS idx_orders_type ON orders (region_id, type_id);
CREATE TABLE IF NOT EXISTS trades (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    mode       TEXT NOT NULL,          -- paper | live
    strategy   TEXT,
    type_id    INTEGER,
    region_id  INTEGER,
    action     TEXT,
    price      REAL,
    volume     INTEGER,
    order_id   INTEGER,
    approved   INTEGER,
    filled     INTEGER
);
CREATE TABLE IF NOT EXISTS history (
    region_id   INTEGER NOT NULL,
    type_id     INTEGER NOT NULL,
    date        TEXT NOT NULL,
    average     REAL,
    highest     REAL,
    lowest      REAL,
    volume      INTEGER,
    order_count INTEGER,
    PRIMARY KEY (region_id, type_id, date)
);
CREATE TABLE IF NOT EXISTS recorded_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    region_id    INTEGER NOT NULL,
    ts           REAL NOT NULL,          -- unix time of the recording
    order_id     INTEGER NOT NULL,
    type_id      INTEGER NOT NULL,
    is_buy       INTEGER NOT NULL,
    price        REAL NOT NULL,
    volume_total INTEGER NOT NULL,
    volume_remain INTEGER NOT NULL,
    location_id  INTEGER,
    system_id    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_recorded_region_ts ON recorded_snapshots (region_id, ts);
"""


class MarketDB:
    def __init__(self, path: str = "data/market.db", check_same_thread: bool = True):
        # check_same_thread=False lets the web server share one connection across
        # request threads + background job threads. SQLite serializes access to a
        # single connection, and dashboard concurrency is low, so this is safe here.
        self.conn = sqlite3.connect(path, check_same_thread=check_same_thread)
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- snapshot cache ---------------------------------------------------
    def save_snapshot(self, region_id: int, orders: list[Order]) -> None:
        cur = self.conn.cursor()
        cur.execute("DELETE FROM orders WHERE region_id = ?", (region_id,))
        cur.executemany(
            "INSERT INTO orders (region_id, order_id, type_id, is_buy, price,"
            " volume_total, volume_remain, location_id, system_id, rng, duration, issued)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(region_id, o.order_id, o.type_id, int(o.is_buy_order), o.price,
              o.volume_total, o.volume_remain, o.location_id, o.system_id,
              o.range, o.duration, o.issued) for o in orders],
        )
        cur.execute(
            "INSERT OR REPLACE INTO snapshot_meta (region_id, fetched_at, order_count)"
            " VALUES (?,?,?)",
            (region_id, time.time(), len(orders)),
        )
        self.conn.commit()
        log.info("cached %d orders for region %d", len(orders), region_id)

    def snapshot_age(self, region_id: int) -> float:
        row = self.conn.execute(
            "SELECT fetched_at FROM snapshot_meta WHERE region_id = ?", (region_id,)
        ).fetchone()
        if not row:
            return float("inf")
        return time.time() - row[0]

    def is_fresh(self, region_id: int, max_age_seconds: float) -> bool:
        return self.snapshot_age(region_id) <= max_age_seconds

    def load_snapshot(self, region_id: int) -> list[Order]:
        rows = self.conn.execute(
            "SELECT order_id, type_id, is_buy, price, volume_total, volume_remain,"
            " location_id, system_id, rng, duration, issued"
            " FROM orders WHERE region_id = ?",
            (region_id,),
        ).fetchall()
        return [
            Order(
                order_id=r[0], type_id=r[1], is_buy_order=bool(r[2]), price=r[3],
                volume_total=r[4], volume_remain=r[5], location_id=r[6] or 0,
                system_id=r[7] or 0, range=r[8] or "region", duration=r[9] or 0,
                issued=r[10] or "", min_volume=1,
            )
            for r in rows
        ]

    # ---- daily price history cache ---------------------------------------
    def save_history(self, region_id: int, type_id: int, points) -> None:
        """points: list of PriceHistoryPoint (or dicts with the same fields)."""
        cur = self.conn.cursor()
        rows = []
        for p in points:
            if hasattr(p, "date"):
                rows.append((region_id, type_id, p.date, p.average, p.highest,
                             p.lowest, p.volume, p.order_count))
            else:
                rows.append((region_id, type_id, p["date"], p["average"], p["highest"],
                             p["lowest"], p["volume"], p["order_count"]))
        cur.executemany(
            "INSERT OR REPLACE INTO history (region_id, type_id, date, average, highest,"
            " lowest, volume, order_count) VALUES (?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()

    def history_is_cached(self, region_id: int, type_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM history WHERE region_id = ? AND type_id = ? LIMIT 1",
            (region_id, type_id)).fetchone()
        return row is not None

    def load_history(self, region_id: int, type_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT date, average, highest, lowest, volume, order_count"
            " FROM history WHERE region_id = ? AND type_id = ? ORDER BY date",
            (region_id, type_id)).fetchall()
        return [{"date": r[0], "average": r[1], "highest": r[2], "lowest": r[3],
                 "volume": r[4], "order_count": r[5]} for r in rows]

    # ---- recorded order-book snapshots (for realistic backtests) ----------
    def record_snapshot(self, region_id: int, orders, ts: float | None = None) -> float:
        """Append a full order-book snapshot for a region. Returns the ts used.
        Each call is one 'recording'; replay them later via RecordedSource."""
        ts = ts if ts is not None else time.time()
        rows = [(region_id, ts, o.order_id, o.type_id, int(o.is_buy_order), o.price,
                 o.volume_total, o.volume_remain, o.location_id, o.system_id) for o in orders]
        self.conn.executemany(
            "INSERT INTO recorded_snapshots (region_id, ts, order_id, type_id, is_buy, price,"
            " volume_total, volume_remain, location_id, system_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            rows)
        self.conn.commit()
        log.info("recorded snapshot region=%d ts=%.0f orders=%d", region_id, ts, len(orders))
        return ts

    def snapshot_timestamps(self, region_id: int, limit: int | None = None) -> list[float]:
        """Distinct recording timestamps for a region, oldest first (optionally last N)."""
        rows = self.conn.execute(
            "SELECT DISTINCT ts FROM recorded_snapshots WHERE region_id = ? ORDER BY ts",
            (region_id,)).fetchall()
        ts_list = [r[0] for r in rows]
        if limit:
            ts_list = ts_list[-limit:]
        return ts_list

    def load_recorded_snapshot(self, region_id: int, ts: float) -> list[Order]:
        rows = self.conn.execute(
            "SELECT order_id, type_id, is_buy, price, volume_total, volume_remain,"
            " location_id, system_id FROM recorded_snapshots WHERE region_id = ? AND ts = ?",
            (region_id, ts)).fetchall()
        return [
            Order(order_id=r[0], type_id=r[1], is_buy_order=bool(r[2]), price=r[3],
                  volume_total=r[4], volume_remain=r[5], location_id=r[6] or 0,
                  system_id=r[7] or 0, range="region", duration=90, issued="", min_volume=1)
            for r in rows
        ]

    def prune_snapshots(self, region_id: int, keep: int) -> int:
        """Delete all but the most recent `keep` recordings for a region. Returns #deleted."""
        rows = self.conn.execute(
            "SELECT DISTINCT ts FROM recorded_snapshots WHERE region_id = ? ORDER BY ts DESC",
            (region_id,)).fetchall()
        to_delete = [r[0] for r in rows[keep:]]
        if to_delete:
            self.conn.executemany(
                "DELETE FROM recorded_snapshots WHERE region_id = ? AND ts = ?",
                [(region_id, ts) for ts in to_delete])
            self.conn.commit()
        return len(to_delete)

    def recording_count(self, region_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT ts) FROM recorded_snapshots WHERE region_id = ?",
            (region_id,)).fetchone()
        return row[0] if row else 0

    # ---- trades -----------------------------------------------------------
    def record_trade(self, mode: str, strategy: str, type_id: int, region_id: int,
                     action: str, price: float, volume: int, approved: bool,
                     filled: bool, order_id: int | None = None) -> None:
        self.conn.execute(
            "INSERT INTO trades (ts, mode, strategy, type_id, region_id, action, price,"
            " volume, order_id, approved, filled) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), mode, strategy, type_id, region_id, action, price, volume,
             order_id, int(approved), int(filled)),
        )
        self.conn.commit()
import os
import tempfile
import time
import unittest

from eve_mm.storage.db import MarketDB
from tests.helpers import make_order


class TestMarketDB(unittest.TestCase):
    def setUp(self):
        self.fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.db = MarketDB(self.path)

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def test_save_and_load_roundtrip(self):
        orders = [
            make_order(1, 34, 100.0, is_buy=True, volume_total=50, volume_remain=30),
            make_order(2, 34, 110.0, is_buy=False, volume_total=20, volume_remain=20),
            make_order(3, 35, 5.0, is_buy=False),
        ]
        self.db.save_snapshot(10000002, orders)
        loaded = self.db.load_snapshot(10000002)
        self.assertEqual(len(loaded), 3)
        by_id = {o.order_id: o for o in loaded}
        self.assertEqual(by_id[1].price, 100.0)
        self.assertTrue(by_id[1].is_buy_order)
        self.assertEqual(by_id[1].volume_remain, 30)
        self.assertFalse(by_id[2].is_buy_order)

    def test_save_replaces_previous(self):
        self.db.save_snapshot(10000002, [make_order(1, 34, 100.0, is_buy=True)])
        self.db.save_snapshot(10000002, [make_order(2, 34, 200.0, is_buy=False)])
        loaded = self.db.load_snapshot(10000002)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].order_id, 2)

    def test_freshness(self):
        self.db.save_snapshot(10000002, [make_order(1, 34, 100.0, is_buy=True)])
        self.assertTrue(self.db.is_fresh(10000002, max_age_seconds=60))
        self.assertFalse(self.db.is_fresh(10000002, max_age_seconds=-1))
        # unknown region is never fresh
        self.assertFalse(self.db.is_fresh(999999, max_age_seconds=60))

    def test_record_trade(self):
        self.db.record_trade("paper", "spread_capture", 34, 10000002, "buy",
                             100.0, 10, approved=True, filled=True, order_id=None)
        row = self.db.conn.execute("SELECT mode, strategy, filled FROM trades").fetchone()
        self.assertEqual(row, ("paper", "spread_capture", 1))

    def test_empty_region(self):
        self.assertEqual(self.db.load_snapshot(12345), [])


class TestRecordedSnapshots(unittest.TestCase):
    def setUp(self):
        self.fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(self.fd)
        self.db = MarketDB(self.path)

    def tearDown(self):
        self.db.close()
        os.unlink(self.path)

    def test_record_and_load_roundtrip(self):
        orders = [
            make_order(1, 34, 100.0, is_buy=True, volume_total=50, volume_remain=30),
            make_order(2, 34, 110.0, is_buy=False, volume_total=20, volume_remain=20),
        ]
        ts = self.db.record_snapshot(10000002, orders, ts=1000.0)
        self.assertEqual(ts, 1000.0)
        loaded = self.db.load_recorded_snapshot(10000002, 1000.0)
        self.assertEqual(len(loaded), 2)
        by_id = {o.order_id: o for o in loaded}
        self.assertEqual(by_id[1].price, 100.0)
        self.assertTrue(by_id[1].is_buy_order)
        self.assertEqual(by_id[1].volume_remain, 30)

    def test_multiple_recordings_and_timestamps(self):
        self.db.record_snapshot(10000002, [make_order(1, 34, 100.0, is_buy=True)], ts=100.0)
        self.db.record_snapshot(10000002, [make_order(2, 34, 200.0, is_buy=False)], ts=200.0)
        self.db.record_snapshot(10000002, [make_order(3, 34, 300.0, is_buy=True)], ts=300.0)
        self.assertEqual(self.db.recording_count(10000002), 3)
        self.assertEqual(self.db.snapshot_timestamps(10000002), [100.0, 200.0, 300.0])
        # limit returns the most recent N
        self.assertEqual(self.db.snapshot_timestamps(10000002, limit=2), [200.0, 300.0])

    def test_prune_keeps_most_recent(self):
        for i in range(1, 6):
            self.db.record_snapshot(10000002, [make_order(i, 34, 100.0 * i, is_buy=True)],
                                    ts=float(i * 100))
        deleted = self.db.prune_snapshots(10000002, keep=2)
        self.assertEqual(deleted, 3)
        self.assertEqual(self.db.recording_count(10000002), 2)
        self.assertEqual(self.db.snapshot_timestamps(10000002), [400.0, 500.0])

    def test_recordings_isolated_by_region(self):
        self.db.record_snapshot(10000002, [make_order(1, 34, 100.0, is_buy=True)], ts=1.0)
        self.db.record_snapshot(10000043, [make_order(2, 35, 200.0, is_buy=True)], ts=2.0)
        self.assertEqual(self.db.recording_count(10000002), 1)
        self.assertEqual(self.db.recording_count(10000043), 1)
        self.assertEqual(len(self.db.load_recorded_snapshot(10000043, 2.0)), 1)


if __name__ == "__main__":
    unittest.main()
import unittest

from eve_mm.esi.models import Order, OrderBook


class TestOrderBook(unittest.TestCase):
    def _book(self):
        b = OrderBook(type_id=34, region_id=10000002)
        # sells (asks): 5.0, 5.2, 5.5  | buys (bids): 4.8, 4.5
        b.add(Order(1, 34, 60003760, 30000142, False, 5.0, 100, 100, 1, "region", 90, ""))
        b.add(Order(2, 34, 60003760, 30000142, False, 5.2, 100, 100, 1, "region", 90, ""))
        b.add(Order(3, 34, 60003760, 30000142, False, 5.5, 100, 100, 1, "region", 90, ""))
        b.add(Order(4, 34, 60003760, 30000142, True, 4.8, 100, 100, 1, "region", 90, ""))
        b.add(Order(5, 34, 60003760, 30000142, True, 4.5, 100, 100, 1, "region", 90, ""))
        return b.finalize()

    def test_best_bid_ask(self):
        b = self._book()
        self.assertEqual(b.best_bid, 4.8)
        self.assertEqual(b.best_ask, 5.0)

    def test_spread_and_pct(self):
        b = self._book()
        self.assertAlmostEqual(b.spread, 0.2)
        mid = (4.8 + 5.0) / 2
        self.assertAlmostEqual(b.spread_pct, 0.2 / mid)

    def test_mid_price(self):
        self.assertAlmostEqual(self._book().mid_price, 4.9)

    def test_sorted_best_first(self):
        b = self._book()
        self.assertEqual([o.price for o in b.sells], [5.0, 5.2, 5.5])
        self.assertEqual([o.price for o in b.buys], [4.8, 4.5])

    def test_depth(self):
        b = self._book()
        self.assertEqual(b.bid_depth(10), 200)
        self.assertEqual(b.ask_depth(2), 200)  # first 2 asks

    def test_empty_book(self):
        b = OrderBook(type_id=1, region_id=1).finalize()
        self.assertIsNone(b.best_bid)
        self.assertIsNone(b.best_ask)
        self.assertIsNone(b.spread)
        self.assertIsNone(b.spread_pct)
        self.assertIsNone(b.mid_price)

    def test_volume_sold(self):
        o = Order(1, 34, 60003760, 30000142, False, 5.0, 100, 40, 1, "region", 90, "")
        self.assertEqual(o.volume_sold, 60)


class TestOrderFromEsi(unittest.TestCase):
    def test_from_esi(self):
        d = {
            "order_id": 7460618240, "type_id": 85773, "location_id": 60003760,
            "system_id": 30000142, "is_buy_order": False, "price": 1000000.0,
            "volume_total": 5, "volume_remain": 5, "min_volume": 1,
            "range": "region", "duration": 90, "issued": "2026-11-01T18:23:36Z",
        }
        o = Order.from_esi(d)
        self.assertEqual(o.order_id, 7460618240)
        self.assertFalse(o.is_buy_order)
        self.assertEqual(o.price, 1000000.0)


if __name__ == "__main__":
    unittest.main()
"""Unit tests for the queue-position fill model (engine/fills.py).

These exercise the pure logic (volume_at_or_better + QueuePosition) without the
backtest engine, so the queue semantics are verified in isolation.
"""
import unittest

from eve_mm.engine.fills import volume_at_or_better, QueuePosition
from tests.helpers import make_book


class TestVolumeAtOrBetter(unittest.TestCase):
    def test_buy_counts_bids_at_or_above(self):
        # bids: 100 (500), 99 (300), 98 (100); asks irrelevant for a buy
        book = make_book(34, 10000002, bids=[(100, 500), (99, 300), (98, 100)],
                         asks=[(101, 200)])
        self.assertEqual(volume_at_or_better(book, 100, is_buy=True), 500)  # only >= 100
        self.assertEqual(volume_at_or_better(book, 99, is_buy=True), 800)   # 100 + 99
        self.assertEqual(volume_at_or_better(book, 98, is_buy=True), 900)   # all bids
        self.assertEqual(volume_at_or_better(book, 97, is_buy=True), 900)   # below all

    def test_sell_counts_asks_at_or_below(self):
        # asks: 100 (500), 101 (300), 102 (100)
        book = make_book(34, 10000002, bids=[(99, 200)],
                         asks=[(100, 500), (101, 300), (102, 100)])
        self.assertEqual(volume_at_or_better(book, 100, is_buy=False), 500)  # only <= 100
        self.assertEqual(volume_at_or_better(book, 101, is_buy=False), 800)  # 100 + 101
        self.assertEqual(volume_at_or_better(book, 102, is_buy=False), 900)  # all asks
        self.assertEqual(volume_at_or_better(book, 103, is_buy=False), 900)  # above all

    def test_empty_side_is_zero(self):
        book = make_book(34, 10000002, bids=[], asks=[(100, 500)])
        self.assertEqual(volume_at_or_better(book, 100, is_buy=True), 0)


class TestQueuePositionBuy(unittest.TestCase):
    def test_place_seeds_ahead_with_same_price_volume(self):
        # A buy@100 joins behind the existing 500 at 100 (and any better bids).
        book = make_book(34, 10000002, bids=[(100, 500), (101, 200)], asks=[(110, 500)])
        qp = QueuePosition.place(book, is_buy=True, price=100)
        self.assertEqual(qp.ahead, 700)        # 500 @100 + 200 @101 (better)
        self.assertFalse(qp.crossed)

    def test_no_fill_until_market_crosses(self):
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        qp = QueuePosition.place(book0, is_buy=True, price=100)
        # market never crosses (ask stays above 100), queue drains anyway
        book1 = make_book(34, 10000002, bids=[], asks=[(110, 500)])
        self.assertFalse(qp.update(book1))     # ahead -> 0 but not crossed

    def test_wall_blocks_fill_even_when_market_crosses(self):
        # buy@100 with a 500-unit wall at 100; market crosses (ask 99) but the
        # wall is still there -> no fill.
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        qp = QueuePosition.place(book0, is_buy=True, price=100)
        book1 = make_book(34, 10000002, bids=[(100, 500)], asks=[(99, 500)])
        self.assertFalse(qp.update(book1))     # crossed but ahead is still 500 -> no fill
        self.assertTrue(qp.crossed)            # market has crossed our price

    def test_fills_once_wall_consumed_and_market_crossed(self):
        book0 = make_book(34, 10000002, bids=[(100, 500)], asks=[(110, 500)])
        qp = QueuePosition.place(book0, is_buy=True, price=100)
        # step 1: market crosses (ask 99), wall partially eaten (500 -> 200)
        book1 = make_book(34, 10000002, bids=[(100, 200)], asks=[(99, 500)])
        self.assertFalse(qp.update(book1))     # crossed but ahead=200
        self.assertEqual(qp.ahead, 200)
        # step 2: wall fully consumed (200 -> 0)
        book2 = make_book(34, 10000002, bids=[], asks=[(99, 500)])
        self.assertTrue(qp.update(book2))      # crossed (sticky) + ahead=0 -> fill

    def test_crossed_is_sticky(self):
        # market crosses at step 1, moves away at step 2, wall consumed at step 3
        book0 = make_book(34, 10000002, bids=[(100, 100)], asks=[(110, 500)])
        qp = QueuePosition.place(book0, is_buy=True, price=100)
        book1 = make_book(34, 10000002, bids=[(100, 100)], asks=[(99, 500)])   # cross
        qp.update(book1)
        book2 = make_book(34, 10000002, bids=[(100, 100)], asks=[(105, 500)])  # moves away
        self.assertFalse(qp.update(book2))     # ahead still 100
        book3 = make_book(34, 10000002, bids=[], asks=[(105, 500)])             # wall gone
        self.assertTrue(qp.update(book3))      # sticky crossed + ahead=0 -> fill

    def test_none_book_is_noop(self):
        book0 = make_book(34, 10000002, bids=[(100, 100)], asks=[(110, 500)])
        qp = QueuePosition.place(book0, is_buy=True, price=100)
        self.assertFalse(qp.update(None))
        self.assertEqual(qp.ahead, 100)        # unchanged


class TestQueuePositionSell(unittest.TestCase):
    def test_sell_fills_when_bid_crosses_and_queue_consumed(self):
        # sell@100 with a 500-unit wall at 100; bid rises to 101 (crosses) but
        # wall remains -> no fill; wall consumed -> fill.
        book0 = make_book(34, 10000002, bids=[(99, 500)], asks=[(100, 500)])
        qp = QueuePosition.place(book0, is_buy=False, price=100)
        self.assertEqual(qp.ahead, 500)        # asks <= 100
        book1 = make_book(34, 10000002, bids=[(101, 500)], asks=[(100, 500)])  # bid crosses
        self.assertFalse(qp.update(book1))     # crossed but ahead still 500 -> no fill
        self.assertTrue(qp.crossed)
        book2 = make_book(34, 10000002, bids=[(101, 500)], asks=[])            # wall gone
        self.assertTrue(qp.update(book2))      # crossed + ahead=0 -> fill

    def test_sell_no_fill_without_cross(self):
        book0 = make_book(34, 10000002, bids=[(99, 500)], asks=[(100, 500)])
        qp = QueuePosition.place(book0, is_buy=False, price=100)
        book1 = make_book(34, 10000002, bids=[(99, 500)], asks=[])  # queue drained, no cross
        self.assertFalse(qp.update(book1))


if __name__ == "__main__":
    unittest.main()
import unittest

from eve_mm.market.book import build_books
from tests.helpers import make_order


class TestBuildBooks(unittest.TestCase):
    def test_groups_by_type_and_sorts(self):
        orders = [
            make_order(1, 34, 5.0, is_buy=False),
            make_order(2, 34, 4.8, is_buy=True),
            make_order(3, 35, 10.0, is_buy=False),
            make_order(4, 34, 5.2, is_buy=False),
        ]
        books = build_books(10000002, orders)
        self.assertEqual(set(books.keys()), {34, 35})
        b34 = books[34]
        self.assertEqual([o.price for o in b34.sells], [5.0, 5.2])
        self.assertEqual([o.price for o in b34.buys], [4.8])
        self.assertEqual(b34.best_bid, 4.8)
        self.assertEqual(b34.best_ask, 5.0)

    def test_empty(self):
        self.assertEqual(build_books(1, []), {})


if __name__ == "__main__":
    unittest.main()
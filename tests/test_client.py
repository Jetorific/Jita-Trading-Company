import unittest
from unittest import mock

from eve_mm.config import ESIConfig
from eve_mm.esi.client import ESIClient, ESIError


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, headers=None, text=""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else []
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._json


class FakeSession:
    """Records requests and returns queued responses (or a default)."""
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []  # list of (method, url, kwargs)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse(200, [])


def make_client(token_provider=None, responses=None):
    cfg = ESIConfig(request_delay_ms=0, user_agent="TestAgent/1.0 (test@example.com)",
                    compatibility_date="2026-07-21")
    session = FakeSession(responses)
    return ESIClient(cfg, token_provider=token_provider, session=session), session


class TestClientHeaders(unittest.TestCase):
    def test_public_headers(self):
        client, session = make_client()
        client._request("GET", "markets/prices")
        _, url, kwargs = session.calls[0]
        self.assertEqual(url, "https://esi.evetech.net/latest/markets/prices")
        headers = kwargs["headers"]
        self.assertEqual(headers["User-Agent"], "TestAgent/1.0 (test@example.com)")
        self.assertEqual(headers["X-Compatibility-Date"], "2026-07-21")
        self.assertEqual(headers["Accept"], "application/json")
        self.assertNotIn("Authorization", headers)

    def test_auth_header_added(self):
        client, session = make_client(token_provider=lambda: "TOKEN123")
        client._request("GET", "characters/1/orders", auth=True)
        headers = session.calls[0][2]["headers"]
        self.assertEqual(headers["Authorization"], "Bearer TOKEN123")

    def test_auth_without_provider_raises(self):
        client, _ = make_client(token_provider=None)
        with self.assertRaises(ESIError):
            client._request("GET", "characters/1/orders", auth=True)


class TestClientRetry(unittest.TestCase):
    def test_retries_on_420_then_succeeds(self):
        client, session = make_client(responses=[
            FakeResponse(420, headers={"Retry-After": "0"}),
            FakeResponse(200, [{"type_id": 34}]),
        ])
        # patch sleep so the test is instant
        with mock.patch("eve_mm.esi.client.time.sleep"):
            result = client._request("GET", "markets/prices")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(session.calls), 2)  # first 420, then success

    def test_404_raises(self):
        client, _ = make_client(responses=[FakeResponse(404, text="nope")])
        with self.assertRaises(ESIError):
            client._request("GET", "markets/999999/orders")


class TestClientEndpoints(unittest.TestCase):
    def test_get_all_prices_parses(self):
        client, _ = make_client(responses=[
            FakeResponse(200, [{"type_id": 34, "adjusted_price": 5.0, "average_price": 4.9}])
        ])
        prices = client.get_all_prices()
        self.assertEqual(prices[0]["type_id"], 34)

    def test_names_to_ids_flattens(self):
        client, _ = make_client(responses=[
            FakeResponse(200, {"inventory_type": [{"id": 34, "name": "Tritanium"}]})
        ])
        out = client.names_to_ids(["Tritanium"])
        self.assertEqual(out, {"Tritanium": 34})


if __name__ == "__main__":
    unittest.main()
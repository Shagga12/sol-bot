import unittest
from decimal import Decimal
from capital_connect_v1.bybit_linear_testnet import (
    BybitLinearTestnet, FuturesExecutionError,
)


class FakeExchange:
    def __init__(self):
        self.calls = []

    def __call__(self, method, path, params, authenticated):
        self.calls.append((method, path, params, authenticated))
        if path == "/v5/account/info":
            return {"marginMode": "ISOLATED_MARGIN"}
        if path == "/v5/market/instruments-info":
            return {"list": [{
                "status": "Trading",
                "lotSizeFilter": {"qtyStep": "0.01", "minOrderQty": "0.01", "maxMktOrderQty": "100"},
                "priceFilter": {"tickSize": "0.1"},
            }]}
        if path == "/v5/order/create":
            return {"orderId": "test-order-id"}
        if path == "/v5/position/list":
            return {"list": [{"symbol": "ETHUSDT", "size": "0.02",
                              "stopLoss": "2900", "takeProfit": "3200"}]}
        if path in ("/v5/order/realtime", "/v5/execution/list"):
            return {"list": []}
        return {}


class BybitLinearTestnetTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeExchange()
        self.client = BybitLinearTestnet("test-key", "test-secret", self.fake)

    def test_entry_uses_testnet_linear_and_attached_protection(self):
        result = self.client.market_entry_with_protection(
            "ETHUSDT", "Buy", "0.027", "2900", "3200", leverage=2
        )
        self.assertEqual(result["environment"], "TESTNET")
        self.assertEqual(result["qty"], "0.02")
        order = [c for c in self.fake.calls if c[1] == "/v5/order/create"][0]
        payload = order[2]
        self.assertEqual(payload["category"], "linear")
        self.assertEqual(payload["positionIdx"], 0)
        self.assertEqual(payload["tpslMode"], "Full")
        self.assertEqual(payload["stopLoss"], "2900")
        self.assertEqual(payload["takeProfit"], "3200")
        self.assertTrue(order[3])

    def test_rejects_nonapproved_symbols_and_sides(self):
        with self.assertRaises(FuturesExecutionError):
            self.client.market_entry_with_protection("SOLUSDT", "Buy", "1", "90", "110")
        with self.assertRaises(FuturesExecutionError):
            self.client.market_entry_with_protection("ETHUSDT", "Long", "1", "2900", "3200")

    def test_does_not_call_legacy_switch_isolated_endpoint(self):
        self.client.prepare_isolated("ETHUSDT", 2)
        self.assertFalse(any(c[1] == "/v5/position/switch-isolated" for c in self.fake.calls))
        self.assertTrue(any(c[1] == "/v5/account/info" for c in self.fake.calls))

    def test_refuses_cross_or_regular_margin_without_changing_account_mode(self):
        def cross_exchange(method, path, params, authenticated):
            if path == "/v5/account/info":
                return {"marginMode": "REGULAR_MARGIN"}
            return self.fake(method, path, params, authenticated)
        client = BybitLinearTestnet("test-key", "test-secret", cross_exchange)
        with self.assertRaises(FuturesExecutionError):
            client.prepare_isolated("ETHUSDT", 2)
        self.assertFalse(any(c[1] == "/v5/account/set-margin-mode" for c in self.fake.calls))

    def test_rejects_unsafe_leverage(self):
        with self.assertRaises(FuturesExecutionError):
            self.client.prepare_isolated("ETHUSDT", 10)

    def test_rejects_missing_credentials(self):
        with self.assertRaises(FuturesExecutionError):
            BybitLinearTestnet("", "")

    def test_verifies_exchange_position_protection(self):
        result = self.client.verify_position_and_protection("ETHUSDT")
        self.assertTrue(result["verified"])
        self.assertEqual(result["protected_positions"], 1)

    def test_instrument_metadata_is_exchange_sourced(self):
        result = self.client.instruments("BNBUSDT")
        self.assertEqual(result["qty_step"], Decimal("0.01"))
        self.assertEqual(result["min_qty"], Decimal("0.01"))


if __name__ == "__main__":
    unittest.main()

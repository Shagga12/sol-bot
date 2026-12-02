import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import io
from cc_binance_demo_client import BinanceDemoClient, BinanceDemoError, BASE_URL


class BinanceDemoClientTests(unittest.TestCase):
    def test_demo_host_is_fixed(self):
        client = BinanceDemoClient("demo-key", "demo-secret")
        with patch("cc_binance_demo_client.urlopen") as open_url:
            open_url.return_value.__enter__.return_value.read.return_value = b'{"canTrade":true}'
            self.assertEqual(client.account(), {"canTrade": True})
            request = open_url.call_args.args[0]
            self.assertTrue(request.full_url.startswith(BASE_URL + "/fapi/v2/account?"))
            self.assertEqual(request.get_header("X-mbx-apikey"), "demo-key")

    def test_test_order_uses_non_matching_endpoint(self):
        client = BinanceDemoClient("demo-key", "demo-secret")
        with patch("cc_binance_demo_client.urlopen") as open_url:
            open_url.return_value.__enter__.return_value.read.return_value = b'{}'
            self.assertEqual(client.test_order("SOLUSDT", "BUY", "0.01"), {})
            request = open_url.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertTrue(request.full_url.startswith(BASE_URL + "/fapi/v1/order/test?"))

    def test_rejects_unsupported_symbol(self):
        client = BinanceDemoClient("demo-key", "demo-secret")
        with self.assertRaises(BinanceDemoError):
            client.test_order("BTCUSDT", "BUY", "0.01")

    def test_rejects_invalid_side_and_quantity(self):
        client = BinanceDemoClient("demo-key", "demo-secret")
        with self.assertRaises(BinanceDemoError):
            client.test_order("SOLUSDT", "HOLD", "0.01")
        with self.assertRaises(BinanceDemoError):
            client.test_order("SOLUSDT", "BUY", "0")

    def test_requires_credentials(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(BinanceDemoError):
                BinanceDemoClient()


if __name__ == "__main__":
    unittest.main()

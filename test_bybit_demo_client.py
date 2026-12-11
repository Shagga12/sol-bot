import hashlib
import hmac
import json
import unittest
from unittest.mock import patch
from urllib.parse import urlparse, parse_qs

from bybit_demo_client import BASE_URL, BybitDemoAPIError, BybitDemoClient


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self):
        return json.dumps(self.payload).encode()


class BybitDemoClientTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        def opener(request, timeout=10):
            self.calls.append((request, timeout))
            return FakeResponse({"retCode": 0, "result": {"list": []}})
        self.client = BybitDemoClient("demo-key", "demo-secret", opener=opener, clock=lambda: 1710000000000)

    def test_uses_demo_host_and_private_position_endpoint(self):
        result = self.client.connection_check()
        request, timeout = self.calls[0]
        self.assertTrue(result["connected"])
        self.assertEqual(urlparse(request.full_url).netloc, "api-demo.bybit.com")
        self.assertEqual(urlparse(request.full_url).path, "/v5/position/list")
        self.assertEqual(parse_qs(urlparse(request.full_url).query), {"category": ["linear"], "settleCoin": ["USDT"]})

    def test_signs_get_request_using_bybit_v5_hmac_payload(self):
        request, _ = self.calls[0] if self.calls else (None, None)
        self.client.connection_check()
        request, _ = self.calls[-1]
        query = "category=linear&settleCoin=USDT"
        payload = "1710000000000demo-key5000" + query
        expected = hmac.new(b"demo-secret", payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(request.get_header("X-bapi-sign"), expected)

    def test_missing_credentials_fail_closed(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(BybitDemoAPIError):
                BybitDemoClient()

    def test_rejected_key_returns_safe_error_code(self):
        def rejected(request, timeout=10):
            return FakeResponse({"retCode": 10003, "retMsg": "invalid key"})
        client = BybitDemoClient("bad-key", "bad-secret", opener=rejected, clock=lambda: 1)
        with self.assertRaises(BybitDemoAPIError) as caught:
            client.connection_check()
        self.assertEqual(caught.exception.ret_code, 10003)
        self.assertNotIn("bad-secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

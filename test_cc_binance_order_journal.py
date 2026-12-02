import json
import unittest
from base64 import b64encode
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import Mock, patch
from uuid import uuid4

import cc_binance_demo_v2 as app


class OrderJournalRouteTests(unittest.TestCase):
    def setUp(self):
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.auth = "Basic " + b64encode(b"admin:test-password").decode()
        self.journal = Mock()
        self.journal.reserve.side_effect = [
            {"created": True, "status": "PREPARED"},
            {"created": False, "status": "PROTECTED"},
        ]

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def post(self, request):
        connection = HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request(
                "POST", "/binance-demo/open-protected", json.dumps(request),
                {"Authorization": self.auth, "Content-Type": "application/json"},
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_same_request_id_is_submitted_only_once(self):
        request_id = str(uuid4())
        request = {"request_id": request_id, "symbol": "SOLUSDT",
                   "direction": "LONG", "notional": 10, "leverage": 1}
        client = Mock()
        client.place_protected_demo_market_order.return_value = {"entry": {"orderId": 7}}
        with patch.dict(app.os.environ, {
            "CC_DEMO_PASSWORD": "test-password",
            "CC_BINANCE_DEMO_ORDERS_ENABLED": "true",
        }), patch.object(app, "order_journal", self.journal), \
             patch.object(app, "BinanceDemoClient", return_value=client):
            first_status, first = self.post(request)
            second_status, second = self.post(request)
        self.assertEqual(first_status, 200)
        self.assertEqual(first["status"], "PROTECTED")
        self.assertEqual(second_status, 409)
        self.assertTrue(second["duplicate"])
        client.place_protected_demo_market_order.assert_called_once()
        self.journal.set_status.assert_any_call(request_id, "SUBMITTING")
        self.journal.set_status.assert_any_call(
            request_id, "PROTECTED", result={"entry": {"orderId": 7}}
        )

    def test_ambiguous_timeout_is_not_replayed(self):
        request_id = str(uuid4())
        request = {"request_id": request_id, "symbol": "SOLUSDT",
                   "direction": "LONG", "notional": 10, "leverage": 1}
        self.journal.reserve.side_effect = [
            {"created": True, "status": "PREPARED"},
            {"created": False, "status": "UNKNOWN"},
        ]
        client = Mock()
        client.place_protected_demo_market_order.side_effect = TimeoutError()
        with patch.dict(app.os.environ, {
            "CC_DEMO_PASSWORD": "test-password",
            "CC_BINANCE_DEMO_ORDERS_ENABLED": "true",
        }), patch.object(app, "order_journal", self.journal), \
             patch.object(app, "BinanceDemoClient", return_value=client):
            first_status, first = self.post(request)
            second_status, second = self.post(request)
        self.assertEqual(first_status, 502)
        self.assertEqual(first["status"], "UNKNOWN")
        self.assertEqual(second_status, 409)
        self.assertTrue(second["duplicate"])
        client.place_protected_demo_market_order.assert_called_once()
        self.journal.set_status.assert_any_call(
            request_id, "UNKNOWN", error="TimeoutError"
        )


if __name__ == "__main__":
    unittest.main()

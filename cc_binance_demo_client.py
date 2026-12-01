"""Binance USD-M Futures Demo API client. Demo host is fixed; live trading is unsupported."""
import hashlib
import hmac
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://demo-fapi.binance.com"
ALLOWED_SYMBOLS = {"SOLUSDT", "BSBUSDT"}


class BinanceDemoError(RuntimeError):
    pass


class BinanceDemoClient:
    def __init__(self, api_key=None, api_secret=None, timeout=8):
        self.api_key = api_key if api_key is not None else os.getenv("CC_BINANCE_DEMO_API_KEY", "")
        self.api_secret = api_secret if api_secret is not None else os.getenv("CC_BINANCE_DEMO_API_SECRET", "")
        self.timeout = timeout
        if not self.api_key or not self.api_secret:
            raise BinanceDemoError("Binance Demo API credentials are not configured.")

    def _signed_request(self, method, path, params=None):
        values = dict(params or {})
        values["recvWindow"] = 5000
        values["timestamp"] = int(time.time() * 1000)
        query = urlencode(values)
        signature = hmac.new(self.api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = BASE_URL + path + "?" + query + "&signature=" + signature
        request = Request(url, method=method, headers={"X-MBX-APIKEY": self.api_key})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                import json
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            # Do not include request URL, headers, or signature in logs/errors.
            try:
                import json
                payload = json.loads(error.read().decode("utf-8"))
                message = payload.get("msg", "Binance rejected the request")
                code = payload.get("code", error.code)
            except Exception:
                message, code = "Binance rejected the request", error.code
            raise BinanceDemoError(f"Binance Demo API error {code}: {message}") from None
        except (URLError, TimeoutError, OSError):
            raise BinanceDemoError("Could not reach Binance Futures Demo API.") from None

    def account(self):
        """Read authenticated Futures Demo account information; submits no orders."""
        return self._signed_request("GET", "/fapi/v2/account")

    def test_order(self, symbol, side, quantity):
        """Validate an order on Binance's /order/test endpoint; it does not match."""
        if symbol not in ALLOWED_SYMBOLS:
            raise BinanceDemoError("Symbol is not enabled for this Capital Connect demo.")
        if side not in {"BUY", "SELL"}:
            raise BinanceDemoError("Invalid order side.")
        try:
            qty = float(quantity)
        except (TypeError, ValueError):
            raise BinanceDemoError("Invalid test quantity.") from None
        if not 0 < qty < 1000000:
            raise BinanceDemoError("Invalid test quantity.")
        return self._signed_request("POST", "/fapi/v1/order/test", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": str(quantity)
        })

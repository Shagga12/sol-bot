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

def _public_get(self, path, params=None):
        import json
        from urllib.request import Request, urlopen
        url = BASE_URL + path
        if params:
            url += "?" + urlencode(params)
        try:
            with urlopen(Request(url), timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            raise BinanceDemoError("Could not retrieve Binance Demo market metadata.") from None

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
        self._validate_order_inputs(symbol, side, quantity)
        return self._signed_request("POST", "/fapi/v1/order/test", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": str(quantity)
        })

    @staticmethod
    def _validate_order_inputs(symbol, side, quantity):
        if symbol not in ALLOWED_SYMBOLS:
            raise BinanceDemoError("Symbol is not enabled for this Capital Connect demo.")
        if side not in {"BUY", "SELL"}:
            raise BinanceDemoError("Invalid order side.")
        try:
            qty = float(quantity)
        except (TypeError, ValueError):
            raise BinanceDemoError("Invalid order quantity.") from None
        if not 0 < qty < 1000000:
            raise BinanceDemoError("Invalid order quantity.")

    def _quantity_for_notional(self, symbol, notional):
        if symbol not in ALLOWED_SYMBOLS:
            raise BinanceDemoError("Symbol is not enabled for this Capital Connect demo.")
        try:
            notional = float(notional)
        except (TypeError, ValueError):
            raise BinanceDemoError("Invalid demo notional.") from None
        if not 5 <= notional <= 100:
            raise BinanceDemoError("Demo order notional must be between 5 and 100 USDT.")
        info = self._public_get("/fapi/v1/exchangeInfo")
        item = next((x for x in info.get("symbols", []) if x.get("symbol") == symbol), None)
        if not item or item.get("status") != "TRADING":
            raise BinanceDemoError("Symbol is not currently tradable on Binance Demo.")
        filters = {x["filterType"]: x for x in item.get("filters", [])}
        price = float(self._public_get("/fapi/v1/ticker/price", {"symbol": symbol})["price"])
        lot = filters.get("LOT_SIZE", {})
        step = float(lot.get("stepSize", "0"))
        minimum = float(lot.get("minQty", "0"))
        if price <= 0 or step <= 0:
            raise BinanceDemoError("Binance returned invalid symbol trading rules.")
        import math
        quantity = math.floor((notional / price) / step) * step
        precision = max(0, len(str(lot["stepSize"]).rstrip("0").split(".")[-1]))
        quantity = round(quantity, precision)
        if quantity < minimum:
            raise BinanceDemoError("Demo notional is below the minimum order quantity for this symbol.")
        return format(quantity, f".{precision}f"), price, item

    def place_protected_demo_market_order(self, symbol, direction, notional, leverage,
                                          stop_loss_pct=0.01, take_profit_pct=0.04):
        """Place a small Futures Demo market entry and attach close-position protections.

        This method is deliberately fixed to the Binance Demo host. If either protective
        order cannot be attached, it attempts an immediate reduce-only market close.
        """
        if direction not in {"LONG", "SHORT"}:
            raise BinanceDemoError("Direction must be LONG or SHORT.")
        if not isinstance(leverage, int) or not 1 <= leverage <= 20:
            raise BinanceDemoError("Leverage must be between 1x and 20x.")
        if not (0 < stop_loss_pct <= 0.02 and 0 < take_profit_pct <= 0.10):
            raise BinanceDemoError("Protective order percentages are outside allowed demo limits.")
        quantity, reference_price, _ = self._quantity_for_notional(symbol, notional)
        mode = self._signed_request("GET", "/fapi/v1/positionSide/dual")
        if mode.get("dualSidePosition"):
            raise BinanceDemoError("Hedge mode is not supported by this demo integration; switch Binance Demo to one-way mode.")
        self._signed_request("POST", "/fapi/v1/leverage", {
            "symbol": symbol, "leverage": leverage
        })
        entry_side = "BUY" if direction == "LONG" else "SELL"
        exit_side = "SELL" if direction == "LONG" else "BUY"
        entry = self._signed_request("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": entry_side, "type": "MARKET", "quantity": quantity,
            "newOrderRespType": "RESULT"
        })
        try:
            avg_price = float(entry.get("avgPrice") or reference_price)
            if avg_price <= 0:
                avg_price = reference_price
            if direction == "LONG":
                stop_price = avg_price * (1 - stop_loss_pct)
                take_price = avg_price * (1 + take_profit_pct)
            else:
                stop_price = avg_price * (1 + stop_loss_pct)
                take_price = avg_price * (1 - take_profit_pct)
            price_precision = int(next(x for x in _[0]["filters"] if x["filterType"] == "PRICE_FILTER")["tickSize"].rstrip("0").split(".")[-1]) if False else 2
            stop = self._signed_request("POST", "/fapi/v1/order", {
                "symbol": symbol, "side": exit_side, "type": "STOP_MARKET",
                "stopPrice": f"{stop_price:.{price_precision}f}", "closePosition": "true",
                "workingType": "MARK_PRICE"
            })
            take = self._signed_request("POST", "/fapi/v1/order", {
                "symbol": symbol, "side": exit_side, "type": "TAKE_PROFIT_MARKET",
                "stopPrice": f"{take_price:.{price_precision}f}", "closePosition": "true",
                "workingType": "MARK_PRICE"
            })
            return {"entry": entry, "stop_loss": stop, "take_profit": take,
                    "symbol": symbol, "direction": direction, "quantity": quantity,
                    "reference_price": reference_price, "leverage": leverage}
        except Exception as protection_error:
            try:
                self._signed_request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
                self._signed_request("POST", "/fapi/v1/order", {
                    "symbol": symbol, "side": exit_side, "type": "MARKET",
                    "quantity": quantity, "reduceOnly": "true"
                })
            except Exception:
                raise BinanceDemoError("Protective orders failed and emergency close could not be confirmed. Stop the demo and inspect Binance Demo positions immediately.") from None
            raise BinanceDemoError("Protective orders failed; the demo entry was emergency-closed.") from None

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

"""Binance USD-M Futures Demo client. This module cannot target live Binance."""
import hashlib
import hmac
import json
import math
import os
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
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
        url = BASE_URL + path
        if params:
            url += "?" + urlencode(params)
        try:
            with urlopen(Request(url), timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            raise BinanceDemoError("Could not retrieve Binance Demo market metadata.") from None

    def _signed_request(self, method, path, params=None):
        values = dict(params or {})
        values["recvWindow"] = 5000
        values["timestamp"] = int(time.time() * 1000)
        query = urlencode(values)
        signature = hmac.new(self.api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        request = Request(
            BASE_URL + path + "?" + query + "&signature=" + signature,
            method=method,
            headers={"X-MBX-APIKEY": self.api_key},
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            try:
                payload = json.loads(error.read().decode("utf-8"))
                message = payload.get("msg", "Binance rejected the request")
                code = payload.get("code", error.code)
            except Exception:
                message, code = "Binance rejected the request", error.code
            raise BinanceDemoError(f"Binance Demo API error {code}: {message}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise BinanceDemoError("Could not reach Binance Futures Demo API.") from None

    def account(self):
        """Read authenticated Futures Demo account information; submits no orders."""
        return self._signed_request("GET", "/fapi/v2/account")

    def verify_flat_and_no_open_orders(self, symbol):
        """Confirm exchange-side flat position and no resting orders for reconciliation."""
        if symbol not in ALLOWED_SYMBOLS:
            raise BinanceDemoError("Symbol is not enabled for this Capital Connect demo.")
        amount = self._position_amount(symbol)
        orders = self._signed_request("GET", "/fapi/v1/openOrders", {"symbol": symbol})
        if amount != 0 or not isinstance(orders, list) or orders:
            raise BinanceDemoError(
                "Reconciliation blocked: Binance Demo still reports a position or open order."
            )
        return {"symbol": symbol, "position_amount": str(amount), "open_orders": 0}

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

    def test_order(self, symbol, side, quantity):
        """Validate an order via Binance /order/test; it does not execute or match."""
        self._validate_order_inputs(symbol, side, quantity)
        return self._signed_request("POST", "/fapi/v1/order/test", {
            "symbol": symbol, "side": side, "type": "MARKET", "quantity": str(quantity)
        })

    def _quantity_for_notional(self, symbol, notional):
        if symbol not in ALLOWED_SYMBOLS:
            raise BinanceDemoError("Symbol is not enabled for this Capital Connect demo.")
        try:
            notional = Decimal(str(notional))
        except Exception:
            raise BinanceDemoError("Invalid demo notional.") from None
        if not Decimal("5") <= notional <= Decimal("100"):
            raise BinanceDemoError("Demo order notional must be between 5 and 100 USDT.")
        info = self._public_get("/fapi/v1/exchangeInfo")
        item = next((x for x in info.get("symbols", []) if x.get("symbol") == symbol), None)
        if not item or item.get("status") != "TRADING":
            raise BinanceDemoError("Symbol is not currently tradable on Binance Demo.")
        filters = {x["filterType"]: x for x in item.get("filters", [])}
        lot = filters.get("LOT_SIZE", {})
        price_filter = filters.get("PRICE_FILTER", {})
        step = Decimal(lot.get("stepSize", "0"))
        tick = Decimal(price_filter.get("tickSize", "0"))
        minimum = Decimal(lot.get("minQty", "0"))
        price = Decimal(str(self._public_get("/fapi/v1/ticker/price", {"symbol": symbol})["price"]))
        if price <= 0 or step <= 0 or tick <= 0:
            raise BinanceDemoError("Binance returned invalid symbol trading rules.")
        raw_quantity = (notional / price / step).to_integral_value(rounding=ROUND_DOWN) * step
        if raw_quantity < minimum:
            raise BinanceDemoError("Demo notional is below the minimum order quantity for this symbol.")
        return raw_quantity, price, tick

    @staticmethod
    def _round_price(price, tick, rounding):
        rounded = (price / tick).to_integral_value(rounding=rounding) * tick
        return format(rounded, "f")

    def _position_amount(self, symbol):
        rows = self._signed_request("GET", "/fapi/v2/positionRisk", {"symbol": symbol})
        if isinstance(rows, dict):
            rows = [rows]
        matches = [row for row in rows if row.get("symbol") == symbol]
        if len(matches) != 1:
            raise BinanceDemoError("Could not verify the Binance Demo position for this symbol.")
        try:
            return Decimal(str(matches[0].get("positionAmt", "0")))
        except Exception:
            raise BinanceDemoError("Binance returned an invalid position amount.") from None

    def _emergency_close_actual_position(self, symbol):
        amount = self._position_amount(symbol)
        if amount == 0:
            return
        info = self._public_get("/fapi/v1/exchangeInfo")
        item = next((x for x in info.get("symbols", []) if x.get("symbol") == symbol), None)
        if not item:
            raise BinanceDemoError("Could not verify the symbol quantity rules for emergency close.")
        lot = next((x for x in item.get("filters", []) if x.get("filterType") == "LOT_SIZE"), {})
        step = Decimal(lot.get("stepSize", "0"))
        quantity = (abs(amount) / step).to_integral_value(rounding=ROUND_DOWN) * step if step > 0 else Decimal("0")
        if quantity <= 0:
            raise BinanceDemoError("Actual demo position is below the permitted close quantity.")
        self._signed_request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol})
        self._signed_request("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": "SELL" if amount > 0 else "BUY",
            "type": "MARKET", "quantity": format(quantity, "f"), "reduceOnly": "true"
        })
        if self._position_amount(symbol) != 0:
            raise BinanceDemoError("Binance Demo still reports an open position after emergency close.")

    def place_protected_demo_market_order(self, symbol, direction, notional, leverage,
                                          stop_loss_pct=0.01, take_profit_pct=0.04):
        """Place a small Futures Demo market entry with exchange-side stop and take-profit.

        Demo host is fixed. If protection placement fails, cancel open orders and attempt
        an immediate reduce-only market close. The caller must still verify the returned
        position and both protective orders in Binance Demo.
        """
        if direction not in {"LONG", "SHORT"}:
            raise BinanceDemoError("Direction must be LONG or SHORT.")
        if not isinstance(leverage, int) or not 1 <= leverage <= 20:
            raise BinanceDemoError("Leverage must be between 1x and 20x.")
        if not (0 < float(stop_loss_pct) <= 0.02 and 0 < float(take_profit_pct) <= 0.10):
            raise BinanceDemoError("Protective order percentages are outside allowed demo limits.")

        quantity, reference_price, tick = self._quantity_for_notional(symbol, notional)
        mode = self._signed_request("GET", "/fapi/v1/positionSide/dual")
        if mode.get("dualSidePosition"):
            raise BinanceDemoError("Hedge mode is not supported; use one-way mode in Binance Demo.")
        if self._position_amount(symbol) != 0:
            raise BinanceDemoError("A Binance Demo position is already open for this symbol; refusing a second entry.")
        self._signed_request("POST", "/fapi/v1/leverage", {
            "symbol": symbol, "leverage": leverage
        })
        entry_side = "BUY" if direction == "LONG" else "SELL"
        exit_side = "SELL" if direction == "LONG" else "BUY"
        entry = self._signed_request("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": entry_side, "type": "MARKET",
            "quantity": format(quantity, "f"), "newOrderRespType": "RESULT"
        })
        try:
            avg_price = Decimal(str(entry.get("avgPrice") or reference_price))
            if avg_price <= 0:
                avg_price = reference_price
            stop_fraction = Decimal(str(stop_loss_pct))
            take_fraction = Decimal(str(take_profit_pct))
            if direction == "LONG":
                stop_raw = avg_price * (1 - stop_fraction)
                take_raw = avg_price * (1 + take_fraction)
                stop_round, take_round = ROUND_DOWN, ROUND_UP
            else:
                stop_raw = avg_price * (1 + stop_fraction)
                take_raw = avg_price * (1 - take_fraction)
                stop_round, take_round = ROUND_UP, ROUND_DOWN
            stop_price = self._round_price(stop_raw, tick, stop_round)
            take_price = self._round_price(take_raw, tick, take_round)
            stop = self._signed_request("POST", "/fapi/v1/order", {
                "symbol": symbol, "side": exit_side, "type": "STOP_MARKET",
                "stopPrice": stop_price, "closePosition": "true", "workingType": "MARK_PRICE"
            })
            take = self._signed_request("POST", "/fapi/v1/order", {
                "symbol": symbol, "side": exit_side, "type": "TAKE_PROFIT_MARKET",
                "stopPrice": take_price, "closePosition": "true", "workingType": "MARK_PRICE"
            })
            return {
                "entry": entry, "stop_loss": stop, "take_profit": take,
                "symbol": symbol, "direction": direction, "quantity": format(quantity, "f"),
                "reference_price": str(reference_price), "leverage": leverage,
                "stop_price": stop_price, "take_profit_price": take_price,
            }
        except Exception:
            try:
                self._emergency_close_actual_position(symbol)
            except Exception:
                raise BinanceDemoError(
                    "Protection failed and emergency close was not confirmed. Stop the demo and inspect the Binance Demo position immediately."
                ) from None
            raise BinanceDemoError("Protection failed; the demo entry was emergency-closed.") from None

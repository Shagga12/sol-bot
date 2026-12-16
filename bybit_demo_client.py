"""Authenticated Bybit V5 Demo Trading REST client.

This client is deliberately pinned to Bybit's isolated Demo Trading endpoint.
It never falls back to mainnet or testnet.
"""
import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://api-demo.bybit.com"
RECV_WINDOW = "5000"


class BybitDemoAPIError(RuntimeError):
    def __init__(self, message, ret_code=None):
        super().__init__(message)
        self.ret_code = ret_code


class BybitDemoClient:
    def __init__(self, api_key=None, api_secret=None, *, opener=None, clock=None):
        self.api_key = api_key if api_key is not None else os.getenv("BYBIT_DEMO_API_KEY", "")
        self.api_secret = api_secret if api_secret is not None else os.getenv("BYBIT_DEMO_API_SECRET", "")
        self.opener = opener or urlopen
        self.clock = clock or (lambda: int(time.time() * 1000))
        if not self.api_key or not self.api_secret:
            raise BybitDemoAPIError("Bybit Demo API credentials are not configured.")

    @staticmethod
    def _query(params):
        return urlencode(sorted((str(k), str(v)) for k, v in (params or {}).items()))

    def _request(self, method, path, params=None, body=None):
        method = method.upper()
        query = self._query(params) if method == "GET" else ""
        payload = json.dumps(body or {}, separators=(",", ":"), ensure_ascii=False) if method != "GET" else ""
        timestamp = str(self.clock())
        sign_payload = timestamp + self.api_key + RECV_WINDOW + (query if method == "GET" else payload)
        signature = hmac.new(self.api_secret.encode(), sign_payload.encode(), hashlib.sha256).hexdigest()
        url = BASE_URL + path + (("?" + query) if query else "")
        headers = {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": RECV_WINDOW,
            "X-BAPI-SIGN": signature,
            "Content-Type": "application/json",
            "User-Agent": "CapitalConnect-Bybit-Demo/1.0",
        }
        data = payload.encode() if method != "GET" else None
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener(request, timeout=10) as response:
                result = json.loads(response.read().decode("utf-8"))
        except BybitDemoAPIError:
            raise
        except Exception:
            raise BybitDemoAPIError("Bybit Demo API request failed; check service connectivity and key environment.") from None
        if not isinstance(result, dict):
            raise BybitDemoAPIError("Bybit Demo API returned an invalid response.")
        code = result.get("retCode")
        if code != 0:
            # Do not include request headers, credentials, or raw response in errors/logs.
            raise BybitDemoAPIError("Bybit Demo API rejected the request (retCode %s)." % code, ret_code=code)
        return result.get("result") or {}

    def get_linear_positions(self, symbol=None):
        params = {"category": "linear", "settleCoin": "USDT"}
        if symbol:
            params["symbol"] = symbol
            params.pop("settleCoin", None)
        result = self._request("GET", "/v5/position/list", params)
        return result.get("list", [])

    def get_open_orders(self, symbol):
        result = self._request("GET", "/v5/order/realtime", {
            "category": "linear", "symbol": symbol
        })
        return result.get("list", [])

    def get_order_history(self, symbol, limit=20):
        result = self._request("GET", "/v5/order/history", {
            "category": "linear", "symbol": symbol, "limit": str(limit)
        })
        return result.get("list", [])

    def get_instrument(self, symbol):
        result = self._request("GET", "/v5/market/instruments-info",
                               {"category": "linear", "symbol": symbol})
        rows = result.get("list", [])
        if not rows or rows[0].get("symbol") != symbol:
            raise BybitDemoAPIError("Bybit Demo did not return instrument rules.")
        return rows[0]

    def set_one_x_leverage(self, symbol):
        try:
            self._request("POST", "/v5/position/set-leverage", body={
                "category": "linear", "symbol": symbol,
                "buyLeverage": "1", "sellLeverage": "1"
            })
        except BybitDemoAPIError as error:
            # Bybit returns 110043 when leverage is already set to the requested value.
            if error.ret_code != 110043:
                raise

    def place_market_order(self, symbol, side, qty, order_link_id, *, reduce_only=False):
        if side not in ("Buy", "Sell"):
            raise BybitDemoAPIError("Invalid order side.")
        return self._request("POST", "/v5/order/create", body={
            "category": "linear", "symbol": symbol, "side": side,
            "orderType": "Market", "qty": str(qty), "positionIdx": 0,
            "timeInForce": "IOC", "reduceOnly": bool(reduce_only),
            "orderLinkId": order_link_id
        })

    def set_trading_stop(self, symbol, take_profit, stop_loss):
        return self._request("POST", "/v5/position/trading-stop", body={
            "category": "linear", "symbol": symbol, "tpslMode": "Full",
            "positionIdx": 0, "takeProfit": str(take_profit),
            "stopLoss": str(stop_loss), "tpOrderType": "Market",
            "slOrderType": "Market", "tpTriggerBy": "MarkPrice",
            "slTriggerBy": "MarkPrice"
        })

    def get_tickers(self, symbol):
        result = self._request("GET", "/v5/market/tickers",
                               {"category": "linear", "symbol": symbol})
        rows = result.get("list", [])
        if not rows or rows[0].get("symbol") != symbol:
            raise BybitDemoAPIError("Bybit Demo did not return ticker data.")
        return rows[0]

    def set_leverage(self, symbol, leverage):
        value = str(leverage)
        try:
            self._request("POST", "/v5/position/set-leverage", body={
                "category": "linear", "symbol": symbol,
                "buyLeverage": value, "sellLeverage": value
            })
        except BybitDemoAPIError as error:
            if error.ret_code != 110043:
                raise

    def close_position_reduce_only(self, symbol, side, qty, order_link_id):
        return self.place_market_order(symbol, side, qty, order_link_id,
                                       reduce_only=True)

    def connection_check(self):
        positions = self.get_linear_positions()
        return {"connected": True, "position_count": len(positions)}

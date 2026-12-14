"""Fail-closed Bybit USDT-linear Futures TESTNET execution adapter.

This module is deliberately testnet-only. It never selects the mainnet host,
never transfers funds, and has no unattended strategy loop. A caller must
explicitly invoke an entry method with a validated risk plan.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from decimal import Decimal, ROUND_DOWN
from urllib.parse import urlencode
from urllib.request import Request, urlopen


HOST = "https://api-testnet.bybit.com"
ALLOWED_SYMBOLS = frozenset({"ETHUSDT", "BNBUSDT"})
CATEGORY = "linear"


class FuturesExecutionError(RuntimeError):
    """Safe, non-secret execution failure."""


def _d(value):
    try:
        result = Decimal(str(value))
    except Exception:
        raise FuturesExecutionError("Invalid numeric input") from None
    if not result.is_finite():
        raise FuturesExecutionError("Non-finite numeric input")
    return result


def _floor_step(value, step):
    value, step = _d(value), _d(step)
    if value <= 0 or step <= 0:
        raise FuturesExecutionError("Quantity and instrument step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


class BybitLinearTestnet:
    """Explicit, single-account Bybit linear Futures testnet client."""

    def __init__(self, api_key=None, api_secret=None, request_fn=None):
        self.api_key = (api_key if api_key is not None else os.getenv("BYBIT_TESTNET_API_KEY", "")).strip()
        self.api_secret = (api_secret if api_secret is not None else os.getenv("BYBIT_TESTNET_API_SECRET", "")).strip()
        self._request_fn = request_fn
        if not self.api_key or not self.api_secret or self.api_key == self.api_secret:
            raise FuturesExecutionError("Bybit TESTNET API credentials are not configured correctly")

    def _request(self, method, path, params=None, authenticated=False):
        params = params or {}
        if self._request_fn:
            return self._request_fn(method, path, params, authenticated)
        method = method.upper()
        if method == "GET":
            payload = urlencode(sorted((k, str(v)) for k, v in params.items()))
        elif method == "POST":
            payload = json.dumps(params, separators=(",", ":"), sort_keys=True)
        else:
            raise FuturesExecutionError("Unsupported HTTP method")
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if authenticated:
            stamp = str(int(time.time() * 1000))
            window = "5000"
            sign_payload = stamp + self.api_key + window + payload
            signature = hmac.new(self.api_secret.encode(), sign_payload.encode(), hashlib.sha256).hexdigest()
            headers.update({
                "X-BAPI-API-KEY": self.api_key,
                "X-BAPI-TIMESTAMP": stamp,
                "X-BAPI-RECV-WINDOW": window,
                "X-BAPI-SIGN": signature,
            })
        url = HOST + path + (("?" + payload) if method == "GET" and payload else "")
        req = Request(url, data=payload.encode() if method == "POST" else None,
                      headers=headers, method=method)
        try:
            with urlopen(req, timeout=12) as response:
                result = json.load(response)
        except Exception:
            raise FuturesExecutionError("Bybit TESTNET request failed; reconcile exchange state before retrying") from None
        if result.get("retCode") != 0:
            raise FuturesExecutionError("Bybit TESTNET rejected request: " + str(result.get("retCode", "unknown")))
        return result.get("result", {})

    def instruments(self, symbol):
        self._check_symbol(symbol)
        result = self._request("GET", "/v5/market/instruments-info",
                               {"category": CATEGORY, "symbol": symbol})
        rows = result.get("list") or []
        if len(rows) != 1:
            raise FuturesExecutionError("Instrument metadata unavailable")
        item = rows[0]
        if item.get("status") != "Trading":
            raise FuturesExecutionError("Instrument is not trading")
        lot = item.get("lotSizeFilter") or {}
        price = item.get("priceFilter") or {}
        return {
            "symbol": symbol,
            "qty_step": _d(lot.get("qtyStep")),
            "min_qty": _d(lot.get("minOrderQty")),
            "max_qty": _d(lot.get("maxMktOrderQty")),
            "tick_size": _d(price.get("tickSize")),
        }

    @staticmethod
    def _check_symbol(symbol):
        if symbol not in ALLOWED_SYMBOLS:
            raise FuturesExecutionError("Only ETHUSDT and BNBUSDT are enabled on TESTNET")

    def account_snapshot(self, symbol):
        self._check_symbol(symbol)
        positions = self._request("GET", "/v5/position/list",
                                  {"category": CATEGORY, "symbol": symbol}, True)
        orders = self._request("GET", "/v5/order/realtime",
                               {"category": CATEGORY, "symbol": symbol}, True)
        executions = self._request("GET", "/v5/execution/list",
                                   {"category": CATEGORY, "symbol": symbol, "limit": 50}, True)
        return {"positions": positions.get("list", []), "orders": orders.get("list", []),
                "executions": executions.get("list", [])}

    def prepare_isolated(self, symbol, leverage):
        self._check_symbol(symbol)
        lev = _d(leverage)
        if lev < 1 or lev > 5 or lev != lev.to_integral_value():
            raise FuturesExecutionError("Test leverage must be a whole number from 1x to 5x")
        # In UTA, margin mode is account-wide; the old per-symbol
        # /v5/position/switch-isolated endpoint is not valid for this flow.
        # Never change the user's account-wide margin mode automatically.
        account = self._request("GET", "/v5/account/info", {}, True)
        if account.get("marginMode") != "ISOLATED_MARGIN":
            raise FuturesExecutionError(
                "Bybit account is not in ISOLATED_MARGIN; change it deliberately in Bybit, then rerun"
            )
        self._request("POST", "/v5/position/set-leverage", {
            "category": CATEGORY, "symbol": symbol,
            "buyLeverage": str(lev), "sellLeverage": str(lev),
        }, True)
        return {"symbol": symbol, "margin_mode": "ISOLATED", "leverage": int(lev)}

    def market_entry_with_protection(self, symbol, side, quantity, stop_loss, take_profit,
                                     leverage=1):
        """Submit one TESTNET market entry with exchange-held full-position TP/SL.

        This is a manually invoked primitive, not an autonomous trading strategy.
        """
        self._check_symbol(symbol)
        if side not in ("Buy", "Sell"):
            raise FuturesExecutionError("Side must be Buy or Sell")
        qty = _d(quantity)
        sl, tp = _d(stop_loss), _d(take_profit)
        if qty <= 0 or sl <= 0 or tp <= 0:
            raise FuturesExecutionError("Quantity and protective prices must be positive")
        self.prepare_isolated(symbol, leverage)
        meta = self.instruments(symbol)
        qty = _floor_step(qty, meta["qty_step"])
        if qty < meta["min_qty"] or qty > meta["max_qty"]:
            raise FuturesExecutionError("Rounded quantity is outside exchange instrument limits")
        link_id = "cc-" + uuid.uuid4().hex[:28]
        payload = {
            "category": CATEGORY, "symbol": symbol, "side": side,
            "orderType": "Market", "qty": format(qty, "f"),
            "positionIdx": 0, "timeInForce": "IOC", "orderLinkId": link_id,
            "tpslMode": "Full", "stopLoss": format(sl, "f"),
            "takeProfit": format(tp, "f"), "tpTriggerBy": "MarkPrice",
            "slTriggerBy": "MarkPrice", "tpOrderType": "Market",
            "slOrderType": "Market",
        }
        result = self._request("POST", "/v5/order/create", payload, True)
        return {"symbol": symbol, "side": side, "qty": format(qty, "f"),
                "order_id": result.get("orderId"), "order_link_id": link_id,
                "environment": "TESTNET", "protection_requested": True,
                "exchange_response": "ACCEPTED_NOT_FILL_VERIFIED"}

    def verify_position_and_protection(self, symbol):
        """Verify open linear position and exchange-attached TP/SL values."""
        snapshot = self.account_snapshot(symbol)
        open_positions = [p for p in snapshot["positions"] if _d(p.get("size", "0")) > 0]
        protected = [p for p in open_positions if _d(p.get("stopLoss", "0")) > 0
                     and _d(p.get("takeProfit", "0")) > 0]
        return {
            "symbol": symbol,
            "open_positions": len(open_positions),
            "protected_positions": len(protected),
            "verified": len(open_positions) > 0 and len(open_positions) == len(protected),
            "positions": open_positions,
            "open_orders": snapshot["orders"],
            "recent_executions": snapshot["executions"],
        }

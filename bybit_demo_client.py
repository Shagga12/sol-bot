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

    def get_linear_positions(self):
        result = self._request("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT"})
        return result.get("list", [])

    def connection_check(self):
        positions = self.get_linear_positions()
        return {"connected": True, "position_count": len(positions)}

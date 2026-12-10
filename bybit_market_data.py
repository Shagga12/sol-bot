"""Public Bybit V5 market-data adapter for paper trading only.

No API keys, private endpoints, account access, or order submission are used.
"""
import json
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://api.bybit.com"
ALLOWED_SYMBOLS = {"SOLUSDT", "BTCUSDT", "ETHUSDT", "BNBUSDT"}


class BybitMarketDataError(RuntimeError):
    pass


def _get(path, params, timeout=8):
    url = BASE_URL + path + "?" + urlencode(params)
    try:
        with urlopen(Request(url, headers={"User-Agent": "CapitalConnect-Paper/1.0"}),
                     timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        raise BybitMarketDataError("Bybit public market data is unavailable.") from None
    if not isinstance(payload, dict) or payload.get("retCode") != 0:
        raise BybitMarketDataError("Bybit returned an unsuccessful market-data response.")
    return payload.get("result", {})


def fetch_ticker_price(symbol):
    if symbol not in ALLOWED_SYMBOLS:
        raise BybitMarketDataError("Symbol is not enabled for this paper strategy.")
    result = _get("/v5/market/tickers", {"category": "linear", "symbol": symbol})
    rows = result.get("list", [])
    if not rows or rows[0].get("symbol") != symbol:
        raise BybitMarketDataError("Bybit did not return the requested linear ticker.")
    price = float(rows[0]["lastPrice"])
    if not 0 < price < float("inf"):
        raise BybitMarketDataError("Bybit returned an invalid ticker price.")
    return price


def fetch_closed_candles(symbol, interval="5", limit=80, now_ms=None):
    if symbol not in ALLOWED_SYMBOLS:
        raise BybitMarketDataError("Symbol is not enabled for this paper strategy.")
    result = _get("/v5/market/kline", {
        "category": "linear", "symbol": symbol, "interval": interval, "limit": limit
    })
    rows = result.get("list", [])
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    duration_ms = int(interval) * 60_000
    candles = []
    # Bybit returns newest-first; discard the currently forming candle and restore chronology.
    for row in rows:
        if len(row) < 6:
            continue
        start_ms = int(row[0])
        if start_ms + duration_ms > now_ms:
            continue
        candles.append({
            "high": float(row[2]), "low": float(row[3]),
            "close": float(row[4]), "volume": float(row[5]),
            "close_time": start_ms + duration_ms,
        })
    candles.sort(key=lambda candle: candle["close_time"])
    if not candles:
        raise BybitMarketDataError("Bybit returned no completed candles.")
    return candles

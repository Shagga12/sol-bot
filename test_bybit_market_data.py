import unittest
from unittest.mock import patch
import bybit_market_data as m


class BybitMarketDataTests(unittest.TestCase):
    def test_ticker_uses_linear_last_price(self):
        with patch.object(m, "_get", return_value={"list": [
            {"symbol": "SOLUSDT", "lastPrice": "150.25"}
        ]}) as get:
            self.assertEqual(m.fetch_ticker_price("SOLUSDT"), 150.25)
            get.assert_called_once_with("/v5/market/tickers",
                {"category": "linear", "symbol": "SOLUSDT"})

    def test_kline_discards_open_candle_and_sorts_oldest_first(self):
        now = 1_000_000
        rows = [
            [str(now - 300_000), "1", "3", "1", "2", "10", "20"],
            [str(now - 600_000), "1", "2", "1", "1.5", "9", "18"],
            [str(now), "2", "4", "2", "3", "11", "22"],
        ]
        with patch.object(m, "_get", return_value={"list": rows}):
            candles = m.fetch_closed_candles("SOLUSDT", now_ms=now)
        self.assertEqual([c["close"] for c in candles], [1.5, 2.0])

    def test_rejects_unknown_symbol(self):
        with self.assertRaises(m.BybitMarketDataError):
            m.fetch_ticker_price("BSBUSDT")

    def test_failed_bybit_response_is_rejected(self):
        with patch.object(m, "_get", return_value={"list": []}):
            with self.assertRaises(m.BybitMarketDataError):
                m.fetch_ticker_price("SOLUSDT")


if __name__ == "__main__":
    unittest.main()

import unittest
from bybit_strategy import evaluate_bybit_futures_signal
from test_cc_strategy import candles_for_trend


class BybitFuturesStrategyTests(unittest.TestCase):
    def test_completed_candle_uptrend_generates_long(self):
        self.assertEqual(evaluate_bybit_futures_signal(candles_for_trend(1))["direction"], 1)

    def test_completed_candle_downtrend_generates_short(self):
        self.assertEqual(evaluate_bybit_futures_signal(candles_for_trend(-1))["direction"], -1)

    def test_flat_market_does_not_enter(self):
        flat = [{"high":100.2,"low":99.8,"close":100.0,"volume":100.0}
                for _ in range(80)]
        self.assertEqual(evaluate_bybit_futures_signal(flat)["direction"], 0)


if __name__ == "__main__":
    unittest.main()

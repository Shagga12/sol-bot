import unittest

from cc_strategy import evaluate_closed_candles


def candles_for_trend(direction=1, count=80):
    rows = []
    price = 100.0
    for i in range(count):
        step = ((0.18 if direction == 1 else -0.18)
                if i % 5 in (0, 1, 2)
                else (-0.12 if direction == 1 else 0.12))
        price += step
        rows.append({
            "high": price + 0.22,
            "low": price - 0.22,
            "close": price,
            "volume": 100.0 if i < count - 1 else 125.0,
        })
    return rows


class ClosedCandleStrategyTests(unittest.TestCase):
    def test_requires_warmup(self):
        result = evaluate_closed_candles(candles_for_trend(count=40))
        self.assertEqual(result["reason"], "warming_up")

    def test_invalid_candle_is_rejected(self):
        rows = candles_for_trend()
        rows[-1]["close"] = float("nan")
        self.assertEqual(evaluate_closed_candles(rows)["reason"], "invalid_candle")

    def test_no_volume_confirmation_means_no_entry(self):
        rows = candles_for_trend()
        rows[-1]["volume"] = 100.0
        self.assertEqual(evaluate_closed_candles(rows)["reason"], "volume_filter")

    def test_flattening_trend_does_not_trigger_entry(self):
        rows = candles_for_trend(1)
        flat_close = rows[-13]["close"]
        for row in rows[-12:]:
            row.update(high=flat_close + 0.22, low=flat_close - 0.22,
                       close=flat_close, volume=100.0)
        rows[-1]["volume"] = 125.0
        self.assertEqual(evaluate_closed_candles(rows)["direction"], 0)

    def test_flat_market_does_not_trigger_entry(self):
        rows = [{"high": 100.2, "low": 99.8, "close": 100.0,
                 "volume": 100.0} for _ in range(80)]
        self.assertEqual(evaluate_closed_candles(rows)["direction"], 0)

    def test_long_and_short_trends_get_matching_signals(self):
        self.assertEqual(evaluate_closed_candles(candles_for_trend(1))["direction"], 1)
        self.assertEqual(evaluate_closed_candles(candles_for_trend(-1))["direction"], -1)


if __name__ == "__main__":
    unittest.main()

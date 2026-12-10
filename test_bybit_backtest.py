import unittest
from backtest_bybit import backtest, net_pnl, check_exit


class BybitBacktestTests(unittest.TestCase):
    def test_costs_are_deducted_from_long_and_short_results(self):
        long_net, long_gross, long_costs = net_pnl(1, 100.0, 101.0, 30.0)
        short_net, short_gross, short_costs = net_pnl(-1, 100.0, 99.0, 30.0)
        self.assertAlmostEqual(long_gross, 0.30)
        self.assertAlmostEqual(short_gross, 0.30)
        self.assertGreater(long_costs, 0)
        self.assertGreater(short_costs, 0)
        self.assertLess(long_net, long_gross)
        self.assertLess(short_net, short_gross)

    def test_flat_market_does_not_create_trades(self):
        candles = []
        for i in range(100):
            start = i * 300_000
            candles.append({"start": start, "close_time": start + 300_000,
                            "open": 100.0, "high": 100.2, "low": 99.8,
                            "close": 100.0, "volume": 100.0})
        result = backtest(candles, leverage=3)
        self.assertEqual(result["closed_trades"], 0)
        self.assertEqual(result["net_pnl_usdt"], 0)

    def test_trailing_stop_cannot_activate_and_trigger_on_same_ohlc_bar(self):
        position = {"direction": 1, "entry": 100.0, "peak": 0.0}
        candle = {"high": 102.0, "low": 100.4}
        exit_price, reason, peak = check_exit(position, candle)
        self.assertIsNone(exit_price)
        self.assertIsNone(reason)
        self.assertAlmostEqual(peak, 0.02)
        next_candle = {"high": 102.1, "low": 101.4}
        exit_price, reason, _ = check_exit({**position, "peak": peak}, next_candle)
        self.assertEqual(reason, "trailing_stop")
        self.assertAlmostEqual(exit_price, 101.5)

    def test_long_and_short_stop_and_target_levels(self):
        long_stop = check_exit({"direction": 1, "entry": 100.0, "peak": 0.0},
                               {"high": 100.5, "low": 98.9})
        short_stop = check_exit({"direction": -1, "entry": 100.0, "peak": 0.0},
                                {"high": 101.1, "low": 99.5})
        long_target = check_exit({"direction": 1, "entry": 100.0, "peak": 0.0},
                                 {"high": 104.1, "low": 100.0})
        short_target = check_exit({"direction": -1, "entry": 100.0, "peak": 0.0},
                                  {"high": 100.0, "low": 95.9})
        self.assertEqual((long_stop[0], long_stop[1]), (99.0, "stop_loss"))
        self.assertEqual((short_stop[0], short_stop[1]), (101.0, "stop_loss"))
        self.assertEqual((long_target[0], long_target[1]), (104.0, "take_profit"))
        self.assertEqual((short_target[0], short_target[1]), (96.0, "take_profit"))

    def test_leverage_scales_position_notional(self):
        candles = [{"start": i * 300_000, "close_time": (i + 1) * 300_000,
                    "open": 100.0, "high": 100.2, "low": 99.8,
                    "close": 100.0, "volume": 100.0} for i in range(100)]
        self.assertEqual(backtest(candles, 3)["notional_usdt"], 30.0)
        self.assertEqual(backtest(candles, 5)["notional_usdt"], 50.0)


if __name__ == "__main__":
    unittest.main()

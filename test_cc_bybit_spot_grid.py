import unittest
from cc_bybit_spot_grid import DEFAULT_CONFIG, SpotGridConfig


class BybitSpotGridConfigTests(unittest.TestCase):
    def test_price_levels(self):
        self.assertEqual(DEFAULT_CONFIG.levels,
                         (62000.0, 63200.0, 64400.0, 65600.0, 66800.0, 68000.0))

    def test_spacing_and_grid_count(self):
        self.assertEqual(DEFAULT_CONFIG.spacing, 1200.0)
        self.assertEqual(len(DEFAULT_CONFIG.levels) - 1, 5)

    def test_risk_bounds(self):
        self.assertEqual(DEFAULT_CONFIG.stop_loss, 61000.0)
        self.assertEqual(DEFAULT_CONFIG.take_profit, 68100.0)
        DEFAULT_CONFIG.validate()

    def test_cost_adjusted_grid_return_is_positive_but_below_two_percent(self):
        self.assertGreater(DEFAULT_CONFIG.estimated_net_grid_return_pct, 0)
        self.assertLess(DEFAULT_CONFIG.estimated_net_grid_return_pct, 2)

    def test_invalid_symbol_or_risk_order_is_rejected(self):
        with self.assertRaises(ValueError):
            SpotGridConfig(symbol="ETHUSDT").validate()
        with self.assertRaises(ValueError):
            SpotGridConfig(stop_loss=63000).validate()


if __name__ == "__main__":
    unittest.main()

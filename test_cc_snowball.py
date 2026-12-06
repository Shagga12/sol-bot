import unittest

from cc_snowball import (
    apply_snowball_add,
    net_unrealized_profit,
    plan_snowball_add,
)


class SnowballPaperTests(unittest.TestCase):
    def setUp(self):
        self.long = {
            "entry": 100.0, "anchor_price": 100.0, "direction": 1,
            "notional": 100.0, "initial_notional": 100.0,
            "snowball_adds": 0,
        }
        self.short = {
            "entry": 100.0, "anchor_price": 100.0, "direction": -1,
            "notional": 100.0, "initial_notional": 100.0,
            "snowball_adds": 0,
        }

    def test_net_profit_deducts_fees_and_slippage(self):
        self.assertLess(net_unrealized_profit(self.long, 101.0), 1.0)
        self.assertLess(net_unrealized_profit(self.short, 99.0), 1.0)

    def test_long_add_is_funded_only_after_first_profit_trigger(self):
        self.assertIsNone(plan_snowball_add(self.long, 100.9, 3))
        proposal = plan_snowball_add(self.long, 101.0, 3)
        self.assertIsNotNone(proposal)
        self.assertGreater(proposal["add_notional"], 0)
        self.assertLessEqual(proposal["add_notional"], 25.0)

    def test_short_add_uses_favorable_downward_move(self):
        self.assertIsNone(plan_snowball_add(self.short, 101.0, 3))
        proposal = plan_snowball_add(self.short, 99.0, 3)
        self.assertIsNotNone(proposal)
        self.assertGreater(proposal["add_notional"], 0)

    def test_no_add_when_net_open_pnl_is_not_positive(self):
        self.assertIsNone(plan_snowball_add(self.long, 100.5, 3))
        self.assertIsNone(plan_snowball_add(self.short, 99.5, 3))

    def test_add_size_is_bounded_by_profit_and_exposure(self):
        proposal = plan_snowball_add(self.long, 102.0, 20)
        self.assertIsNotNone(proposal)
        self.assertLessEqual(proposal["add_notional"], 25.0)
        nearly_full = dict(self.long, notional=149.0)
        proposal = plan_snowball_add(nearly_full, 102.0, 20)
        self.assertIsNotNone(proposal)
        self.assertLessEqual(proposal["add_notional"], 1.0)

    def test_add_updates_weighted_average_and_exposure(self):
        proposal = {"add_notional": 10.0, "trigger_level": 0.01}
        updated = apply_snowball_add(self.long, 101.0, proposal)
        expected = (100.0 * 100.0 + (10.0 / 101.0) * 101.0) / (100.0 + 10.0 / 101.0)
        self.assertAlmostEqual(updated["entry"], expected)
        self.assertAlmostEqual(updated["notional"], 110.0)
        self.assertEqual(updated["snowball_adds"], 1)
        self.assertEqual(self.long["notional"], 100.0)

    def test_second_add_uses_next_anchor_level_and_only_two_adds_allowed(self):
        first = plan_snowball_add(self.long, 101.0, 3)
        updated = apply_snowball_add(self.long, 101.0, first)
        self.assertIsNone(plan_snowball_add(updated, 101.9, 3))
        second = plan_snowball_add(updated, 102.0, 3)
        self.assertIsNotNone(second)
        updated = apply_snowball_add(updated, 102.0, second)
        self.assertIsNone(plan_snowball_add(updated, 103.0, 3))

    def test_invalid_direction_and_leverage_are_rejected(self):
        with self.assertRaises(ValueError):
            plan_snowball_add(dict(self.long, direction=0), 102.0, 3)
        with self.assertRaises(ValueError):
            plan_snowball_add(self.long, 102.0, 21)


if __name__ == "__main__":
    unittest.main()

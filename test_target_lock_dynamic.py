import sys
import unittest

sys.path.insert(0, ".")

from dynamic_targets import calculate_dynamic_levels
from paper_trading import _advance_target_lock


class TargetLockRegressionTests(unittest.TestCase):
    def test_t1_locks_and_does_not_move_back(self):
        p = {
            "entry_price": 145.0, "direction": "BUY",
            "stop_loss": 118.0,
            "target_price_1": 168.0, "target_price_2": 194.0, "target_price_3": 226.0,
            "highest_target_reached": 0, "locked_target_level": None,
            "target_lock_active": False, "target_lock_history": [],
        }
        p, changed = _advance_target_lock("TEST", p, 168.0)
        self.assertTrue(changed)
        self.assertEqual(p["locked_target_level"], 168.0)
        p, changed = _advance_target_lock("TEST", p, 171.0)
        self.assertFalse(changed)
        self.assertEqual(p["locked_target_level"], 168.0)
        p, changed = _advance_target_lock("TEST", p, 165.0)
        self.assertFalse(changed)
        self.assertEqual(p["locked_target_level"], 168.0)

    def test_t2_replaces_t1_and_t3_marks_final_target(self):
        p = {
            "entry_price": 145.0, "direction": "BUY",
            "stop_loss": 118.0,
            "target_price_1": 168.0, "target_price_2": 194.0, "target_price_3": 226.0,
            "highest_target_reached": 0, "locked_target_level": None,
            "target_lock_active": False, "target_lock_history": [],
        }
        p, _ = _advance_target_lock("TEST", p, 168.0)
        p, _ = _advance_target_lock("TEST", p, 194.0)
        self.assertEqual(p["locked_target_level"], 194.0)
        self.assertEqual(p["highest_target_reached"], 2)
        p, _ = _advance_target_lock("TEST", p, 226.0)
        self.assertEqual(p["locked_target_level"], 226.0)
        self.assertEqual(p["highest_target_reached"], 3)
        self.assertFalse(p["manual_exit_only"])

    def test_dynamic_levels_are_not_fixed_offsets(self):
        a = calculate_dynamic_levels(
            145, "BUY",
            indicators={"atr14": 60},
            option_data={"delta": 0.55, "iv": 15, "option_type": "CALL"},
            option_chain={"spot_price": 24200, "strikes": [
                {"strike": 24300, "call": {"oi": 100000}, "put": {"oi": 50000}},
            ]},
            candles=[{"high": 24280, "low": 24180}] * 20,
        )
        b = calculate_dynamic_levels(
            145, "BUY",
            indicators={"atr14": 120},
            option_data={"delta": 0.80, "iv": 35, "option_type": "CALL"},
            option_chain={"spot_price": 24200, "strikes": [
                {"strike": 24600, "call": {"oi": 300000}, "put": {"oi": 50000}},
            ]},
            candles=[{"high": 24650, "low": 24100}] * 20,
        )
        self.assertLess(a["target_price_1"], a["target_price_2"])
        self.assertLess(a["target_price_2"], a["target_price_3"])
        self.assertNotEqual(
            (a["stop_loss"], a["target_price_1"], a["target_price_2"], a["target_price_3"]),
            (b["stop_loss"], b["target_price_1"], b["target_price_2"], b["target_price_3"]),
        )


if __name__ == "__main__":
    unittest.main()

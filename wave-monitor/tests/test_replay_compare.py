import unittest

from tools.replay_compare import _apply_sets, _coerce, _parse_pairs


class ReplayCompareTests(unittest.TestCase):
    def test_coerce_types(self):
        self.assertIs(_coerce("false"), False)
        self.assertIs(_coerce("true"), True)
        self.assertEqual(_coerce("6"), 6)
        self.assertEqual(_coerce("6.5"), 6.5)
        self.assertEqual(_coerce("abc"), "abc")

    def test_apply_sets_deep_copies_without_mutating_original(self):
        cfg = {"trade": {"risk": {"r2_enabled": True, "stop_loss_pct": 6.0}}}
        out = {"trade": {"risk": dict(cfg["trade"]["risk"])}}
        _apply_sets(out, {"trade.risk.r2_enabled": False,
                          "trade.risk.stop_loss_pct": 9.0})
        self.assertIs(out["trade"]["risk"]["r2_enabled"], False)
        self.assertEqual(out["trade"]["risk"]["stop_loss_pct"], 9.0)
        self.assertIs(cfg["trade"]["risk"]["r2_enabled"], True)
        self.assertEqual(cfg["trade"]["risk"]["stop_loss_pct"], 6.0)

    def test_parse_pairs(self):
        parsed = _parse_pairs(["trade.risk.r2_enabled=false", "a.b=3"])
        self.assertEqual(parsed, {"trade.risk.r2_enabled": "false", "a.b": "3"})


if __name__ == "__main__":
    unittest.main()

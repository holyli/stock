"""配置重组单测：buy_filter/sell_rules/backfill 新结构下各读取点取到同值。

回归目标：配置从 indicator / trade.risk 物理挪到顶层后，不能让任何读取点
静默取默认值，导致回测口径与实盘分叉。用新旧两份等价 cfg 对照取值。
"""

from __future__ import annotations

import copy
import unittest

from domains.risk_exit.sell_rules import SellConfig

SYMBOL = {"code": "601318", "name": "中国平安", "period": "m60", "mode": "trade"}


def _cfg_new() -> dict:
    return {
        "buy_filter": {
            "rho": 0.99, "rho_sell": 1.01, "signal_mode": "state",
            "rho_by_period": {"m60": 0.98, "daily": 1.0},
            "rho_sell_by_period": {"m60": 1.02, "daily": 1.01},
            "signal_mode_by_period": {"m60": "ma7", "daily": "ma7"},
            "hold_rule": {"require_bullish_candle": True,
                          "turnover_threshold_60m": 0.2, "turnover_threshold_daily": 0.6},
            "kdj_d_max": 30, "buy_close_pos_min": 0.7, "turnover_rel_min": 1.2,
        },
        "sell_rules": {"stop_loss_pct": 7.0, "r2_enabled": True,
                       "preclose_stop_pct": 5.0, "preclose_minutes": 25,
                       "preclose_cn": ["14:00", "15:00"], "time_exit_days": 6,
                       "time_exit_min_profit_pct": 4.0, "trail_drawdown_pct": 9.0,
                       "ma7_confirm": False,
                       "ma7_mode_by_period": {"m60": "confirm", "daily": "immediate"}},
        "backfill": {"m60_buy": False, "m60_sell": True, "daily_buy": True,
                     "daily_sell": True, "bypass_window": True},
        "symbols": [SYMBOL],
    }


def _cfg_old() -> dict:
    """等价的旧结构：indicator + trade.risk（兼容回退测试）。"""
    c = copy.deepcopy(_cfg_new())
    c["indicator"] = c.pop("buy_filter")
    c["trade"] = {"risk": c.pop("sell_rules")}
    return c


class ConfigLayoutTests(unittest.TestCase):
    def test_sell_config_new_and_old_equal(self):
        new = SellConfig.from_config(_cfg_new())
        old = SellConfig.from_config(_cfg_old())
        for f in ("stop_loss_pct", "preclose_stop_pct", "preclose_minutes",
                  "time_exit_days", "time_exit_min_profit_pct", "trail_drawdown_pct",
                  "ma7_confirm"):
            self.assertEqual(getattr(new, f), getattr(old, f), f)
        self.assertEqual(new.ma7_mode_by_period, old.ma7_mode_by_period)
        self.assertEqual(new.preclose_cn, old.preclose_cn)

    def test_sell_config_reads_new_values_not_defaults(self):
        c = SellConfig.from_config(_cfg_new())
        self.assertEqual(c.stop_loss_pct, 7.0)
        self.assertEqual(c.time_exit_days, 6)
        self.assertEqual(c.trail_drawdown_pct, 9.0)
        self.assertFalse(c.ma7_confirm)

    def test_backfill_keys_present(self):
        bf = _cfg_new()["backfill"]
        self.assertEqual(set(bf), {"m60_buy", "m60_sell", "daily_buy",
                                   "daily_sell", "bypass_window"})
        self.assertFalse(bf["m60_buy"])
        self.assertTrue(bf["daily_sell"])

    def test_symbols_have_mode(self):
        c = _cfg_new()
        self.assertEqual(c["symbols"][0]["mode"], "trade")

    def test_main_helpers_read_new_structure(self):
        import main
        cfg = _cfg_new()
        self.assertEqual(main.rho_for(cfg, "m60"), 0.98)
        self.assertEqual(main.rho_for(cfg, "daily"), 1.0)
        self.assertEqual(main.rho_sell_for(cfg, "m60"), 1.02)
        self.assertEqual(main.signal_mode_for(cfg, "m60"), "ma7")
        self.assertEqual(main.hold_threshold(cfg, "m60"), 0.2)
        self.assertEqual(main.hold_threshold(cfg, "daily"), 0.6)

    def test_main_helpers_read_old_structure(self):
        import main
        cfg = _cfg_old()
        self.assertEqual(main.rho_for(cfg, "m60"), 0.98)
        self.assertEqual(main.signal_mode_for(cfg, "daily"), "ma7")
        self.assertEqual(main.hold_threshold(cfg, "m60"), 0.2)

    def test_backfill_defaults_match_legacy_hardcode(self):
        """无 backfill 段时（旧配置/夹具），补单默认须与改前硬编码一致。"""
        import main
        self.assertEqual(main.BACKFILL_DEFAULTS, {
            "m60_buy": False, "m60_sell": True,
            "daily_buy": True, "daily_sell": True})

    def test_real_config_new_structure(self):
        from pathlib import Path
        import yaml
        root = Path(__file__).resolve().parents[1]
        for name in ("config.yaml", "config.example.yaml"):
            cfg = yaml.safe_load((root / name).read_text(encoding="utf-8"))
            self.assertIn("buy_filter", cfg)
            self.assertIn("sell_rules", cfg)
            self.assertIn("backfill", cfg)
            self.assertNotIn("indicator", cfg)
            self.assertNotIn("risk", cfg.get("trade", {}))
            self.assertTrue(all("mode" in s for s in cfg["symbols"]))


if __name__ == "__main__":
    unittest.main()

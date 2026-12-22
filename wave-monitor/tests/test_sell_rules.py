"""卖出规则集中层（sell_rules.py）单测。

2026-12-06 步骤 2 纯重构的「内联旧公式逐位对照」用例保留；
同日落地四条退出规则，新增 R1/R3/R4、优先级、收盘前窗口、
交易日计数与老账本兼容用例。旧 6%/4% 的预期变化见类注释。
"""

import unittest
from datetime import date

import pandas as pd

from domains.risk_exit.api import  (RiskContext, SellConfig, SellDecision, evaluate_risk,
                        signal_sell_mask, trading_days_since)


class SignalSellMaskTests(unittest.TestCase):
    """三种 signal_mode 的卖点公式与搬移前一致（本次未改信号层）。"""

    def setUp(self):
        self.out = pd.DataFrame({
            "cross_down": [False, True, True, False, True, False],
        })
        self.ok = pd.Series([True, False, True, True, False, True])

    def test_ma7_equals_cross_down_and_turnover_gate(self):
        got = signal_sell_mask(self.out, mode="ma7", turnover_ok_sell=self.ok)
        expected = self.out["cross_down"] & self.ok       # 旧 indicator.py:290
        pd.testing.assert_series_equal(got, expected, check_names=False)

    def test_cross_equals_raw_cross_down(self):
        got = signal_sell_mask(self.out, mode="cross",
                               turnover_ok_sell=pd.Series([False] * 6))
        expected = self.out["cross_down"]                 # 旧 indicator.py:306
        pd.testing.assert_series_equal(got, expected, check_names=False)

    def test_state_equals_hold_exit(self):
        hold = pd.Series([True, True, False, False, True, False])
        got = signal_sell_mask(self.out, mode="state",
                               turnover_ok_sell=self.ok, hold=hold)
        expected = ~hold & hold.shift(1, fill_value=False)   # 旧 indicator.py:302
        pd.testing.assert_series_equal(got, expected, check_names=False)

    def test_state_requires_hold_series(self):
        with self.assertRaises(ValueError):
            signal_sell_mask(self.out, mode="state", turnover_ok_sell=self.ok)

    def test_unknown_mode_falls_back_to_cross(self):
        got = signal_sell_mask(self.out, mode="other", turnover_ok_sell=self.ok)
        pd.testing.assert_series_equal(got, self.out["cross_down"],
                                       check_names=False)


class RiskDecisionTests(unittest.TestCase):
    """R2 / R1 与搬移前判定一致；R1 现按用户规则仅在港股生效。"""

    def setUp(self):
        self.cfg = SellConfig()                 # 6% / 4% / 5日 / 8%

    @staticmethod
    def _ctx(**kw):
        base = dict(symbol="hk00700", live=100.0, cost_price=100.0,
                    qty=100, available=100, scan_signal=None,
                    is_preclose=False, buy_price_today=None, buy_qty_today=0,
                    market="hk")
        base.update(kw)
        return RiskContext(**base)

    def test_stop_loss_at_six_pct_boundary(self):
        d = evaluate_risk(self._ctx(live=94.0), self.cfg)   # 恰好 -6.00%
        self.assertIsInstance(d, SellDecision)
        self.assertEqual(d.source, "stop")       # 旧值 "risk"，四条落地后细分来源
        self.assertEqual(d.qty, 100)
        self.assertEqual(d.reason, "浮亏 -6.00% 触发止损（阈值 6%，本轮无买点）")

    def test_no_trigger_above_threshold(self):
        self.assertIsNone(evaluate_risk(self._ctx(live=97.0), self.cfg))

    def test_buy_signal_suppresses_stop_loss(self):
        self.assertIsNone(evaluate_risk(
            self._ctx(live=93.0, scan_signal="BUY"), self.cfg))

    def test_preclose_four_pct_with_t1_note(self):
        """R1：收盘前持仓亏损 5%（vs 成本 100）、可卖 100 → 触发，T+1 部分说明。"""
        d = evaluate_risk(self._ctx(live=95.0, qty=200, available=100,
                                    is_preclose=True), self.cfg)
        self.assertEqual(d.source, "preclose")
        self.assertEqual(
            d.reason,
            "收盘前持仓亏损 -5.00%（阈值 4%）→ 卖出可卖 100 股"
            "，其余 100 股受 T+1 限制暂不可卖")
        self.assertEqual(d.qty, 100)

    def test_preclose_without_t1_frozen_has_no_note(self):
        d = evaluate_risk(self._ctx(live=95.0, is_preclose=True), self.cfg)
        self.assertNotIn("T+1", d.reason)
        self.assertIn("卖出可卖 100 股", d.reason)

    def test_preclose_needs_window(self):
        self.assertIsNone(evaluate_risk(
            self._ctx(live=95.0, is_preclose=False), self.cfg))

    def test_preclose_triggers_for_a_share_too(self):
        """用户 2026-12-06 追加：R1 覆盖所有股票（含 A 股），基准为持仓成本。"""
        d = evaluate_risk(self._ctx(symbol="300750", market="cn", live=95.0,
                                    is_preclose=True), self.cfg)
        self.assertEqual(d.source, "preclose")
        self.assertIn("收盘前持仓亏损", d.reason)

    def test_preclose_not_trigger_without_loss(self):
        """持仓浮盈时收盘前不触发 R1。"""
        self.assertIsNone(evaluate_risk(
            self._ctx(live=103.0, is_preclose=True), self.cfg))

    def test_available_zero_prevents_order(self):
        self.assertIsNone(evaluate_risk(self._ctx(live=93.0, available=0), self.cfg))

    def test_invalid_position_returns_none(self):
        for kw in ({"live": 0}, {"cost_price": 0}, {"qty": 0}):
            self.assertIsNone(evaluate_risk(self._ctx(**kw), self.cfg))

    def test_stop_loss_takes_priority_over_preclose(self):
        d = evaluate_risk(self._ctx(live=90.0, is_preclose=True), self.cfg)
        self.assertTrue(d.reason.startswith("浮亏"))

    def test_custom_thresholds_from_config(self):
        cfg = SellConfig.from_config({"trade": {"risk": {
            "stop_loss_pct": 3.0, "preclose_stop_pct": 2.0}}})
        d = evaluate_risk(self._ctx(live=96.0), cfg)
        self.assertEqual(d.reason, "浮亏 -4.00% 触发止损（阈值 3%，本轮无买点）")


class ExitRulesDecisionTests(unittest.TestCase):
    """R3 时间退出 / R4 高点回撤，以及四条规则的优先级。"""

    def setUp(self):
        self.cfg = SellConfig()      # 5 日 / 3% / 8%

    @staticmethod
    def _ctx(**kw):
        base = dict(symbol="300750", live=100.0, cost_price=100.0,
                    qty=100, available=100, scan_signal=None,
                    is_preclose=False, buy_price_today=None, buy_qty_today=0,
                    market="cn", buy_date="2026-11-20", peak_price=100.0,
                    held_trading_days=5)
        base.update(kw)
        return RiskContext(**base)

    def test_r3_triggers_at_five_days_with_small_profit(self):
        d = evaluate_risk(self._ctx(live=101.0, peak_price=101.0), self.cfg)
        self.assertEqual(d.source, "time_exit")
        self.assertIn("5 个交易日收益 1.00%", d.reason)

    def test_r3_triggers_when_at_a_loss(self):
        d = evaluate_risk(self._ctx(live=98.0, peak_price=100.0), self.cfg)
        self.assertEqual(d.source, "time_exit")   # 新版含全部亏损，不限于微利

    def test_r3_not_trigger_when_profit_ge_three_pct(self):
        self.assertIsNone(evaluate_risk(
            self._ctx(live=103.5, peak_price=103.5), self.cfg))

    def test_r3_not_trigger_before_five_days(self):
        self.assertIsNone(evaluate_risk(self._ctx(held_trading_days=4), self.cfg))

    def test_r4_triggers_at_eight_pct_drawdown(self):
        # 成本 80、峰值 100、现价 92：无 R2 浮亏、回撤恰好 -8%
        d = evaluate_risk(self._ctx(cost_price=80.0, live=92.0,
                                    peak_price=100.0), self.cfg)
        self.assertEqual(d.source, "trail")
        self.assertIn("回撤 -8.00%", d.reason)

    def test_r4_not_trigger_at_seven_pct(self):
        self.assertIsNone(evaluate_risk(
            self._ctx(cost_price=80.0, live=93.0, peak_price=100.0), self.cfg))

    def test_r3_r4_need_buy_date_and_peak(self):
        """缺 buy_date → R3/R4 都不触发；缺 peak_price → 只挡 R4，R3 不依赖峰值。"""
        self.assertIsNone(evaluate_risk(
            self._ctx(buy_date=None, live=101.0), self.cfg))
        d = evaluate_risk(self._ctx(peak_price=0.0, live=101.0), self.cfg)
        self.assertEqual(d.source, "time_exit")
        cfg = SellConfig.from_config({"trade": {"risk": {"time_exit_days": 0}}})
        self.assertIsNone(evaluate_risk(
            self._ctx(peak_price=0.0, live=101.0), cfg))

    def test_priority_r4_over_r2(self):
        """优先级重排（2026-12-06）：R4 高点回撤提到最高，R4 命中则优先于 R2。"""
        d = evaluate_risk(self._ctx(cost_price=100.0, live=90.0,
                                    is_preclose=True, buy_price_today=100.0,
                                    buy_qty_today=100, peak_price=120.0,
                                    market="hk"), self.cfg)
        self.assertEqual(d.source, "trail")   # R4 高点回撤优先于 R2 止损

    def test_priority_r4_over_r1(self):
        # 成本 100、现价 95：R4(峰值105，回撤-9.5%) 优先于 R1(收盘前亏损-5%)。
        d = evaluate_risk(self._ctx(cost_price=100.0, live=95.0, market="hk",
                                    is_preclose=True, peak_price=105.0), self.cfg)
        self.assertEqual(d.source, "trail")   # R4 优先于 R1
        # 关掉 R4（无买点日/无峰值）后应为 R1（held=0 避开 R3）
        d2 = evaluate_risk(self._ctx(cost_price=100.0, live=95.0, market="hk",
                                     is_preclose=True, peak_price=0.0,
                                     held_trading_days=0), self.cfg)
        self.assertEqual(d2.source, "preclose")

    def test_r3_below_r4(self):
        d = evaluate_risk(self._ctx(cost_price=95.0, live=97.0,
                                    peak_price=100.0), self.cfg)  # 收益 2.11%、回撤 -3%
        self.assertEqual(d.source, "time_exit")

    def test_zero_days_disables_r3(self):
        cfg = SellConfig.from_config({"trade": {"risk": {"time_exit_days": 0}}})
        self.assertIsNone(evaluate_risk(self._ctx(), cfg))

    def test_priority_ma7_confirm_highest(self):
        """MA7 确认一根为最高优先级（2026-12-22）：R4 同时命中时 MA7 先触发。"""
        d = evaluate_risk(self._ctx(cost_price=100.0, live=92.0,
                                    peak_price=105.0,   # 回撤 -12.4% → R4 也会触发
                                    ma7_pending=True, ma7_current=95.0), self.cfg)
        self.assertEqual(d.source, "ma7_confirm")   # MA7 优先于 R4

    def test_ma7_confirm_triggers_when_no_higher_rule(self):
        """上根下穿 + 本轮 close < MA7 → MA7 确认一根触发。"""
        # held=0 避开 R3；收益 +1.05% 不触发 R2；无峰值不触发 R4
        d = evaluate_risk(self._ctx(cost_price=95.0, live=96.0,
                                    peak_price=0.0, held_trading_days=0,
                                    ma7_pending=True, ma7_current=97.0), self.cfg)
        self.assertEqual(d.source, "ma7_confirm")

    def test_ma7_confirm_cancelled_when_close_above_ma7(self):
        """次根收复 MA7 → MA7 确认信号取消，返回 None。"""
        # held=0 避开 R3；收益 +3.16% 不触发 R3/R2
        d = evaluate_risk(self._ctx(cost_price=95.0, live=98.0,   # close > MA7
                                    peak_price=0.0, held_trading_days=0,
                                    ma7_pending=True, ma7_current=97.0), self.cfg)
        self.assertIsNone(d)

    def test_ma7_confirm_disabled_when_flag_false(self):
        cfg = SellConfig.from_config({"trade": {"risk": {"ma7_confirm": False}}})
        d = evaluate_risk(self._ctx(cost_price=95.0, live=96.0,
                                    peak_price=0.0, held_trading_days=0,
                                    ma7_pending=True, ma7_current=97.0), cfg)
        self.assertIsNone(d)

    def test_ma7_confirm_no_trigger_without_pending(self):
        """上根未下穿 → MA7 确认一根不触发。"""
        d = evaluate_risk(self._ctx(cost_price=95.0, live=96.0,
                                    peak_price=0.0, held_trading_days=0,
                                    ma7_pending=False, ma7_current=97.0), self.cfg)
        self.assertIsNone(d)


class TradingDaysTests(unittest.TestCase):
    """买点日之后（不含）到今日（含）的交易日数；日历由回调注入。"""

    @staticmethod
    def _weekday(d: date) -> bool:
        return d.weekday() < 5

    def test_crosses_weekend(self):
        # 12-04 周五买入 → 12-11 周五，之间 5 个工作日
        self.assertEqual(trading_days_since("2026-12-04", "2026-12-11",
                                            self._weekday), 5)

    def test_excludes_buy_day_includes_today(self):
        self.assertEqual(trading_days_since("2026-12-07", "2026-12-08",
                                            self._weekday), 1)
        self.assertEqual(trading_days_since("2026-12-07", "2026-12-07",
                                            self._weekday), 0)

    def test_no_buy_date_or_invalid(self):
        self.assertEqual(trading_days_since(None, "2026-12-11", self._weekday), 0)
        self.assertEqual(trading_days_since("bad", "2026-12-11", self._weekday), 0)
        self.assertEqual(trading_days_since("2026-12-11", "bad", self._weekday), 0)

    def test_holiday_excluded(self):
        closed = lambda d: self._weekday(d) and d.isoformat() != "2026-12-08"
        self.assertEqual(trading_days_since("2026-12-04", "2026-12-11", closed), 4)


class SellConfigTests(unittest.TestCase):

    def test_defaults_when_config_missing(self):
        c = SellConfig.from_config({})
        self.assertEqual(c.stop_loss_pct, 6.0)
        self.assertEqual(c.preclose_stop_pct, 4.0)
        self.assertEqual(c.preclose_cn, ("14:30", "15:00"))
        self.assertEqual(c.preclose_hk, ("15:30", "16:00"))
        self.assertEqual((c.preclose_minutes, c.preclose_hk_only,
                          c.time_exit_days, c.time_exit_min_profit_pct,
                          c.trail_drawdown_pct), (30, False, 5, 3.0, 8.0))

    def test_reads_full_config(self):
        c = SellConfig.from_config({"trade": {"risk": {
            "stop_loss_pct": 8.0, "preclose_stop_pct": 5.0,
            "preclose_cn": ["14:40", "15:00"],
            "preclose_hk": ["15:40", "16:00"],
            "preclose_minutes": 20, "preclose_hk_only": False,
            "time_exit_days": 4, "time_exit_min_profit_pct": 2.5,
            "trail_drawdown_pct": 6.0}}})
        self.assertEqual((c.stop_loss_pct, c.preclose_stop_pct), (8.0, 5.0))
        self.assertEqual(c.preclose_cn, ("14:40", "15:00"))
        self.assertEqual(c.preclose_hk, ("15:40", "16:00"))
        self.assertEqual((c.preclose_minutes, c.preclose_hk_only,
                          c.time_exit_days, c.time_exit_min_profit_pct,
                          c.trail_drawdown_pct), (20, False, 4, 2.5, 6.0))

    def test_partial_config_keeps_other_defaults(self):
        c = SellConfig.from_config({"trade": {"risk": {"stop_loss_pct": 9.0}}})
        self.assertEqual(c.stop_loss_pct, 9.0)
        self.assertEqual(c.preclose_stop_pct, 4.0)
        self.assertEqual(c.preclose_cn, ("14:30", "15:00"))
        self.assertEqual(c.time_exit_days, 5)

    def test_preclose_window_from_minutes(self):
        c = SellConfig()
        self.assertEqual(c.preclose_window("hk"), ("15:30", "16:00"))
        self.assertEqual(c.preclose_window("cn"), ("14:30", "15:00"))

    def test_preclose_window_custom_minutes(self):
        c = SellConfig.from_config({"trade": {"risk": {"preclose_minutes": 15}}})
        self.assertEqual(c.preclose_window("hk"), ("15:45", "16:00"))

    def test_preclose_window_falls_back_to_explicit(self):
        c = SellConfig.from_config({"trade": {"risk": {
            "preclose_minutes": 0, "preclose_cn": ["14:50", "15:00"]}}})
        self.assertEqual(c.preclose_window("cn"), ("14:50", "15:00"))


class NewRiskRules20261222(unittest.TestCase):
    """2026-12-22 三项改动：R2 启用 / R4 单日跌幅 / MA7 最高优先级。"""

    def setUp(self):
        self.cfg = SellConfig()      # r2_enabled=True, daily_drop_pct=6.0

    @staticmethod
    def _ctx(**kw):
        base = dict(symbol="300750", live=100.0, cost_price=100.0,
                    qty=100, available=100, scan_signal=None,
                    is_preclose=False, buy_price_today=None, buy_qty_today=0,
                    market="cn", buy_date="2026-11-20", peak_price=100.0,
                    held_trading_days=2, prev_close=0.0)
        base.update(kw)
        return RiskContext(**base)

    # ---- R2 开关 ----
    def test_r2_enabled_by_default(self):
        self.assertTrue(self.cfg.r2_enabled)
        d = evaluate_risk(self._ctx(live=93.0, peak_price=0.0, buy_date=None),
                          self.cfg)
        self.assertEqual(d.source, "stop")

    def test_r2_can_still_be_disabled(self):
        cfg = SellConfig.from_config({"trade": {"risk": {"r2_enabled": False}}})
        self.assertIsNone(evaluate_risk(
            self._ctx(live=93.0, peak_price=0.0, buy_date=None), cfg))

    # ---- R4 单日跌幅 ----
    def test_r4_daily_drop_triggers(self):
        # 昨收 100、现价 93.5 → -6.5% ≥6%，无高点回撤（peak=93.5）
        d = evaluate_risk(self._ctx(live=93.5, prev_close=100.0,
                                    peak_price=93.5), self.cfg)
        self.assertEqual(d.source, "trail")
        self.assertIn("下跌 -6.50%", d.reason)

    def test_r4_daily_drop_not_at_five_pct(self):
        # 昨收 100、现价 95 → -5% 不触发；保证无其他规则命中
        self.assertIsNone(evaluate_risk(
            self._ctx(live=95.0, prev_close=100.0, peak_price=95.0,
                      held_trading_days=0), self.cfg))

    def test_r4_daily_drop_needs_prev_close(self):
        # 关掉 R2 才能隔离验证 R4：无昨收时 R4 单日跌幅分支不触发
        cfg = SellConfig.from_config({"trade": {"risk": {"r2_enabled": False}}})
        self.assertIsNone(evaluate_risk(
            self._ctx(live=93.0, prev_close=0.0, peak_price=93.0,
                      held_trading_days=0), cfg))

    def test_r4_daily_drop_needs_buy_date(self):
        cfg = SellConfig.from_config({"trade": {"risk": {"r2_enabled": False}}})
        self.assertIsNone(evaluate_risk(
            self._ctx(live=93.0, prev_close=100.0, buy_date=None,
                      peak_price=93.0, held_trading_days=0), cfg))

    def test_daily_drop_pct_configurable(self):
        cfg = SellConfig.from_config({"trade": {"risk": {"daily_drop_pct": 3.0,
                                                          "r2_enabled": False}}})
        d = evaluate_risk(self._ctx(live=96.0, prev_close=100.0,
                                    peak_price=96.0, held_trading_days=0), cfg)
        self.assertEqual(d.source, "trail")   # -4% ≥ 3%

    # ---- 优先级：MA7 > R4 > R2 ----
    def test_ma7_beats_daily_drop(self):
        d = evaluate_risk(self._ctx(live=93.0, prev_close=100.0,
                                    peak_price=93.0, ma7_pending=True,
                                    ma7_current=95.0), self.cfg)
        self.assertEqual(d.source, "ma7_confirm")

    def test_daily_drop_beats_r2(self):
        # 昨收 100、现价 93：R4 单日跌幅 -7% 与 R2 浮亏 -7% 同时命中，R4 优先
        d = evaluate_risk(self._ctx(live=93.0, prev_close=100.0,
                                    peak_price=93.0, buy_date=None), self.cfg)
        # buy_date=None 时 R4 不触发，需带 buy_date
        self.assertEqual(d.source, "stop")
        d2 = evaluate_risk(self._ctx(live=93.0, prev_close=100.0,
                                     peak_price=93.0), self.cfg)
        self.assertEqual(d2.source, "trail")

    # ---- 看板来源标签 ----
    def test_risk_source_labels(self):
        from domains.dashboard.scan_log import _risk_label
        self.assertEqual(_risk_label("stop"), "R2累计亏损")
        self.assertEqual(_risk_label("preclose"), "R1收盘前亏损")
        self.assertEqual(_risk_label("time_exit"), "R3时间退出")
        self.assertEqual(_risk_label("trail"), "R4高点回撤/单日跌幅")
        self.assertEqual(_risk_label("ma7_confirm"), "MA7确认下穿")
        self.assertEqual(_risk_label(""), "")


if __name__ == "__main__":
    unittest.main()

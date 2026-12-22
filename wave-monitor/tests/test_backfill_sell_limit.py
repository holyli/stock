"""m60 次日补单卖单不受「信号价下浮 1%」限制的单测（2026-12-10 用户口径）。

规则：
- 当日卖单：max(实时价×(1-limit_pct), 信号价×(1-max_slip))，逻辑不变。
- m60 次日补单卖单：实时价×(1-limit_pct)，**不受**信号价下浮 1% 下限约束，
  因为补单是最后一次机会（后续不会再补单），对齐实盘 refill_cancelled_sells。
- daily 补单卖单：维持当日口径、不变。

赣锋锂业 002460 回归案例：
  信号价 33.34；当日限价 max(live×0.998, 33.34×0.99)=33.01；
  次日开盘 32.63、盘中最高 32.93 → 旧逻辑不成交（差 0.08），
  新补单限价 32.63×0.998=32.56 → 盘中触及成交。
"""
from __future__ import annotations

import logging
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import OrderStatus, Side  # noqa: E402
from domains.matching.fill_rules import (sell_limit,  # noqa: E402
                                          sell_limit_backfill)
from domains.matching.broker.paper import PaperBroker  # noqa: E402
from domains.matching.api import Account, Position  # noqa: E402
from domains.order_exec.api import OrderStore  # noqa: E402
from tools.replay_recent import replay  # noqa: E402

CFG = {"trade": {"enabled": True,
                 "order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                           "chase_prev_close_pct": 3.0, "min_buy_amount": 40000},
                 "lot_size": {"default": 100},
                 "fee": {},
                 "risk": {"preclose_stop_pct": 999, "stop_loss_pct": 999,
                          "time_exit_days": 0, "trail_drawdown_pct": 0,
                          "ma7_confirm": False}}}


class SellLimitBackfillTests(unittest.TestCase):
    """共用纯函数本身的行为。"""

    def test_backfill_ignores_signal_slip(self):
        # 信号价远高于次日实时价：当日限价被 33.34×0.99=33.01 顶住；
        # 补单限价只按实时价下浮，落到 32.56。
        self.assertAlmostEqual(sell_limit(32.63, 33.34, CFG, "cn"), 33.01, places=2)
        self.assertAlmostEqual(sell_limit_backfill(32.63, CFG, "cn"), 32.56, places=2)

    def test_hk_rounds_three_digits(self):
        self.assertEqual(sell_limit_backfill(32.6372, CFG, "hk"), round(32.6372 * 0.998, 3))

    def test_limit_pct_from_cfg(self):
        cfg = {"trade": {"order": {"limit_pct": 0.005}}}
        self.assertAlmostEqual(sell_limit_backfill(100.0, cfg, "cn"), 99.5, places=2)


class ReplayBackfillTests(unittest.TestCase):
    """重放的 m60 两条补单路径 + daily 不变。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="replay-bf-test-")
        self.store = OrderStore(Path(self.tmp.name))
        self.logger = logging.getLogger("replay-bf-test")
        self.sig = {
            "code": "002460", "name": "赣锋锂业", "period": "m60",
            "bar_time": "2026-12-02 15:00:00", "day": "2026-12-02",
            "signal": "SELL", "close": 33.34, "open": 33.34, "low": 33.34,
            "after_bars": [],
            "next_bar": {"time": "2026-12-03 09:30:00", "open": 32.63,
                         "high": 32.93, "low": 32.50, "close": 32.80},
            "next_day_close": 32.80, "next_day": "2026-12-03",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, sig):
        """预置可卖持仓（100 股 @ 成本 30）后跑一笔卖信号。

        replay 内部新建 Account，这里 patch 掉让它返回带持仓的账户。
        """
        from unittest.mock import patch
        acc = Account(initial_cash=0.0, cash=0.0,
                      positions={"002460": Position(
                          symbol="002460", qty=100, available=100,
                          cost_price=30.0, last_price=33.34)})
        with patch("tools.replay_recent.Account", return_value=acc):
            return replay(CFG, [sig], {}, self.logger, dry=True, store=self.store,
                          start="2026-12-02", end="2026-12-03")

    def test_close_round_m60_backfill_fills(self):
        """收盘轮 m60 卖点：补单限价 32.56，次日最高 32.93 触及成交。"""
        result = self._run(self.sig)
        fills = [f for f in result["fills"] if f.get("side") == "SELL"]
        self.assertEqual(len(fills), 1, result["decisions"])
        self.assertAlmostEqual(fills[0]["price"], 32.63, places=2)  # max(开盘, 限价)
        dec = result["decisions"][0]
        self.assertAlmostEqual(dec["limit"], 32.56, places=2)
        self.assertIn("次日补单", dec["status"])

    def test_intraday_m60_same_day_unchanged(self):
        """盘中 m60 卖点当日即触及→当日成交，仍用当日 sell_limit 口径、不变。"""
        sig = dict(self.sig)
        sig["bar_time"] = "2026-12-02 10:30:00"
        # 信号价 33.34 ≥ 当日限价 33.27 → judge_fill_timed 判即时成交
        sig["after_bars"] = [{"time": "2026-12-02 11:00:00", "open": 33.3,
                              "high": 33.4, "low": 33.2, "close": 33.3}]
        result = self._run(sig)
        fills = [f for f in result["fills"] if f.get("side") == "SELL"]
        self.assertEqual(len(fills), 1, result["decisions"])
        dec = result["decisions"][0]
        self.assertAlmostEqual(dec["limit"], 33.27, places=2)  # 当日口径含信号价下浮1%
        self.assertIn("卖出成交", dec["status"])
        self.assertNotIn("补单", dec["status"])

    def test_daily_backfill_unchanged(self):
        """日线卖点补单仍用当日 sell_limit（信号价下浮 1% 下限），逻辑不变。"""
        sig = dict(self.sig)
        sig["period"] = "daily"
        sig["bar_time"] = "2026-12-02 00:00:00"
        result = self._run(sig)
        dec = result["decisions"][0]
        # daily 补单限价 = max(32.63×0.998, 33.34×0.99) = 33.01 > 次日最高 32.93 → 不成交
        self.assertAlmostEqual(dec["limit"], 33.01, places=2)
        self.assertFalse([f for f in result["fills"] if f.get("side") == "SELL"])


class CloseRoundM60BuyBackfillSwitchTests(unittest.TestCase):
    """反事实测算开关（2026-12-11 用户）：m60 收盘轮买点次日补单。

    默认 False（现行口径不补单、直接不成交）；True 时按日线买点同构走次日补单。
    生产正式重放绝不传 True，故不影响任何真实行为。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="replay-m60buy-test-")
        self.store = OrderStore(Path(self.tmp.name))
        self.logger = logging.getLogger("replay-m60buy-test")

    def tearDown(self):
        self.tmp.cleanup()

    def _sig(self, close: float, next_open: float, next_low: float):
        return {
            "code": "601012", "name": "隆基绿能", "period": "m60",
            "bar_time": "2026-11-19 15:00:00", "day": "2026-11-19",
            "signal": "BUY", "close": close, "open": close, "low": close,
            "after_bars": [],
            "next_bar": {"time": "2026-11-20 09:30:00", "open": next_open,
                         "high": next_open + 0.5, "low": next_low,
                         "close": next_open - 0.1},
            "next_day_close": next_open - 0.1, "next_day": "2026-11-20",
        }

    def _run(self, sig, backfill: bool):
        from unittest.mock import patch
        acc = Account(initial_cash=0.0, cash=0.0, positions={})
        with patch("tools.replay_recent.Account", return_value=acc):
            return replay(CFG, [sig], {}, self.logger, dry=True, store=self.store,
                          start="2026-11-19", end="2026-11-20",
                          backfill_close_round_m60_buy=backfill)

    def test_default_does_not_backfill(self):
        """默认（开关关）：收盘轮 m60 买点直接不成交，无任何买入。"""
        sig = self._sig(10.95, 10.72, 10.56)
        result = self._run(sig, backfill=False)
        self.assertEqual(result["buys"], 0, result["decisions"])
        self.assertEqual(result["decisions"][0]["status"], "收盘轮买点·不成交")

    def test_backfill_on_fills_next_day(self):
        """开关开：次日盘中最低触及限价 → 买入成交，且按 min(开盘,限价)。"""
        sig = self._sig(10.95, 10.72, 10.56)
        result = self._run(sig, backfill=True)
        self.assertEqual(result["buys"], 1, result["decisions"])
        buy = [f for f in result["fills"] if f["side"] == "BUY"][0]
        # 限价 = buy_limit(10.72, 10.95, 10.95) = min(10.74, 11.06, 11.28)=10.741
        # 次日 open=10.72 < limit → 按开盘 10.72 成交
        self.assertAlmostEqual(buy["price"], 10.72, places=2)
        self.assertIn("次日补单", result["decisions"][0]["status"])

    def test_backfill_off_when_next_day_above_limit(self):
        """开关开但次日最低高于限价 → 补单不成交（防御：无数据/不追高）。"""
        sig = self._sig(10.95, 11.20, 11.10)   # 次日最低 11.10 > 限价 ~10.74
        result = self._run(sig, backfill=True)
        self.assertEqual(result["buys"], 0, result["decisions"])
        self.assertIn("未成交", result["decisions"][0]["status"])


class LiveBackfillTests(unittest.TestCase):
    """实盘 backfill 路径（bypass_window + m60）用补单限价，当日卖单不变。"""

    def test_engine_uses_backfill_limit_for_m60(self):
        from unittest.mock import patch
        from domains.order_exec.trade_engine import TradeEngine

        tmp = tempfile.TemporaryDirectory(prefix="live-bf-test-")
        try:
            cfg = dict(CFG)
            cfg["symbols"] = [{"code": "002460", "name": "赣锋锂业", "period": "m60"}]
            eng = TradeEngine(cfg, store=OrderStore(Path(tmp.name)))
            eng.account = Account(initial_cash=0.0, cash=0.0,
                                  positions={"002460": Position(
                                      symbol="002460", qty=100, available=100,
                                      cost_price=30.0, last_price=33.34)})
            payload = {"symbol": "002460", "period": "m60", "signal": "SELL",
                       "close": 33.34, "time": "2026-12-02 15:00"}
            # bypass_window=True = 补单模式；实时价 32.63（次日）
            with patch.object(eng, "_live_prices", return_value={"002460": 32.63}), \
                 patch.object(eng, "_in_order_window", return_value=True), \
                 patch.object(eng, "_try_fill_live", return_value=False), \
                 patch.object(eng, "_start_match_timer_if_needed"):
                order = eng._on_sell_signal(payload, "2026-12-02 15:00",
                                            bypass_window=True)
            self.assertIsNotNone(order)
            self.assertAlmostEqual(order.limit_price, 32.56, places=2)
        finally:
            tmp.cleanup()

    def test_engine_same_day_sell_unchanged(self):
        """当日 m60 卖单仍用 sell_limit（含信号价下浮 1% 下限）。"""
        from unittest.mock import patch
        from domains.order_exec.trade_engine import TradeEngine

        tmp = tempfile.TemporaryDirectory(prefix="live-day-test-")
        try:
            cfg = dict(CFG)
            cfg["symbols"] = [{"code": "002460", "name": "赣锋锂业", "period": "m60"}]
            eng = TradeEngine(cfg, store=OrderStore(Path(tmp.name)))
            eng.account = Account(initial_cash=0.0, cash=0.0,
                                  positions={"002460": Position(
                                      symbol="002460", qty=100, available=100,
                                      cost_price=30.0, last_price=33.34)})
            payload = {"symbol": "002460", "period": "m60", "signal": "SELL",
                       "close": 33.34, "time": "2026-12-02 10:30"}
            with patch.object(eng, "_live_prices", return_value={"002460": 32.63}), \
                 patch.object(eng, "_in_order_window", return_value=True), \
                 patch.object(eng, "_try_fill_live", return_value=False), \
                 patch.object(eng, "_start_match_timer_if_needed"):
                order = eng._on_sell_signal(payload, "2026-12-02 10:30")
            self.assertIsNotNone(order)
            self.assertAlmostEqual(order.limit_price, 33.01, places=2)
        finally:
            tmp.cleanup()


class SmallLossFilterTests(unittest.TestCase):
    """反事实测算开关（2026-12-22 用户）：卖点小亏(<阈值)过滤不卖。

    默认阈值 0 = 现行口径（所有卖点照常执行）；>0 时 0<亏损率<阈值 的卖点
    过滤掉、继续持有；盈利或亏损≥阈值照常卖。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="smallloss-test-")
        self.store = OrderStore(Path(self.tmp.name))
        self.logger = logging.getLogger("smallloss-test")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, price, cost=30.0, pct=0.0, symbol="002460"):
        """预置持仓(成本 cost) + 一笔卖点(价 price)，跑 replay 返回 decisions/fills。"""
        from unittest.mock import patch
        sig = {
            "code": symbol, "name": symbol, "period": "m60",
            "bar_time": "2026-12-02 15:00:00", "day": "2026-12-02",
            "signal": "SELL", "close": price, "open": price, "low": price,
            "after_bars": [],
            "next_bar": {"time": "2026-12-03 09:30:00", "open": price,
                         "high": price, "low": price, "close": price},
            "next_day_close": price, "next_day": "2026-12-03",
        }
        acc = Account(initial_cash=0.0, cash=0.0,
                      positions={symbol: Position(
                          symbol=symbol, qty=100, available=100,
                          cost_price=cost, last_price=price)})
        with patch("tools.replay_recent.Account", return_value=acc):
            return replay(CFG, [sig], {}, self.logger, dry=True, store=self.store,
                          start="2026-12-02", end="2026-12-03",
                          filter_small_loss_pct=pct)

    def test_default_no_filter(self):
        """默认阈值 0：小亏卖点照常成交（现行口径不变）。"""
        r = self._run(price=29.5, cost=30.0, pct=0.0)  # 亏损 1.67%
        self.assertTrue([f for f in r["fills"] if f["side"] == "SELL"])
        self.assertFalse([d for d in r["decisions"] if d.get("status") == "小亏过滤·不卖"])

    def test_small_loss_filtered(self):
        """阈值 2%：亏损 1.67% 的卖点被过滤，不成交。"""
        r = self._run(price=29.5, cost=30.0, pct=0.02)
        self.assertFalse([f for f in r["fills"] if f["side"] == "SELL"])
        decs = [d for d in r["decisions"] if d.get("status") == "小亏过滤·不卖"]
        self.assertEqual(len(decs), 1)
        self.assertIn("1.67%", decs[0]["note"])

    def test_profit_not_filtered(self):
        """盈利卖点不过滤（price>cost），照常成交。"""
        r = self._run(price=33.34, cost=30.0, pct=0.02)
        self.assertTrue([f for f in r["fills"] if f["side"] == "SELL"])
        self.assertFalse([d for d in r["decisions"] if d.get("status") == "小亏过滤·不卖"])

    def test_big_loss_not_filtered(self):
        """亏损≥阈值（认赔止损）不过滤，照常成交。"""
        r = self._run(price=25.0, cost=30.0, pct=0.02)  # 亏损 16.7%
        self.assertTrue([f for f in r["fills"] if f["side"] == "SELL"])
        self.assertFalse([d for d in r["decisions"] if d.get("status") == "小亏过滤·不卖"])

    def test_boundary_exactly_threshold_not_filtered(self):
        """亏损恰好=阈值不算「小于」，不过滤（照常卖）。"""
        r = self._run(price=29.4, cost=30.0, pct=0.02)  # 亏损恰好 2%
        self.assertTrue([f for f in r["fills"] if f["side"] == "SELL"])


class TPlus2SellTests(unittest.TestCase):
    """反事实测算开关（2026-12-22 用户）：T+2 卖点锁仓。

    买入当日(held=0)+下个交易日(held=1)都不卖，第3交易日(held>=2)起可卖。
    信号 SELL 与风控 SELL 两处都生效；默认 False=现行口径。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tplus2-test-")
        self.store = OrderStore(Path(self.tmp.name))
        self.logger = logging.getLogger("tplus2-test")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, buy_date, day="2026-12-03", t2=True, t2_risk=None):
        """预置持仓(buy_date) + 一笔卖点(信号日 day)，跑 replay。"""
        from unittest.mock import patch
        sig = {
            "code": "002460", "name": "赣锋锂业", "period": "m60",
            "bar_time": f"{day} 10:30:00", "day": day,
            "signal": "SELL", "close": 33.34, "open": 33.34, "low": 33.34,
            "after_bars": [{"time": f"{day} 11:00:00", "open": 33.3,
                            "high": 33.4, "low": 33.2, "close": 33.3}],
            "next_bar": {"time": f"{day} 09:30:00", "open": 33.34,
                         "high": 33.34, "low": 33.34, "close": 33.34},
            "next_day_close": 33.34, "next_day": day,
        }
        pos = Position(symbol="002460", qty=100, available=100,
                       cost_price=30.0, last_price=33.34)
        pos.buy_date = buy_date
        acc = Account(initial_cash=0.0, cash=0.0, positions={"002460": pos})
        with patch("tools.replay_recent.Account", return_value=acc):
            return replay(CFG, [sig], {}, self.logger, dry=True, store=self.store,
                          start=day, end=day, t_plus2_sell=t2, t_plus2_risk=t2_risk)

    def test_t_plus2_risk_false_still_locks_signal(self):
        """t_plus2_risk=False 只放行风控，信号卖点仍被 T+2 拦。"""
        r = self._run(buy_date="2026-12-02", t2=True, t2_risk=False)
        self.assertFalse([f for f in r["fills"] if f["side"] == "SELL"])
        self.assertEqual(len([d for d in r["decisions"]
                              if d.get("status") == "T+2锁仓·不卖"]), 1)

    def test_default_t_plus1_unchanged(self):
        """默认 T+1：次日(buy_date=12-02, signal=12-03)卖点照常成交。"""
        r = self._run(buy_date="2026-12-02", t2=False)
        self.assertTrue([f for f in r["fills"] if f["side"] == "SELL"])
        self.assertFalse([d for d in r["decisions"] if d.get("status") == "T+2锁仓·不卖"])

    def test_next_day_locked(self):
        """T+2：买入次日(held=1)卖点被拦。"""
        r = self._run(buy_date="2026-12-02", t2=True)
        self.assertFalse([f for f in r["fills"] if f["side"] == "SELL"])
        decs = [d for d in r["decisions"] if d.get("status") == "T+2锁仓·不卖"]
        self.assertEqual(len(decs), 1)
        self.assertIn("1 个交易日", decs[0]["note"])

    def test_buy_day_locked(self):
        """T+2：买入当日(held=0)卖点被拦（港股 T+0 场景：available>0）。"""
        r = self._run(buy_date="2026-12-03", t2=True)
        decs = [d for d in r["decisions"] if d.get("status") == "T+2锁仓·不卖"]
        self.assertEqual(len(decs), 1)
        self.assertIn("0 个交易日", decs[0]["note"])

    def test_third_day_unlocked(self):
        """T+2：第3交易日(held=2, buy_date=12-01)卖点放行成交。"""
        r = self._run(buy_date="2026-12-01", t2=True)
        self.assertTrue([f for f in r["fills"] if f["side"] == "SELL"])
        self.assertFalse([d for d in r["decisions"] if d.get("status") == "T+2锁仓·不卖"])

    def test_risk_sell_t2_lock_vs_bypass(self):
        """风控卖点：T+2全滤时 held=1 被拦；t_plus2_risk=False 时照常成交。"""
        from unittest.mock import patch
        cfg = {"trade": {
            "enabled": True,
            "order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                      "chase_prev_close_pct": 3.0, "min_buy_amount": 40000},
            "lot_size": {"default": 100}, "fee": {},
            "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                     "time_exit_days": 0, "trail_drawdown_pct": 0,
                     "ma7_confirm": False},
        }}
        frames = {"m60": {"300750": pd.DataFrame([
            {"time": "2026-12-01 10:30:00", "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0},
            {"time": "2026-12-02 10:30:00", "open": 93.0, "high": 93.0,
             "low": 93.0, "close": 93.0},
        ])}, "daily": {}}
        # 买入 12-01@100，12-02 浮亏 7% > 6% → 风控止损，held=1
        buy = {"code": "300750", "name": "宁德时代", "period": "m60",
               "bar_time": "2026-12-01 10:30:00", "day": "2026-12-01",
               "signal": "BUY", "close": 100.0, "open": 100.0, "low": 100.0,
               "after_bars": [{"time": "2026-12-01 14:00:00", "low": 100.0,
                               "high": 100.0, "close": 100.0}],
               "next_bar": None, "next_day_close": None, "next_day": None}

        def run(t2_risk):
            tmp = tempfile.TemporaryDirectory(prefix="risk-t2-")
            try:
                with patch("tools.replay_recent._prev_close", return_value=100.0):
                    return replay(cfg, [buy], frames, self.logger, dry=True,
                                  store=OrderStore(Path(tmp.name)),
                                  start="2026-12-01", end="2026-12-02",
                                  t_plus2_sell=True, t_plus2_risk=t2_risk)
            finally:
                tmp.cleanup()

        r_full = run(None)     # 跟随 t_plus2_sell=True → 风控被 T+2 拦
        self.assertEqual(r_full["risk_exits"], 0)
        self.assertTrue([d for d in r_full["decisions"]
                         if d.get("status") == "T+2锁仓·不卖" and d.get("risk")])

        r_bypass = run(False)  # 风控不受 T+2 约束 → 照常止损成交
        self.assertEqual(r_bypass["risk_exits"], 1)
        self.assertFalse([d for d in r_bypass["decisions"]
                          if d.get("status") == "T+2锁仓·不卖" and d.get("risk")])


if __name__ == "__main__":
    unittest.main()

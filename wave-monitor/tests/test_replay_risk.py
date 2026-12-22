"""重放风控卖点与实盘对齐的单测（2026-12-10）。

核心口径：
- 实盘每轮扫描（含无信号的 14:50 收盘前轮）都跑 _risk_exits；
  重放必须还原这些轮次，否则 R1/R2/R3/R4 永远不触发。
- 决策层复用 sell_rules.evaluate_risk；限价/成交复用 fill_rules，
  不在重放里另写一套。
- MA7 风控分支与实盘一致地不触发（实盘 frames 无指标列，
  MA7 卖点已由 on_signal → SELL 立即挂单覆盖）。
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
from domains.order_exec.api import OrderStore  # noqa: E402
from tools.replay_recent import (LIVE_SCAN_SLOTS, build_risk_slots,  # noqa: E402
                                 price_at, replay)
from unittest.mock import patch  # noqa: E402


def _bars(rows: list[tuple[str, float]]) -> pd.DataFrame:
    """构造最小 K 线 DataFrame：time / open / high / low / close。"""
    return pd.DataFrame([
        {"time": ts, "open": px, "high": px, "low": px, "close": px}
        for ts, px in rows
    ])


class RiskSlotTests(unittest.TestCase):

    def test_build_risk_slots_includes_preclose_round(self):
        """每个交易日都生成 R1 所需的 14:50 轮（哪怕当天没有任何信号）。"""
        frames = {"m60": {"300750": _bars([
            ("2026-12-01 10:30:00", 100.0),
            ("2026-12-02 10:30:00", 99.0),
        ])}, "daily": {}}
        slots = build_risk_slots(frames, "2026-12-01", "2026-12-02")
        pairs = {(s["day"], s["bar_time"][11:16]) for s in slots}
        self.assertEqual(len(slots), 2 * len(LIVE_SCAN_SLOTS))
        self.assertIn(("2026-12-01", "14:50"), pairs)
        self.assertIn(("2026-12-02", "09:35"), pairs)

    def test_price_at_never_uses_future_bar(self):
        """10:45 扫描只取 10:30 已收线价，不能提前用 11:30 的 K 线。"""
        frames = {"m60": {"300750": _bars([
            ("2026-12-02 10:30:00", 93.0),
            ("2026-12-02 11:30:00", 90.0),
        ])}, "daily": {}}
        self.assertEqual(price_at(frames, "300750", "2026-12-02 10:45:00"), 93.0)
        self.assertEqual(price_at(frames, "300750", "2026-12-02 11:45:00"), 90.0)


class ReplayRiskTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="replay-risk-test-")
        self.store = OrderStore(data_dir=Path(self.tmp.name))
        self.logger = logging.getLogger("replay-risk-test")
        self.cfg = {"trade": {
            "enabled": True,
            "order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                      "chase_prev_close_pct": 3.0, "min_buy_amount": 40000},
            "lot_size": {"default": 100},
            "fee": {},
            "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                     "time_exit_days": 5, "time_exit_min_profit_pct": 3.0,
                     "trail_drawdown_pct": 8.0, "ma7_confirm": True,
                     "ma7_mode_by_period": {"m60": "immediate", "daily": "confirm"}},
        }}
        self.frames = {"m60": {"300750": _bars([
            ("2026-12-01 10:30:00", 100.0),
            ("2026-12-01 14:00:00", 100.0),
            ("2026-12-02 10:30:00", 93.0),
            ("2026-12-02 11:30:00", 93.0),
            ("2026-12-02 14:00:00", 93.0),
        ])}, "daily": {}}
        self.buy = {
            "code": "300750", "name": "宁德时代", "period": "m60",
            "bar_time": "2026-12-01 10:30:00", "day": "2026-12-01",
            "signal": "BUY", "close": 100.0, "open": 100.0, "low": 100.0,
            "after_bars": [{"time": "2026-12-01 14:00:00", "low": 100.0,
                            "high": 100.0, "close": 100.0}],
            "next_bar": None, "next_day_close": None, "next_day": None,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, signals):
        # 12-01 昨收=100（买单封顶口径不变）；12-02 昨收=95，使当日 93 相对昨收仅 -2.1%，
        # 不触发 2026-12-22 新增的 R4 单日跌幅(≥6%)，从而保留本类对 R2 的验证意图。
        def prev_close(cache, code, day=""):
            return 95.0 if str(day)[:10] >= "2026-12-02" else 100.0
        with patch("tools.replay_recent._prev_close", side_effect=prev_close):
            return replay(self.cfg, signals, self.frames, self.logger,
                          dry=True, store=self.store,
                          start="2026-12-01", end="2026-12-02")

    def test_r2_stop_loss_fires_on_no_signal_round(self):
        """浮亏 7% 在无信号的 10:45 轮触发 R2 止损（此前重放完全不会卖）。"""
        result = self._run([self.buy])
        self.assertEqual(result["risk_exits"], 1, result["decisions"])
        risk_fills = [f for f in result["fills"] if f.get("risk")]
        self.assertEqual(len(risk_fills), 1)
        self.assertEqual(risk_fills[0]["side"], "SELL")
        self.assertEqual(risk_fills[0]["source"], "stop")
        self.assertEqual(risk_fills[0]["at"], "2026-12-02 10:45:00")
        # 限价 = 实时价×(1-limit_pct)，成交价 = 实时价（实盘 match_instant 口径）
        self.assertAlmostEqual(risk_fills[0]["price"], 93.0, places=3)
        orders = [o for o in self.store.load_orders()
                  if o.idem_key == "300750|RISK|2026-12-02"]
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].status, OrderStatus.FILLED)

    def test_signal_sell_suppresses_risk_same_day(self):
        """同轮已有 SELL 信号挂单 → 风控跳过，避免信号卖 + 风控卖双卖。"""
        sell = {
            "code": "300750", "name": "宁德时代", "period": "m60",
            "bar_time": "2026-12-02 10:30:00", "day": "2026-12-02",
            "signal": "SELL", "close": 93.0, "open": 93.0, "high": 93.0,
            "after_bars": [], "next_bar": None,
            "next_day_close": None, "next_day": None,
        }
        result = self._run([self.buy, sell])
        self.assertEqual(result["risk_exits"], 0, result["decisions"])

    def test_ma7_risk_branch_stays_off_like_live(self):
        """重放与实盘一致：风控 MA7 分支不触发（MA7 卖点走信号链）。"""
        result = self._run([self.buy])
        self.assertFalse(any(f.get("source") == "ma7_confirm" for f in result["fills"]))

    def test_unfilled_buy_order_persists_as_cancelled(self):
        """买单当日未触及限价 → 账本落 CANCELLED 订单，账户与成交不变（2026-12-22）。"""
        unfilled = dict(self.buy)
        unfilled["after_bars"] = [{"time": "2026-12-01 14:00:00", "low": 105.0,
                                   "high": 105.0, "close": 105.0}]
        # 昨收 95 < 信号价 100 → 三重封顶限价 97.85 < 100，后续 K 线最低 105 不触及
        with patch("tools.replay_recent._prev_close", return_value=95.0):
            result = replay(self.cfg, [unfilled], self.frames, self.logger,
                            dry=True, store=self.store,
                            start="2026-12-01", end="2026-12-02")
        self.assertEqual(result["buys"], 0)
        self.assertEqual(result["account"]["positions"], {})
        orders = [o for o in self.store.load_orders()
                  if o.idem_key == "300750|m60|2026-12-01 10:30:00|BUY"]
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].status, OrderStatus.CANCELLED)
        self.assertEqual(orders[0].qty, 400)
        self.assertAlmostEqual(orders[0].limit_price, 97.85, places=2)
        self.assertEqual(orders[0].created_at, "2026-12-01 10:30:00")


if __name__ == "__main__":
    unittest.main()

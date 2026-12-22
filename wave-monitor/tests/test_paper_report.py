"""模拟盘结算单测：已实现盈亏（历史持仓盈亏）口径。

口径：加权平均成本，买入费计入成本、卖出费冲减收入；只有清仓（剩余 0）才进
`closed`，仍有持仓的部分卖出进 `partial`（在「当前持仓盈亏」下以脚注展示）。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import (  # noqa: E402
    Account, Order, OrderStatus, Position, Side,
)
from domains.order_exec.api import OrderStore  # noqa: E402
from domains.common.api import (  # noqa: E402
    current_holding_days, daily_pnl, realized, summary,
)
from domains.common.paper_report import _replay_net_values  # noqa: E402


def _fill(oid: str, side: Side, qty: int, price: float, fee: float,
          at: str, symbol: str = "603259") -> Order:
    return Order(order_id=oid, symbol=symbol, side=side, qty=qty,
                 limit_price=price, created_at=at, filled_qty=qty,
                 filled_price=price, filled_at=at, fee=fee,
                 status=OrderStatus.FILLED)


class RealizedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_full_close_realized_pnl(self):
        """买 100@151.78 费 5，卖 100@152.20 费 20.22 → +16.78（+0.11%）。"""
        for o in (_fill("a", Side.BUY, 100, 151.78, 5.0, "2026-12-03 10:34:00"),
                  _fill("b", Side.SELL, 100, 152.20, 20.22, "2026-12-04 14:32:00")):
            self.store.append(o)
        rz = realized(self.store)
        self.assertEqual(len(rz["closed"]), 1)
        self.assertEqual(rz["partial"], [])
        c = rz["closed"][0]
        self.assertAlmostEqual(c["pnl"], 16.78, places=2)
        self.assertAlmostEqual(c["buy_avg"], 151.83, places=2)
        self.assertAlmostEqual(c["pnl_pct"], 0.11, places=2)
        self.assertEqual((c["first_buy"], c["last_sell"]),
                         ("2026-12-03", "2026-12-04"))
        self.assertEqual(c["avg_hold_days"], 2.0)
        self.assertAlmostEqual(rz["closed_pnl"], 16.78, places=2)

    def test_partial_sell_not_in_closed(self):
        """只卖掉一半：已实现盈亏进 partial，不进历史持仓盈亏。"""
        for o in (_fill("a", Side.BUY, 200, 100.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("b", Side.SELL, 100, 110.0, 0.0, "2026-12-02 10:00:00")):
            self.store.append(o)
        rz = realized(self.store)
        self.assertEqual(rz["closed"], [])
        self.assertEqual(len(rz["partial"]), 1)
        self.assertAlmostEqual(rz["partial"][0]["pnl"], 1000.0, places=2)
        self.assertEqual(rz["partial"][0]["remain"], 100)
        self.assertEqual(rz["partial"][0]["avg_hold_days"], 2.0)
        self.assertAlmostEqual(rz["partial_pnl"], 1000.0, places=2)

    def test_average_cost_across_two_buys(self):
        """两笔买入取加权平均成本（含费），再全额卖出。"""
        for o in (_fill("a", Side.BUY, 100, 10.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("b", Side.BUY, 300, 14.0, 0.0, "2026-12-01 11:00:00"),
                  _fill("c", Side.SELL, 400, 13.0, 0.0, "2026-12-02 10:00:00")):
            self.store.append(o)
        rz = realized(self.store)
        c = rz["closed"][0]
        # 均价 13.0 → 成本 5200，收入 5200，盈亏 0
        self.assertAlmostEqual(c["buy_avg"], 13.0, places=4)
        self.assertAlmostEqual(c["pnl"], 0.0, places=2)
        self.assertEqual(c["avg_hold_days"], 2.0)

    def test_avg_hold_days_all_buy_sell_pairs(self):
        """两笔买入、两笔卖出 → 4 个买卖配对的持有天数算术平均。

        12-01→12-05=5，12-01→12-08=8，12-03→12-05=3，12-03→12-08=6，
        平均 (5+8+3+6)/4 = 5.5 天（不按股数加权）。
        """
        for o in (_fill("b1", Side.BUY, 100, 10.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("b2", Side.BUY, 100, 12.0, 0.0, "2026-12-03 10:00:00"),
                  _fill("s1", Side.SELL, 100, 11.0, 0.0, "2026-12-05 10:00:00"),
                  _fill("s2", Side.SELL, 100, 13.0, 0.0, "2026-12-08 10:00:00")):
            self.store.append(o)
        c = realized(self.store)["closed"][0]
        self.assertEqual(c["avg_hold_days"], 5.5)

    def test_summary_last_buy_from_position_then_ledger(self):
        """最近买入时间优先取持仓 buy_date，老账本缺字段回退订单流。"""
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        acc = Account(initial_cash=1000.0, cash=0.0, positions={
            "603259": Position(symbol="603259", qty=100, available=100,
                               cost_price=10.0, last_price=11.0,
                               buy_date="2026-12-02"),
        })
        self.store.save_account(acc)
        self.assertEqual(summary(self.store)["positions"][0]["last_buy"],
                         "2026-12-02")
        acc.positions["603259"].buy_date = None
        self.store.save_account(acc)
        self.assertEqual(summary(self.store)["positions"][0]["last_buy"],
                         "2026-12-01")

    def test_no_sell_no_history(self):
        self.store.append(_fill("a", Side.BUY, 100, 10.0, 5.0,
                                "2026-12-01 10:00:00"))
        rz = realized(self.store)
        self.assertEqual((rz["closed"], rz["partial"]), ([], []))


class CurrentHoldingDaysTests(unittest.TestCase):
    """当前持仓时间：当前持仓周期最早买入日距今天数（自然日含首尾）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_rebuy_after_full_close_resets_start(self):
        """清仓后重新买入按新买入日起算：12-08→12-10 = 3 天。"""
        for o in (_fill("b1", Side.BUY, 100, 10.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("s1", Side.SELL, 100, 11.0, 0.0, "2026-12-05 10:00:00"),
                  _fill("b2", Side.BUY, 100, 12.0, 0.0, "2026-12-08 10:00:00")):
            self.store.append(o)
        d = current_holding_days(self.store, as_of=date(2026, 12, 10))
        self.assertEqual(d["603259"], 3)

    def test_multiple_buys_and_partial_sell_keep_earliest(self):
        """多次买入取最早，部分卖出不重置：12-01→12-10 = 10 天。"""
        for o in (_fill("b1", Side.BUY, 100, 10.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("b2", Side.BUY, 100, 12.0, 0.0, "2026-12-03 10:00:00"),
                  _fill("s1", Side.SELL, 50, 13.0, 0.0, "2026-12-05 10:00:00")):
            self.store.append(o)
        d = current_holding_days(self.store, as_of=date(2026, 12, 10))
        self.assertEqual(d["603259"], 10)

    def test_summary_exposes_hold_days(self):
        acc = Account(initial_cash=1000.0, cash=0.0, positions={
            "603259": Position(symbol="603259", qty=100, available=100,
                               cost_price=10.0, last_price=11.0,
                               buy_date="2026-12-07"),
        })
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-07 10:00:00"))
        self.store.save_account(acc)
        pos = summary(self.store)["positions"][0]
        self.assertEqual(pos["hold_days"],
                         current_holding_days(self.store)["603259"])


class DailyPnlTests(unittest.TestCase):
    """每日双口径盈亏：已实现（订单流）+ 浮动（持仓 × 当日价差）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_daily_realized_and_float(self):
        """12-02 部分卖出；历史日与当日分别用 close / last_price。"""
        for o in (_fill("b1", Side.BUY, 100, 10.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("s1", Side.SELL, 50, 11.0, 0.0, "2026-12-02 10:00:00"),
                  _fill("b2", Side.BUY, 50, 12.0, 0.0, "2026-12-03 10:00:00")):
            self.store.append(o)
        closes = {"603259": {
            "2026-11-30": 9.5, "2026-12-01": 10.0,
            "2026-12-02": 11.0, "2026-12-03": 12.0,
        }}
        d = daily_pnl(self.store, closes=closes,
                      today_prices={"603259": 12.0},
                      as_of=date(2026, 12, 3))
        # 无持仓日浮动为 0；12-01 当日买入 100 股，基准=含费买入价 10.0，当日价 10.0 → 0
        self.assertEqual(d["2026-11-30"]["float"], 0.0)
        self.assertEqual(d["2026-12-01"]["float"], 0.0)
        # 12-02 隔夜批次卖出 50@11，基准=昨收 10 → 已实现 50；余仓 50 隔夜 × (11−10) = 50
        self.assertEqual(d["2026-12-02"]["realized"], 50.0)
        self.assertEqual(d["2026-12-02"]["sells"], 1)
        self.assertEqual(d["2026-12-02"]["float"], 50.0)
        self.assertEqual(d["2026-12-02"]["total"], 100.0)
        # 12-03 隔夜 50×(12−11)=50 + 当日买入 50×(12−12)=0 → 浮动 50，合计 50
        self.assertEqual(d["2026-12-03"]["sells"], 0)
        self.assertEqual(d["2026-12-03"]["float"], 50.0)
        self.assertEqual(d["2026-12-03"]["total"], 50.0)

    def test_daily_realized_uses_avg_cost_baseline(self):
        """已实现栏按买入平均价口径（与 realized() 一致），当日合计按昨收衔接浮动。"""
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        self.store.append(_fill("s", Side.SELL, 100, 13.0, 0.0,
                                "2026-12-02 10:00:00"))
        closes = {"603259": {"2026-12-01": 11.0, "2026-12-02": 12.0}}
        d = daily_pnl(self.store, closes=closes, as_of=date(2026, 12, 2))
        # 已实现栏 = (卖出净价 13 − 买入平均价 10) × 100 = 300
        self.assertEqual(d["2026-12-02"]["realized"], 300.0)
        self.assertEqual(d["2026-12-02"]["sells"], 1)
        self.assertEqual(realized(self.store)["closed"][0]["pnl"], 300.0)
        # 当日合计 = 持仓浮动 0 + 卖出批次盈亏 (13−昨收 11)×100 = 200，两栏不要求相等
        self.assertEqual(d["2026-12-02"]["total"], 200.0)

    def test_same_day_buy_uses_fee_inclusive_price(self):
        """当日买入批次以含费买入价为基准，不用昨收起算。"""
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 20.0,
                                "2026-12-03 10:00:00"))
        closes = {"603259": {"2026-12-02": 9.0, "2026-12-03": 12.0}}
        d = daily_pnl(self.store, closes=closes, as_of=date(2026, 12, 3))
        # 含费买入价 = (1000+20)/100 = 10.2；浮动 = 100×(12−10.2) = 180
        self.assertAlmostEqual(d["2026-12-03"]["float"], 180.0, places=2)

    def test_overnight_plus_same_day_batches(self):
        """同标的既有隔夜持仓又当日加仓，两批各用各的基准价。"""
        self.store.append(_fill("b1", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        self.store.append(_fill("b2", Side.BUY, 50, 13.0, 0.0,
                                "2026-12-03 10:00:00"))
        closes = {"603259": {"2026-12-02": 11.0, "2026-12-03": 14.0}}
        d = daily_pnl(self.store, closes=closes,
                      today_prices={"603259": 14.0},
                      as_of=date(2026, 12, 3))
        # 隔夜 100×(14−11)=300 + 当日买入 50×(14−13)=50 → 350
        self.assertAlmostEqual(d["2026-12-03"]["float"], 350.0, places=2)

    def test_fifo_partial_sell(self):
        """FIFO 匹配卖出批次：先卖隔夜再卖当日买入，各用各的基准价。"""
        self.store.append(_fill("b1", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        self.store.append(_fill("b2", Side.BUY, 50, 13.0, 0.0,
                                "2026-12-03 09:00:00"))
        self.store.append(_fill("s", Side.SELL, 120, 14.0, 0.0,
                                "2026-12-03 10:00:00"))
        closes = {"603259": {"2026-12-02": 11.0, "2026-12-03": 14.0}}
        d = daily_pnl(self.store, closes=closes,
                      today_prices={"603259": 14.0},
                      as_of=date(2026, 12, 3))
        # 已实现栏 = (卖出净价 14 − 买入平均价 11) × 120 = 360（加权平均成本）
        self.assertAlmostEqual(d["2026-12-03"]["realized"], 360.0, places=2)
        self.assertEqual(d["2026-12-03"]["sells"], 1)
        # 日终余仓 30（当日买入批次），基准=买入价 13 → 30×(14−13)=30
        self.assertAlmostEqual(d["2026-12-03"]["float"], 30.0, places=2)
        # 当日合计 = 浮动 30 + 卖出批次 (隔夜 100×3 + 当日 20×1 = 320) = 350
        self.assertAlmostEqual(d["2026-12-03"]["total"], 350.0, places=2)

    def test_same_day_full_close_without_today_price(self):
        """当日清仓卖出：无当日价、标的已不在持仓，已实现仍按买入平均价计入。"""
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        self.store.append(_fill("s", Side.SELL, 100, 13.0, 0.0,
                                "2026-12-02 10:00:00"))
        # 日线只到 12-01（昨收 11），无 12-02 当日价；清仓后 today_prices 为空
        closes = {"603259": {"2026-11-30": 9.0, "2026-12-01": 11.0}}
        d = daily_pnl(self.store, closes=closes, today_prices={},
                      as_of=date(2026, 12, 2))
        self.assertEqual(d["2026-12-02"]["realized"], 300.0)
        self.assertEqual(d["2026-12-02"]["sells"], 1)
        # 空仓日浮动为 0；合计 = 卖出批次 (13−昨收 11)×100 = 200
        self.assertEqual(d["2026-12-02"]["float"], 0.0)
        self.assertEqual(d["2026-12-02"]["total"], 200.0)

    def test_missing_price_marks_data_insufficient(self):
        """没有日线价时不伪造 0，浮动与合计返回 None。"""
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        d = daily_pnl(self.store, closes={}, today_prices={},
                      as_of=date(2026, 12, 1))
        self.assertIsNone(d["2026-12-01"]["float"])
        self.assertIsNone(d["2026-12-01"]["total"])


class NetValueReplayTests(unittest.TestCase):
    """区间收益：净值快照不足时用订单流+日线回算的历史净值补齐。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_replay_net_values_matches_account_on_last_day(self):
        """回算末日净值与账面净值一致；早于首笔订单不输出。"""
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                "2026-12-01 10:00:00"))
        self.store.append(_fill("s", Side.SELL, 40, 12.0, 0.0,
                                "2026-12-08 10:00:00"))
        closes = {"603259": {
            "2026-11-25": 9.0, "2026-12-01": 10.0, "2026-12-08": 12.0,
        }}
        h = _replay_net_values(self.store, closes)
        self.assertNotIn("2026-11-25", h)          # 首笔订单前不输出
        self.assertAlmostEqual(h["2026-12-01"], 1.0, places=6)
        # 12-08：现金回笼 480，余 60 股市值 720，投入 1000 → 净值 1.2
        self.assertAlmostEqual(h["2026-12-08"], 1.2, places=6)

    def test_periods_use_replay_when_snapshots_missing(self):
        """快照只有今天时，week/month 由回算补齐，year 仍数据不足。"""
        from datetime import timedelta
        buy_day = (date.today() - timedelta(days=60)).isoformat()
        week_day = (date.today() - timedelta(days=3)).isoformat()
        month_day = (date.today() - timedelta(days=40)).isoformat()
        self.store.append(_fill("b", Side.BUY, 100, 10.0, 0.0,
                                f"{buy_day} 10:00:00"))
        closes = {"603259": {buy_day: 10.0, month_day: 11.0, week_day: 12.0}}
        with_snaps = summary(self.store, closes=closes)["periods"]
        without = summary(self.store)["periods"]
        self.assertIsNotNone(with_snaps[0]["value"])   # 近一周
        self.assertIsNotNone(with_snaps[1]["value"])   # 近一月
        self.assertIsNone(with_snaps[2]["value"])      # 近一年仍不足
        self.assertEqual([p["value"] for p in without], [None, None, None])


if __name__ == "__main__":
    unittest.main()

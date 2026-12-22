"""四条退出规则的集成测试（trade_engine + 临时 OrderStore）。

覆盖 R3/R4 经引擎触发、买点日/峰值持久化与订单流水兜底、加仓重置、
同日不同来源不产生第二张卖单、R2 的 BUY 抑制范围、T+1 冻结。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import   Fill, Order, OrderStatus, Position, Side  # noqa: E402
from domains.matching.broker.paper import PaperBroker  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402


TODAY = date.today()
OLD_BUY = (TODAY - timedelta(days=9)).isoformat()      # 跨周末后仍 ≥5 个交易日
RECENT_BUY = (TODAY - timedelta(days=2)).isoformat()


class ExitRulesIntegrationTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"limit_pct": 0.002},
                              # 本类只验证「该不该卖/卖多少」，不验证成交时点：
                              # 关掉立即撮合，卖单保持挂单状态便于断言
                              "match": {"instant": False},
                              "risk": {"stop_loss_pct": 6.0,
                                       "preclose_stop_pct": 4.0,
                                       "preclose_minutes": 30,
                                       "preclose_hk_only": True,
                                       "time_exit_days": 5,
                                       "time_exit_min_profit_pct": 3.0,
                                       "trail_drawdown_pct": 8.0}}}
        self._open = patch("domains.order_exec.trade_engine.market_open_on",
                           side_effect=lambda d, m="cn": d.weekday() < 5)
        self._open.start()

    def tearDown(self):
        self._open.stop()
        self._tmp.cleanup()

    def _engine(self, live=100.0, symbol="300750"):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {symbol: live}
        eng._after_close = lambda market="cn": False
        eng._is_preclose = lambda sym: False
        # 2026-12-22：R4 新增单日跌幅分支读昨收；本类只验证原有 R1~R4/峰值规则，
        # mock 掉避免读到真实缓存昨收（208.8）意外触发新分支。新分支由专门测试覆盖。
        eng._prev_close = lambda sym, day="": 0.0
        return eng

    def _hold(self, *, cost=100.0, qty=100, available=100, symbol="300750",
              buy_date=OLD_BUY, peak_price=100.0, live=100.0):
        acc = self.store.load_account()
        acc.positions[symbol] = Position(
            symbol=symbol, qty=qty, available=available, cost_price=cost,
            last_price=live, buy_date=buy_date, peak_price=peak_price)
        self.store.save_account(acc)
        return self.store.load_account()

    @staticmethod
    def _filled_buy(filled_at: str, price: float, symbol="300750", qty=100) -> Order:
        return Order(order_id="", symbol=symbol, side=Side.BUY, qty=qty,
                     limit_price=price, created_at=filled_at,
                     bar_time=filled_at[:16], period="m60",
                     signal_price=price, status=OrderStatus.SUBMITTED)

    # ------------------------------------------------------------ R3 / R4

    def test_r3_triggers_after_five_trading_days(self):
        acc = self._hold(cost=100.0, peak_price=101.0, live=101.0)
        eng = self._engine(live=101.0)
        eng.account = acc
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "time_exit")
        self.assertIn("交易日收益", res[0]["reason"])

    def test_r3_not_trigger_before_five_days(self):
        eng = self._engine(live=101.0)
        eng.account = self._hold(buy_date=RECENT_BUY, peak_price=101.0, live=101.0)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])

    def test_r4_triggers_on_eight_pct_drawdown(self):
        eng = self._engine(live=92.0)
        eng.account = self._hold(cost=80.0, peak_price=100.0, live=92.0)
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "trail")

    def test_r2_buy_signal_suppression_does_not_block_other_rules(self):
        """「本轮出 BUY 跳过」只作用于 R2；同一持仓仍可由 R4 退出。"""
        eng = self._engine(live=90.0)
        eng.account = self._hold(cost=100.0, peak_price=110.0, live=90.0)
        eng._scan_signals["300750"] = "BUY"
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "trail")

    def test_available_zero_blocks_all_rules(self):
        eng = self._engine(live=92.0)
        eng.account = self._hold(cost=80.0, peak_price=100.0,
                                 available=0, live=92.0)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])
        self.assertEqual(len(self.store.open_orders()), 0)

    # ------------------------------------------------------------ 峰值与买点日

    def test_peak_price_updated_and_persisted_each_round(self):
        eng = self._engine(live=110.0)
        eng.account = self._hold(cost=100.0, peak_price=100.0, live=100.0)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])   # 收益 10%，无退出
        pos = self.store.load_account().positions["300750"]
        self.assertEqual(pos.peak_price, 110.0)

        eng._price_cache = {"300750": 100.0}                 # 从 110 回撤 9.1%
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "trail")

    def test_buy_date_backfilled_from_order_flow(self):
        """老账本缺 buy_date：从最近一笔已成交买单恢复，R3 随即生效。"""
        # 订单流水只追加不改写：直接构造终态订单写入
        filled = self._filled_buy(f"{OLD_BUY} 10:31:00", 100.0)
        filled.status = OrderStatus.FILLED
        filled.filled_qty = 100
        filled.filled_price = 100.0
        filled.filled_at = f"{OLD_BUY} 10:31:00"
        self.store.append(filled)

        eng = self._engine(live=101.0)
        eng.account = self._hold(buy_date=None, peak_price=0.0,
                                 cost=100.0, live=100.0)
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "time_exit")
        self.assertEqual(self.store.load_account().positions["300750"].buy_date,
                         OLD_BUY)

    def test_unknown_buy_date_never_triggers_r3_or_r4(self):
        eng = self._engine(live=101.0)
        eng.account = self._hold(buy_date=None, peak_price=0.0, live=100.0)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])
        self.assertEqual(self.store.load_account().positions["300750"].peak_price, 0.0)

    def test_buy_fill_sets_and_resets_buy_date_and_peak(self):
        """首次建仓写入买点日/峰值，加仓时一并重置（以最近买点为准）。"""
        acc = self.store.load_account()
        broker = PaperBroker(acc, self.store)
        first = self._filled_buy("2026-11-20 10:31:00", 100.0)
        broker.apply_fill(first, Fill(True, price=100.0, fee=0.0),
                          filled_at="2026-11-20 10:31:00")
        pos = self.store.load_account().positions["300750"]
        self.assertEqual((pos.buy_date, pos.peak_price), ("2026-11-20", 100.0))

        second = self._filled_buy("2026-11-25 10:31:00", 95.0)
        broker.apply_fill(second, Fill(True, price=95.0, fee=0.0),
                          filled_at="2026-11-25 10:31:00")
        pos = self.store.load_account().positions["300750"]
        self.assertEqual((pos.buy_date, pos.peak_price), ("2026-11-25", 95.0))

    # ------------------------------------------------------------ 幂等

    def test_same_day_source_change_does_not_create_second_order(self):
        """同一风控日 R4 挂单未成交 → 次轮仍 R4（优先级重排后 R4 首轮即命中），
        共用 symbol|RISK|date 幂等键，不重复下单（2026-12-06 用户改：R4 优先于 R2）。"""
        eng = self._engine(live=90.0)
        eng.account = self._hold(cost=100.0, peak_price=110.0, live=90.0)
        first = eng._risk_exits({"m60": {}})
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["source"], "trail")   # R4 高点回撤优先于 R2 止损

        eng._price_cache = {"300750": 98.0}
        second = eng._risk_exits({"m60": {}})
        self.assertEqual(second, [])
        self.assertEqual(len(self.store.open_orders()), 1)


if __name__ == "__main__":
    unittest.main()

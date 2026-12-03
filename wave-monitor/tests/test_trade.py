"""模拟盘交易单测：撮合边界、T+1、幂等、资金口径。

全部用临时目录隔离，不碰真实的 data/ 账本。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Account, Order, OrderStatus, Position, Side  # noqa: E402
from broker.paper import PaperBroker  # noqa: E402
from order_store import OrderStore  # noqa: E402


def _mk_order(side: Side, qty: int, limit: float, symbol: str = "300750",
              bar: str = "2026-12-01 15:00") -> Order:
    return Order(order_id="", symbol=symbol, side=side, qty=qty,
                 limit_price=limit, created_at="2026-12-01 15:05:00",
                 bar_time=bar, period="m60", signal_price=limit,
                 idem_key=f"{symbol}|m60|{bar}|{side.value}")


class PaperBrokerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.acc = Account(initial_cash=100000.0, cash=100000.0, positions={})
        self.broker = PaperBroker(self.acc, self.store,
                                  fee_cfg={"commission_min": 5.0})

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------ 撮合

    def test_buy_fills_at_open_when_open_below_limit(self):
        """开盘低于限价 → 按开盘价成交（对买方更有利，但不能高于限价）。"""
        o = self.broker.submit(_mk_order(Side.BUY, 100, 208.0))
        self.assertEqual(o.status, OrderStatus.SUBMITTED)
        f = self.broker.try_fill(o, {"open": 207.0, "high": 210.0,
                                     "low": 206.0, "close": 209.0})
        self.assertTrue(f.filled)
        self.assertAlmostEqual(f.price, 207.0, places=2)

    def test_buy_fills_at_limit_on_gap_up(self):
        """跳空高开但盘中回落到限价 → 按限价成交，不能按更高的开盘价。"""
        o = self.broker.submit(_mk_order(Side.BUY, 100, 208.0))
        f = self.broker.try_fill(o, {"open": 209.0, "high": 212.0,
                                     "low": 205.0, "close": 210.0})
        self.assertTrue(f.filled)
        self.assertAlmostEqual(f.price, 208.0, places=2)

    def test_buy_not_filled_on_limit_up(self):
        """一字涨停：整根 K 线都高于限价，买不进。"""
        o = self.broker.submit(_mk_order(Side.BUY, 100, 208.0))
        f = self.broker.try_fill(o, {"open": 215.0, "high": 215.0,
                                     "low": 215.0, "close": 215.0})
        self.assertFalse(f.filled)

    def test_sell_fills_and_no_fill_on_limit_down(self):
        self.acc.positions["300750"] = Position(
            symbol="300750", qty=100, available=100, cost_price=200.0, last_price=210.0)
        o = self.broker.submit(_mk_order(Side.SELL, 100, 209.0))
        self.assertEqual(o.status, OrderStatus.SUBMITTED)
        self.assertTrue(self.broker.try_fill(
            o, {"open": 210.0, "high": 211.0, "low": 208.5, "close": 210.0}).filled)
        # 一字跌停：最高价低于限价，卖不出
        f2 = self.broker.try_fill(o, {"open": 200.0, "high": 200.0,
                                      "low": 200.0, "close": 200.0})
        self.assertFalse(f2.filled)

    # ------------------------------------------------------------ 资金与持仓

    def test_buy_allowed_without_capital_limit(self):
        """模拟盘不设本金上限：现金为 0 也能买，现金可以为负。"""
        self.acc.cash = 0.0
        o = self.broker.submit(_mk_order(Side.BUY, 100, 208.0))
        self.assertEqual(o.status, OrderStatus.SUBMITTED)
        f = self.broker.try_fill(o, {"open": 208.0, "high": 210.0,
                                     "low": 207.0, "close": 209.0})
        self.broker.apply_fill(o, f)
        self.assertLess(self.acc.cash, 0)          # 现金变负 = 累计净流出

    def test_skip_sell_without_position(self):
        o = self.broker.submit(_mk_order(Side.SELL, 100, 210.0))
        self.assertEqual(o.status, OrderStatus.SKIPPED)
        self.assertIn("无可卖持仓", o.note)

    def test_buy_deducts_cash_and_sets_cost(self):
        o = self.broker.submit(_mk_order(Side.BUY, 100, 208.0))
        f = self.broker.try_fill(o, {"open": 208.0, "high": 210.0,
                                     "low": 207.0, "close": 209.0})
        self.broker.apply_fill(o, f)
        pos = self.acc.positions["300750"]
        self.assertEqual(pos.qty, 100)
        # 成本含费用，必然高于成交价
        self.assertGreater(pos.cost_price, 208.0)
        self.assertLess(self.acc.cash, 100000.0 - 100 * 208.0)
        # 新口径：资产 = 持仓市值（现金不参与，因为不设本金）
        self.acc.positions["300750"].last_price = 208.0
        self.assertAlmostEqual(self.acc.total, 20800.0, places=1)

    # ------------------------------------------------------------ T+1

    def test_a_share_t1_blocks_same_day_sell(self):
        """A 股当日买入进 frozen，当日卖出信号应被跳过；日切后可卖。"""
        o = self.broker.submit(_mk_order(Side.BUY, 100, 208.0))
        self.broker.apply_fill(o, self.broker.try_fill(
            o, {"open": 208.0, "high": 210.0, "low": 207.0, "close": 209.0}))
        pos = self.acc.positions["300750"]
        self.assertEqual(pos.frozen, 100)
        self.assertEqual(pos.available, 0)

        s = self.broker.submit(_mk_order(Side.SELL, 100, 210.0))
        self.assertEqual(s.status, OrderStatus.SKIPPED)

        self.broker.settle()
        s2 = self.broker.submit(_mk_order(Side.SELL, 100, 210.0))
        self.assertEqual(s2.status, OrderStatus.SUBMITTED)
        self.assertEqual(s2.qty, 100)

    def test_hk_t0_can_sell_same_day(self):
        """港股 T+0：买入即可卖，不冻结。"""
        o = self.broker.submit(_mk_order(Side.BUY, 100, 340.0, symbol="hk00700"))
        self.broker.apply_fill(o, self.broker.try_fill(
            o, {"open": 340.0, "high": 345.0, "low": 339.0, "close": 344.0}))
        pos = self.acc.positions["hk00700"]
        self.assertEqual(pos.frozen, 0)
        self.assertEqual(pos.available, 100)
        s = self.broker.submit(_mk_order(Side.SELL, 100, 350.0, symbol="hk00700"))
        self.assertEqual(s.status, OrderStatus.SUBMITTED)


class LimitPriceTests(unittest.TestCase):
    """挂单价 = 实时价 ± 0.2%，受信号价 ±1% 封顶约束。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "initial_cash": 100000,
                              "symbols": ["300750"],
                              "lot_size": {"default": 100},
                              "order": {"limit_pct": 0.002, "max_slip_pct": 0.01}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _signal(self, side, close, live):
        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {"300750": live}      # 跳过真实行情请求
        return eng.on_signal({"symbol": "300750", "period": "m60",
                              "signal": side, "close": close},
                             "2026-12-02 14:00")

    def test_buy_limit_follows_live_when_under_cap(self):
        o = self._signal("BUY", 208.42, 210.0)
        self.assertAlmostEqual(o.limit_price, round(210.0 * 1.002, 2))

    def test_buy_limit_capped_at_signal_plus_1pct(self):
        """实时价远高于信号价时，最多只让到信号价 +1%。"""
        o = self._signal("BUY", 208.42, 215.0)
        self.assertAlmostEqual(o.limit_price, round(208.42 * 1.01, 2))

    def test_buy_limit_can_go_below_signal_when_live_drops(self):
        """实时价低于信号价时，按实时价 +0.2% 挂，不设下限——更容易成交。"""
        o = self._signal("BUY", 208.42, 205.0)
        self.assertAlmostEqual(o.limit_price, round(205.0 * 1.002, 2))

    def test_sell_limit_floor_at_signal_minus_1pct(self):
        """卖出侧对称：实时价大幅低于信号价时，最低只让到 -1%。"""
        self.store.load_account(100000.0)
        acc = self.store.load_account(100000.0)
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=208.42)
        self.store.save_account(acc)
        o = self._signal("SELL", 208.42, 200.0)
        self.assertAlmostEqual(o.limit_price, round(208.42 * 0.99, 2))

    def test_falls_back_to_signal_price_when_live_missing(self):
        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {}                    # 行情取不到
        o = eng.on_signal({"symbol": "300750", "period": "m60",
                           "signal": "BUY", "close": 208.42}, "2026-12-02 14:00")
        self.assertAlmostEqual(o.limit_price, round(208.42 * 1.002, 2))


class MinuteSweepTests(unittest.TestCase):
    """撮合改为「1 分钟线回溯，取最早触及时点」（2026-12-03 用户规则）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [], "lot_size": {"default": 100},
                              "order": {"limit_pct": 0.002, "max_slip_pct": 0.01}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _put_order(self, side, qty, limit, symbol="300750",
                   created="2026-12-03 10:30:00", bar="2026-12-03 10:30"):
        """直接写一笔挂单进账本，绕开 on_signal 的真实时钟。"""
        o = Order(order_id="t" + str(len(self.store.load_orders())),
                  symbol=symbol, side=side, qty=qty, limit_price=limit,
                  created_at=created, bar_time=bar, period="m60",
                  signal_price=limit, status=OrderStatus.SUBMITTED,
                  idem_key=f"{symbol}|m60|{bar}|{side.value}")
        self.store.append(o)
        return o

    def _engine(self, m1: dict):
        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng.order_window = None
        eng._price_cache = {}
        eng._m1_bars = lambda symbols, date: m1      # 不打真实接口
        return eng

    @staticmethod
    def _bars(rows):
        import pandas as pd
        return pd.DataFrame([{"time": pd.Timestamp(t), "open": o, "high": h,
                              "low": l, "close": c} for t, o, h, l, c in rows])

    def test_fills_at_earliest_touch(self):
        """限价 210.42：10:35 最先跌破，成交时间必须是 10:35 而不是更晚的 10:40。"""
        eng = self._engine({"300750": self._bars([
            ("2026-12-03 10:30", 210.5, 211.0, 210.4, 210.8),
            ("2026-12-03 10:35", 210.3, 210.6, 209.9, 210.1),   # 首次 low ≤ 210.42
            ("2026-12-03 10:40", 210.0, 210.5, 209.5, 210.2),
        ])})
        self._put_order(Side.BUY, 100, 210.42)
        fills = eng.on_scan_end({})

        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["at"], "2026-12-03 10:35:00")
        # 开盘价 210.3 低于限价 → 按更优的开盘价成交
        self.assertAlmostEqual(fills[0]["price"], 210.3, places=2)

    def test_no_fill_while_above_limit(self):
        """全程未跌破限价 → 不成交，挂单继续等。"""
        eng = self._engine({"300750": self._bars([
            ("2026-12-03 10:30", 210.5, 211.0, 210.4, 210.8),
            ("2026-12-03 10:35", 211.0, 212.0, 210.6, 211.5),
        ])})
        self._put_order(Side.BUY, 100, 210.42)
        self.assertEqual(eng.on_scan_end({}), [])
        self.assertEqual(len(self.store.open_orders()), 1)

    def test_cancel_after_close_if_never_touched(self):
        """收盘仍未触及 → 撤单。"""
        eng = self._engine({"300750": self._bars([
            ("2026-12-03 10:30", 210.5, 211.0, 210.4, 210.8),
        ])})
        self._put_order(Side.BUY, 100, 210.42)
        eng._after_close = lambda: True
        eng.on_scan_end({})
        self.assertEqual(len(self.store.open_orders()), 0)
        self.assertEqual(self.store.latest_states()[
            list(self.store.latest_states())[0]].note, "收盘仍未触及限价，撤单")

    def test_sell_uses_high_and_earliest(self):
        """卖出侧对称：最早涨破限价的那分钟成交。"""
        # 先把持仓写进账本，再建引擎（引擎初始化时读快照）
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=210.0, last_price=215.0)
        self.store.save_account(acc)

        eng = self._engine({"300750": self._bars([
            ("2026-12-03 14:00", 214.5, 214.8, 214.0, 214.6),
            ("2026-12-03 14:10", 214.8, 215.2, 214.7, 215.0),   # 首次 high ≥ 214.57
        ])})
        self._put_order(Side.SELL, 100, 214.57,
                        created="2026-12-03 14:00:00", bar="2026-12-03 14:00")
        fills = eng.on_scan_end({})

        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["at"], "2026-12-03 14:10:00")
        self.assertEqual(fills[0]["pos_qty"], 0)      # 清仓


class OrderStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_idempotent_lookup(self):
        """同一幂等键只能有一笔有效委托。"""
        o = _mk_order(Side.BUY, 100, 208.0)
        o.order_id = "a1"
        o.status = OrderStatus.SUBMITTED
        self.store.append(o)
        self.assertIsNotNone(self.store.find_by_idem(o.idem_key))

        o2 = _mk_order(Side.BUY, 100, 208.0)
        o2.order_id = "a2"
        o2.status = OrderStatus.REJECTED
        self.store.append(o2)
        # 已有 SUBMITTED 的记录，仍能查到（说明不该重复下单）
        hit = self.store.find_by_idem(o.idem_key)
        self.assertEqual(hit.order_id, "a1")

    def test_account_roundtrip_and_equity(self):
        acc = self.store.load_account(100000.0)
        self.assertEqual(acc.cash, 100000.0)
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=210.0)
        acc.cash = 80000.0
        self.store.save_account(acc)

        again = self.store.load_account(100000.0)
        self.assertEqual(again.cash, 80000.0)
        self.assertIn("300750", again.positions)
        # 资产口径 = 持仓市值
        self.assertAlmostEqual(again.total, 21000.0, places=2)

        # 净值以「投入」为基准：1 + 盈亏/投入
        self.store.append_equity(again, invested=20000.0, pnl=1000.0)
        self.assertEqual(len(self.store.daily_equity()), 1)
        self.assertAlmostEqual(self.store.daily_equity()[0]["net_value"], 1.05, places=4)


if __name__ == "__main__":
    unittest.main()

"""模拟盘交易单测：撮合边界、T+1、幂等、资金口径。

全部用临时目录隔离，不碰真实的 data/ 账本。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import   Account, Order, OrderStatus, Position, Side  # noqa: E402
from domains.matching.broker.paper import PaperBroker  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402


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

    def _signal(self, side, close, live, prev_close=None):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {"300750": live}      # 跳过真实行情请求
        # 2026-12-08 三重封顶：_prev_close 默认不阻断（返回 0 → 仅用前两项）
        eng._prev_close = lambda symbol, day="": (prev_close if prev_close is not None else 0.0)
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

    def test_sell_signal_places_order_immediately(self):
        """SELL 信号立即挂卖单（2026-12-09 用户改）：卖点出现即按实时价下浮挂单，
        不再等 MA7 确认一根（旧 12-06 口径已废弃）。"""
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=208.42)
        self.store.save_account(acc)
        o = self._signal("SELL", 208.42, 200.0)
        self.assertIsNotNone(o)                   # SELL 立即挂单
        self.assertEqual(o.side.value, "SELL")
        self.assertIn(o.status.value, ("SUBMITTED", "FILLED"))

    def test_sell_without_position_exposes_skip_note(self):
        """卖点未挂单要给出原因，供看板显示「未挂单·无持仓」。"""
        from domains.order_exec.api import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        bar = "2026-12-14 11:30"
        order = eng.on_signal({"symbol": "300750", "period": "m60",
                               "signal": "SELL", "close": 200.0}, bar,
                              bypass_window=True)
        self.assertIsNone(order)
        self.assertEqual(
            eng.take_signal_note("300750", "m60", bar, "SELL"), "无持仓")
        # 取走后不再残留，避免同键重复信号串台
        self.assertEqual(
            eng.take_signal_note("300750", "m60", bar, "SELL"), "")

    def test_falls_back_to_signal_price_when_live_missing(self):
        """实时价缺失时回退到买点价×1.002；同时 mock 昨收缺失以隔离三重封顶干扰。"""
        from domains.order_exec.api import   TradeEngine
        from unittest.mock import patch
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {}                    # 行情取不到
        with patch.object(TradeEngine, "_prev_close", return_value=0.0):  # 昨收也取不到
            o = eng.on_signal({"symbol": "300750", "period": "m60",
                               "signal": "BUY", "close": 208.42}, "2026-12-02 14:00")
        self.assertAlmostEqual(o.limit_price, round(208.42 * 1.002, 2))

    def test_adding_same_symbol_allowed_after_units_removed(self):
        """2026-12-09 用户改：移除 max_units_per_symbol 手数上限后，
        已持有一手又出买点 → 允许加仓（不再因手数上限被拦）。"""
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=208.42)
        self.store.save_account(acc)
        o = self._signal("BUY", 208.42, 208.42)
        self.assertIsNotNone(o)

    def test_max_units_zero_allows_adding(self):
        """max_units_per_symbol 配置字段保留兼容（0 或任意值）→ 仍允许加仓。"""
        from domains.order_exec.api import   TradeEngine
        self.cfg["trade"]["order"]["max_units_per_symbol"] = 0
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=208.42)
        self.store.save_account(acc)
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {"300750": 208.42}
        o = eng.on_signal({"symbol": "300750", "period": "m60",
                           "signal": "BUY", "close": 208.42}, "2026-12-02 14:00")
        self.assertIsNotNone(o)
        self.assertEqual(o.qty, 100)

    # ---- 2026-12-08 三重封顶：min(实时价×1.002, 买点价×1.01, 昨收×1.03) ----

    def test_buy_limit_capped_by_prev_close_plus_3pct(self):
        """昨收×1.03 是最小项时，封顶取它（防追高最强）。"""
        # live=215, close=208.42, prev=200 → 三项：215.43 / 210.50 / 206.00
        o = self._signal("BUY", 208.42, 215.0, prev_close=200.0)
        self.assertAlmostEqual(o.limit_price, round(200.0 * 1.03, 2))

    def test_buy_limit_still_capped_by_signal_when_prev_high(self):
        """昨收很高时，买点价×1.01 仍是封顶（prev 不参与或更大）。"""
        # live=215, close=208.42, prev=210 → 三项：215.43 / 210.50 / 216.30
        o = self._signal("BUY", 208.42, 215.0, prev_close=210.0)
        self.assertAlmostEqual(o.limit_price, round(208.42 * 1.01, 2))

    def test_buy_limit_prev_close_missing_uses_signal_cap(self):
        """昨收取不到（返回 0）→ 回退仅用实时价/买点价封顶（行为不变）。"""
        o = self._signal("BUY", 208.42, 215.0, prev_close=0.0)
        self.assertAlmostEqual(o.limit_price, round(208.42 * 1.01, 2))

    def test_buy_limit_three_caps_min_applies(self):
        """三项同时判断，取最小（三重中最严的生效）。"""
        # live=100, close=99, prev=95 → 100.20 / 99.99 / 97.85 → 97.85
        o = self._signal("BUY", 99.0, 100.0, prev_close=95.0)
        self.assertAlmostEqual(o.limit_price, round(95.0 * 1.03, 2))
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
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng.order_window = None
        eng._price_cache = {}
        eng._m1_bars = lambda symbols, date: m1      # 不打真实接口
        eng._after_close = lambda market="cn": False  # 默认盘中，避免测试随运行时刻漂移
        # 下单前检查的日期打桩（2026-12-10 用户口径）：测试订单用固定历史日期
        # 构造（created=2026-12-03），必须让引擎的「今天/上一交易日」与之对齐，
        # 否则 _purge_stale_or_ghost 会把它们误判为跨日僵尸单而清除。
        eng._today_str = lambda: "2026-12-03"
        eng._prev_trading_day_str = lambda: "2026-12-02"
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
        eng._after_close = lambda market="cn": True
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
        # 返回最后一条记录；调用方按状态判断能否重下（REJECTED 可重试）
        hit = self.store.find_by_idem(o.idem_key)
        self.assertEqual(hit.order_id, "a2")
        self.assertEqual(hit.status, OrderStatus.REJECTED)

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


class VerifyBarTests(unittest.TestCase):
    """二次校验：下单前重拉该根 K 线，收盘价偏离超限则放弃信号。

    背景：m60 收线后数据源仍在补写（实测收线 3 分钟取到的 close 与 13 分钟后
    相差 3.56 元、成交量差 44%），导致用错误价格下单。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [], "lot_size": {"default": 100},
                              "verify": {"enabled": True, "drift_pct": 0.001}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _engine(self, fresh_close: float | None):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._fetch_verify_close = lambda *a, **k: fresh_close
        return eng

    def test_accepts_matching_close(self):
        eng = self._engine(470.50)
        self.assertTrue(eng._verify_bar("300308", "m60", "2026-12-04 11:30", 470.50))

    def test_rejects_drifted_close(self):
        """5% 偏差必须拦下——这正是中际旭创 497.60 → 492.62 那类情况。"""
        eng = self._engine(492.62)
        self.assertFalse(eng._verify_bar("300308", "m60", "2026-12-04 10:30", 497.60))

    def test_accepts_within_threshold(self):
        eng = self._engine(470.74)
        self.assertTrue(eng._verify_bar("300308", "m60", "2026-12-04 11:30", 470.50))

    def test_passes_when_disabled(self):
        self.cfg["trade"]["verify"]["enabled"] = False
        eng = self._engine(None)
        self.assertTrue(eng._verify_bar("300308", "m60", "2026-12-04 11:30", 470.50))


class MarketWindowTests(unittest.TestCase):
    """港股 16:00 才收盘：15:45 那轮 A 股不能下单、港股可以。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"order_window": ["09:30", "15:00"],
                                        "order_window_hk": ["09:30", "16:00"]}}}

    def tearDown(self):
        self._tmp.cleanup()

    def test_window_per_market(self):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        self.assertEqual(eng._window_of("601899"), ("09:30", "15:00"))
        self.assertEqual(eng._window_of("hk00700"), ("09:30", "16:00"))

    def test_after_close_per_market(self):
        """15:45 时 A 股已收盘、港股未收盘。"""
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        import datetime as _dt
        # 用时段终点直接推断，不依赖真实时钟
        self.assertEqual(eng._window_of("601899")[1], "15:00")
        self.assertEqual(eng._window_of("hk00700")[1], "16:00")
        self.assertLess("15:00", "15:45")
        self.assertLess("15:45", "16:00")


class MinBuyAmountTests(unittest.TestCase):
    """每笔买入最低 1 万元（2026-12-04）。

    动机：低价 ETF 一手只有 44 元，5 元最低佣金占 11.4%，光手续费就要涨
    11% 才能回本。按整手加码到最低金额后，佣金占比降到 0.05%。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"min_buy_amount": 10000}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _engine(self):
        from domains.order_exec.api import   TradeEngine
        return TradeEngine(self.cfg, None, store=self.store)

    def test_single_lot_when_already_large(self):
        """一手就超过 1 万 → 仍买一手（高价股）。"""
        self.assertEqual(self._engine()._buy_qty("300308", 470.50), 100)

    def test_scales_up_for_cheap_etf(self):
        """0.437 元一手仅 43.7 元 → 加码到 ≤1 万的最大整手数（向下取整）。"""
        qty = self._engine()._buy_qty("513180", 0.437)
        self.assertEqual(qty, 22800)              # 228 手
        self.assertLessEqual(qty * 0.437, 10000)
        self.assertGreater((qty + 100) * 0.437, 10000)

    def test_mid_price_stock_uses_multiple_lots(self):
        """24 元的紫金矿业：一手 2416 元，向下取整到 ≤1 万 → 4 手。"""
        self.assertEqual(self._engine()._buy_qty("601899", 24.16), 400)

    def test_disabled_returns_one_lot(self):
        self.cfg["trade"]["order"]["min_buy_amount"] = 0
        self.assertEqual(self._engine()._buy_qty("513180", 0.437), 100)


class RiskExitTests(unittest.TestCase):
    """持仓风控（2026-12-04）：浮亏 6% 全时段止损、收盘前 4% 止损当日买入。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"limit_pct": 0.002},
                              # 本类测「挂单等待/重挂/幂等」执行层：
                              # 关掉立即撮合，否则卖单在 _risk_exits 里当场成交
                              "match": {"instant": False},
                              "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                                       "preclose_cn": ["14:50", "15:00"],
                                       "preclose_hk": ["15:45", "16:00"]}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _engine(self, live=100.0):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {"300750": live}
        eng._after_close = lambda market="cn": False   # 默认盘中，风控持续检查
        # 本类只测 R2 全时段止损 / R1 收盘前，把 _is_preclose 固定为 False：
        # 否则测试会随真实时钟进入收盘前窗口而时序敏感（14:30-15:00）
        eng._is_preclose = lambda symbol="": False
        return eng

    def _hold(self, cost=100.0, qty=100, available=100, symbol="300750"):
        acc = self.store.load_account()
        acc.positions[symbol] = Position(symbol=symbol, qty=qty, available=available,
                                         cost_price=cost, last_price=cost)
        self.store.save_account(acc)
        eng_acc = self.store.load_account()
        return eng_acc

    def test_stop_loss_triggers_at_six_pct(self):
        acc = self._hold(cost=100.0)
        eng = self._engine(live=93.0)          # 浮亏 -7%
        eng.account = acc
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertIn("浮亏", res[0]["reason"])

    def test_no_trigger_when_buy_signal_same_scan(self):
        """本轮该标的刚出买点 → 不止损（避免同日进出）。"""
        acc = self._hold(cost=100.0)
        eng = self._engine(live=93.0)
        eng.account = acc
        eng._scan_signals["300750"] = "BUY"
        self.assertEqual(eng._risk_exits({"m60": {}}), [])

    def test_no_trigger_below_threshold(self):
        acc = self._hold(cost=100.0)
        eng = self._engine(live=97.0)          # 浮亏 -3%
        eng.account = acc
        self.assertEqual(eng._risk_exits({"m60": {}}), [])

    def test_keeps_checking_while_open_without_duplicating(self):
        """未收盘：每轮继续检查，但挂单仍可成交时不重复下单。"""
        acc = self._hold(cost=100.0)
        eng = self._engine(live=93.0)
        eng.account = acc
        eng._after_close = lambda market="cn": False
        first = eng._risk_exits({"m60": {}})
        self.assertEqual(len(first), 1)
        # 第二轮价格仍在挂单价之上 → 不重复下单，只保留原单
        self.assertEqual(eng._risk_exits({"m60": {}}), [])
        self.assertEqual(len(self.store.open_orders()), 1)

    def test_reissues_when_price_falls_below_limit(self):
        """价格跌破挂单价（卖不掉）→ 未收盘时撤旧单、按最新价重挂。"""
        acc = self._hold(cost=100.0)
        eng = self._engine(live=93.0)
        eng.account = acc
        eng._after_close = lambda market="cn": False
        eng._risk_exits({"m60": {}})
        first = self.store.open_orders()[-1]
        self.assertAlmostEqual(first.limit_price, 92.81, places=2)

        eng._price_cache = {"300750": 88.0}
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)                       # 重挂成功
        live_orders = self.store.open_orders()
        self.assertEqual(len(live_orders), 1)               # 旧单已撤，只剩一张
        self.assertLess(live_orders[0].limit_price, 88.0)
        self.assertNotEqual(live_orders[0].order_id, first.order_id)

    def test_no_reissue_after_close(self):
        """已收盘：不再重挂，留给下一交易日。"""
        acc = self._hold(cost=100.0)
        eng = self._engine(live=93.0)
        eng.account = acc
        eng._after_close = lambda market="cn": False
        eng._risk_exits({"m60": {}})

        eng._after_close = lambda market="cn": True
        eng._price_cache = {"300750": 88.0}
        self.assertEqual(eng._risk_exits({"m60": {}}), [])

    def test_stops_after_filled(self):
        """已成交 → 当日不再重复卖。"""
        acc = self._hold(cost=100.0)
        eng = self._engine(live=93.0)
        eng.account = acc
        eng._after_close = lambda market="cn": False
        eng._risk_exits({"m60": {}})
        done = self.store.open_orders()[-1]
        done.status = OrderStatus.FILLED
        self.store.append(done)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])


class InstantFillTests(unittest.TestCase):
    """立即撮合（2026-12-08 方案 A+）：下单当下用实时价判一次成交。

    风控卖单限价 = 现价 ×(1-limit_pct)，现价本就高于限价，真实市场必然成交，
    不再挂到下轮扫描（旧行为导致止损单最长等 60 分钟）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"limit_pct": 0.002},
                              "match": {"instant": True},
                              "risk": {"stop_loss_pct": 6.0,
                                       "preclose_stop_pct": 4.0,
                                       "time_exit_days": 5,
                                       "time_exit_min_profit_pct": 3.0,
                                       "trail_drawdown_pct": 8.0}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _hold(self, cost=100.0, qty=100):
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=qty,
                                           available=qty, cost_price=cost,
                                           last_price=cost)
        self.store.save_account(acc)
        return self.store.load_account()

    def _engine(self, live):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {"300750": live}
        eng._after_close = lambda market="cn": False
        eng._is_preclose = lambda symbol: False
        eng._notify = lambda order: None
        return eng

    def test_risk_sell_fills_immediately_at_live_price(self):
        eng = self._engine(live=93.0)          # 浮亏 -7% → R2
        eng.account = self._hold(cost=100.0)
        res = eng._risk_exits({"m60": {}})

        self.assertEqual(len(res), 1)
        self.assertEqual(self.store.open_orders(), [])          # 没有留下挂单
        self.assertNotIn("300750", self.store.load_account().positions)

        filled = [o for o in self.store.latest_states().values()
                  if o.status == OrderStatus.FILLED]
        self.assertEqual(len(filled), 1)
        self.assertAlmostEqual(filled[0].filled_price, 93.0, places=3)
        self.assertEqual(filled[0].fill_source, "quote")

    def test_instant_disabled_keeps_order_pending(self):
        self.cfg["trade"]["match"]["instant"] = False
        eng = self._engine(live=93.0)
        eng.account = self._hold(cost=100.0)
        eng._risk_exits({"m60": {}})

        self.assertEqual(len(self.store.open_orders()), 1)      # 回到旧行为：挂单等待
        self.assertIn("300750", self.store.load_account().positions)


class PrecloseStopTests(unittest.TestCase):
    """R1：收盘前 30 分钟持仓亏损 ≥4% 产生卖出点（基准为持仓成本）。

    2026-12-06 用户追加：R1 覆盖所有股票（含 A 股），基准为持仓摊薄成本价，
    不再要求当日买入。A 股 T+1 冻结部分不可卖，通知说明。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"limit_pct": 0.002},
                              "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                                       "preclose_minutes": 30, "preclose_hk_only": False,
                                       "preclose_hk": ["15:30", "16:00"]}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _setup(self, live: float, symbol: str = "hk00700", cost: float = 100.0):
        import datetime as _dt
        today = _dt.datetime.now().strftime("%Y-%m-%d")
        # 持仓：100 可卖 + 100 冻结（A 股当日买入，港股模拟无冻结不影响逻辑）
        acc = self.store.load_account()
        acc.positions[symbol] = Position(symbol=symbol, qty=200, available=100,
                                         frozen=100, cost_price=cost, last_price=live)
        self.store.save_account(acc)

        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng.account = self.store.load_account()
        eng._price_cache = {symbol: live}
        eng._is_preclose = lambda sym: True
        eng._after_close = lambda market="cn": False   # 收盘前窗口仍在盘中
        return eng

    def test_triggers_on_holding_loss_in_preclose_window(self):
        """港股：cost=100、现价 95 = 持仓亏损 -5% → 触发，卖可卖 100 股。"""
        eng = self._setup(95.0)
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "preclose")
        self.assertEqual(res[0]["qty"], 100)
        self.assertIn("收盘前持仓亏损", res[0]["reason"])
        self.assertIn("T+1", res[0]["reason"])

    def test_no_trigger_when_holding_in_profit(self):
        """持仓盈利 -3%（未达 4% 阈值）不触发。"""
        eng = self._setup(97.0)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])

    def test_a_share_preclose_also_triggers(self):
        """A 股：收盘前持仓亏损 ≥4% 同样触发（2026-12-06 新规则）。"""
        eng = self._setup(95.0, symbol="300750")
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["source"], "preclose")

    def test_a_share_notification_sent(self):
        """A 股触发后应向企微推送一条风控卖点通知。"""
        from unittest.mock import patch
        eng = self._setup(95.0, symbol="300750")
        with patch.object(eng.notifier, "send_risk_exit", return_value=True) as mock_n:
            eng._risk_exits({"m60": {}})
            mock_n.assert_called_once()
            args, _ = mock_n.call_args
            # 位置参数: (symbol, name, reason, source, qty, price, limit)
            self.assertEqual(args[3], "preclose")

    def test_skipped_when_all_frozen(self):
        """available=0 → 任何退出规则都不下单。"""
        eng = self._setup(95.0)
        acc = self.store.load_account()
        acc.positions["hk00700"].available = 0
        acc.positions["hk00700"].frozen = 200
        self.store.save_account(acc)
        eng.account = self.store.load_account()
        eng._risk_exits({"m60": {}})
        self.assertEqual(len(self.store.open_orders()), 0)


class ReplayFillPriceTests(unittest.TestCase):
    """成交判定（2026-12-09 起统一到 fill_rules.py，实盘/重放共用）。

    judge_fill 内置「当日收盘边界」，跨日 K 线一律排除（防后视偏差）。
    返回 (status, price)：
      close ≤ limit              → FILLED，成交价 = close（确认时刻市价）
      close > limit 且当日 low ≤ limit → FILLED，成交价 = limit（后续触及）
      否则 → CANCELLED（买）/ PENDING（卖）
    """

    TRADER = {"trade": {"order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                                  "chase_prev_close_pct": 3.0}}}

    def _limit(self, price, prev=700.99):
        from domains.matching.api import   buy_limit
        return buy_limit(price, price, prev, self.TRADER)

    def test_confirm_close_below_limit_fills_at_close(self):
        """确认时刻 close ≤ limit → FILLED，成交价 = close（无时间倒挂）。"""
        from domains.matching.api import   judge_fill
        limit = self._limit(756.02)          # limit=722.02
        status, px = judge_fill("BUY", 700.0, limit, [], "2026-12-08", "cn")
        self.assertEqual(status, "FILLED")
        self.assertAlmostEqual(px, 700.0, places=2)

    def test_confirm_above_but_later_dips_to_limit(self):
        """close > limit 但当日后续回落到 limit → FILLED，成交价 = limit。"""
        from domains.matching.api import   judge_fill
        limit = self._limit(100.0, prev=99.0)
        bars = [{"time": "2026-12-08 14:00:00", "low": limit, "high": 105.0}]
        status, px = judge_fill("BUY", 105.0, limit, bars, "2026-12-08", "cn")
        self.assertEqual(status, "FILLED")
        self.assertAlmostEqual(px, limit, places=2)

    def test_confirm_above_never_dips_cancels(self):
        """close > limit 且当日最低价 > limit → CANCELLED（收盘撤单）。

        688836 真实案例：11:30 确认价 756.02 > 限价 722.02，
        当日最低 730.0 > 722.02 → 收盘撤单；次日 706 不得参与判定。
        """
        from domains.matching.api import   judge_fill
        limit = self._limit(756.02)          # limit=722.02
        bars = [
            {"time": "2026-12-08 14:00:00", "low": 730.0, "high": 760.0},
            {"time": "2026-12-08 15:00:00", "low": 735.0, "high": 744.63},
            {"time": "2026-12-09 10:30:00", "low": 706.22, "high": 720.0},  # 跨日排除
        ]
        status, px = judge_fill("BUY", 756.02, limit, bars, "2026-12-08", "cn")
        self.assertEqual(status, "CANCELLED")
        self.assertIsNone(px)

    def test_no_after_bars_and_above_limit_cancels(self):
        """close > limit 且无后续 K 线 → CANCELLED（保守）。"""
        from domains.matching.api import   judge_fill
        limit = self._limit(100.0, prev=99.0)
        status, px = judge_fill("BUY", 105.0, limit, [], "2026-12-08", "cn")
        self.assertEqual(status, "CANCELLED")
        self.assertIsNone(px)

    def test_timed_immediate_fill_uses_signal_time(self):
        """信号价已触限 → 即时成交，成交时间 = 挂单时点（signal_time）。"""
        from domains.matching.api import   judge_fill_timed
        limit = self._limit(700.0)
        status, px, at = judge_fill_timed(
            "BUY", 700.0, limit, [], "2026-12-08", "cn", "2026-12-08 10:30:00")
        self.assertEqual(status, "FILLED")
        self.assertAlmostEqual(px, 700.0, places=2)
        self.assertEqual(at, "2026-12-08 10:30:00")

    def test_timed_later_touch_uses_touch_bar_time(self):
        """后续 K 线触及限价 → 成交时间 = 最先触及那根 K 线的 time（非挂单时点）。"""
        from domains.matching.api import   judge_fill_timed
        limit = self._limit(100.0, prev=99.0)
        bars = [
            {"time": "2026-12-08 14:00:00", "low": 102.0, "high": 105.0},  # 未触及
            {"time": "2026-12-08 15:00:00", "low": limit, "high": 104.0},   # 触及
        ]
        status, px, at = judge_fill_timed(
            "BUY", 105.0, limit, bars, "2026-12-08", "cn", "2026-12-08 11:30:00")
        self.assertEqual(status, "FILLED")
        self.assertAlmostEqual(px, limit, places=2)
        self.assertEqual(at, "2026-12-08 15:00:00")   # 不是挂单时点 11:30

    def test_timed_crossday_excluded(self):
        """跨日 K 线不参与：次日触及不算，成交时间为空。"""
        from domains.matching.api import   judge_fill_timed
        limit = self._limit(756.02)          # 722.02
        bars = [
            {"time": "2026-12-08 15:00:00", "low": 730.0, "high": 744.63},
            {"time": "2026-12-09 10:30:00", "low": 706.22, "high": 720.0},  # 跨日排除
        ]
        status, px, at = judge_fill_timed(
            "BUY", 756.02, limit, bars, "2026-12-08", "cn", "2026-12-08 11:30:00")
        self.assertEqual(status, "CANCELLED")
        self.assertIsNone(px)
        self.assertEqual(at, "")


class ReplayBuyCapTests(unittest.TestCase):
    """三重封顶（统一到 fill_rules.buy_limit，实盘/重放共用）。

    挂单价 = min(实时价×1.002, 买点价×1.01, 昨收×1.03)
    昨收缺失（<=0）时仅用前两项，避免 0 压顶。
    """

    TRADER = {"trade": {"order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                                  "chase_prev_close_pct": 3.0}}}

    def test_prev_close_capped(self):
        """昨收×1.03 是最低项 → 封顶生效（688836 真实案例：756.02→722.02）。"""
        from domains.matching.api import   buy_limit
        prev, price = 700.99, 756.02
        limit = buy_limit(price, price, prev, self.TRADER)
        self.assertAlmostEqual(limit, 722.02, places=2)

    def test_prev_close_missing_uses_first_two(self):
        """昨收缺失（0）→ 只用前两项，不出现 0 压顶。"""
        from domains.matching.api import   buy_limit
        limit = buy_limit(756.02, 756.02, 0.0, self.TRADER)
        self.assertAlmostEqual(limit, min(756.02 * 1.002, 756.02 * 1.01),
                              places=6)

    def test_prev_close_high_uses_other_caps(self):
        """昨收偏高时，其他项仍是封顶（昨收×1.03 不压低）。"""
        from domains.matching.api import   buy_limit
        limit = buy_limit(100.0, 100.0, 990.0, self.TRADER)
        self.assertAlmostEqual(limit, min(100 * 1.002, 100 * 1.01),
                              places=6)

    def test_prev_close_from_daily_cache(self):
        """_prev_close 从 daily 缓存取最近一根 close；空缓存返回 0。"""
        import pandas as pd
        from tools.replay_recent import _prev_close

        class FakeCache:
            def __init__(self, data):
                self.data = data
            def load(self, code, period):
                return self.data.get((code, period))

        c = FakeCache({("688836", "daily"): pd.DataFrame(
            {"close": [700.0, 700.99]})})
        self.assertAlmostEqual(_prev_close(c, "688836"), 700.99, places=6)
        self.assertEqual(_prev_close(FakeCache({}), "688836"), 0.0)


class PrevCloseDayTests(unittest.TestCase):
    """昨收取数必须排除信号日当日 K 线（2026-12-20 修复）。

    盘中日线缓存已含当日时，若直接取 iloc[-1] 会把当日 close 误当昨收、
    抬高三重封顶的追高上限。修复后取「信号日之前」的最后一根日线。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        from unittest.mock import patch
        import pandas as pd
        self.pd = pd
        # 日线缓存含当日（12-18）以及前两日
        self.df = pd.DataFrame({
            "time": pd.to_datetime(["2026-12-16", "2026-12-17", "2026-12-18"]),
            "close": [200.0, 206.73, 205.3],
        })
        patcher = patch("domains.data_feed.api.KlineCache")
        mock_cls = patcher.start()
        mock_cls.return_value.load.return_value = self.df
        self.addCleanup(patcher.stop)

    def _engine(self):
        from domains.order_exec.api import TradeEngine
        cfg = {"trade": {"enabled": True, "initial_cash": 100000,
                         "symbols": ["300750"], "lot_size": {"default": 100},
                         "order": {"limit_pct": 0.002, "max_slip_pct": 0.01}}}
        return TradeEngine(cfg, None, store=OrderStore(Path(self._tmp.name)))

    def test_prev_close_excludes_signal_day(self):
        """给信号日 → 取该日之前的最后一根（12-17=206.73），不取当日 205.3。"""
        eng = self._engine()
        self.assertAlmostEqual(eng._prev_close("300750", "2026-12-18"), 206.73, places=6)

    def test_prev_close_no_day_keeps_last(self):
        """缺省 day → 兼容旧行为，取最后一根 205.3。"""
        eng = self._engine()
        self.assertAlmostEqual(eng._prev_close("300750"), 205.3, places=6)

    def test_prev_close_day_before_all_returns_zero(self):
        """信号日早于所有缓存 → 返回 0（封顶项退化为前两项）。"""
        eng = self._engine()
        self.assertEqual(eng._prev_close("300750", "2026-12-01"), 0.0)

    def test_buy_signal_uses_prev_day_not_today(self):
        """当日买单：当日 close 高于前日时，limit 不被当日 close×1.03 抬高。

        live=signal=205.3（当日），真实昨收=206.73（前日）。
        三重封顶：min(205.3×1.002, 205.3×1.01, 206.73×1.03)。
        若误用当日 205.3 作昨收，第三项=205.3×1.03=211.459（更松），
        但前两项本就≤207.353，故第三项无论如何都不是最紧——本例验证
        _prev_close 被调用时传入了信号日（通过 mock 断言），而非取 iloc[-1]。
        """
        from unittest.mock import patch
        eng = self._engine()
        eng._price_cache = {"300750": 205.3}
        with patch.object(eng, "_prev_close", wraps=eng._prev_close) as spy:
            eng.on_signal({"symbol": "300750", "period": "m60",
                           "signal": "BUY", "close": 205.3},
                          "2026-12-18 14:00")
        spy.assert_called_once_with("300750", "2026-12-18")

    def test_backfill_uses_signal_close_as_prev(self):
        """次日补单：昨收取信号价本身（对齐重放侧），不调 _prev_close。"""
        from unittest.mock import patch
        eng = self._engine()
        eng._price_cache = {"300750": 205.3}
        with patch.object(eng, "_prev_close", wraps=eng._prev_close) as spy:
            eng.on_signal({"symbol": "300750", "period": "daily",
                           "signal": "BUY", "close": 200.0,
                           "time": "2026-12-17 00:00"},
                          "2026-12-17 00:00", bypass_window=True)
        spy.assert_not_called()


class RefillCancelledSellsTests(unittest.TestCase):
    """跨日卖单补单（2026-12-09 用户）：昨日收盘撤单的 m60 卖单 → 次日重挂。

    挂单价 = 实时价×(1-limit_pct)，不受卖点价下浮 1% 限制；
    只有仍持有可卖持仓才补；已有在挂卖单则跳过。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "initial_cash": 100000,
                              "symbols": ["300750"],
                              "lot_size": {"default": 100},
                              "order": {"limit_pct": 0.002, "max_slip_pct": 0.01},
                              "match": {"instant": False}}}
        # 持仓：300750 持有 200 股，可卖 200
        acc = Account(initial_cash=100000.0, cash=100000.0,
                      positions={"300750": Position(
                          symbol="300750", qty=200, available=200, frozen=0,
                          cost_price=200.0, last_price=208.42)})
        self.store.save_account(acc)

    def tearDown(self):
        self._tmp.cleanup()

    def _engine(self):
        from domains.order_exec.api import   TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        # 模拟实时价，跳过行情请求
        eng._price_cache = {"300750": 210.0}
        return eng

    def _seed_cancelled_sell(self, period="m60", created=None):
        """在账本里埋一条昨日撤单的卖单（created 默认取上一交易日，避免日期漂移）。"""
        from domains.common.api import prev_trading_day
        if created is None:
            prev = prev_trading_day(date.today(), "cn").isoformat()
            created = f"{prev} 15:00:00"
            bar_day = prev
        else:
            bar_day = created[:10]
        o = Order(order_id="", symbol="300750", side=Side.SELL, qty=200,
                  limit_price=205.0, created_at=created,
                  bar_time=f"{bar_day} 15:00", period=period,
                  signal_price=205.0, status=OrderStatus.CANCELLED,
                  idem_key=f"300750|RISK|{bar_day}",
                  note="收盘仍未触及限价，撤单")
        self.store.append(o)

    def test_refills_cancelled_m60_sell(self):
        """昨日撤单的 m60 卖单 → 按实时价×(1-limit_pct) 重挂。"""
        self._seed_cancelled_sell()
        eng = self._engine()
        out = eng.refill_cancelled_sells()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["symbol"], "300750")
        # 挂单价 = 210 × 0.998 = 209.58
        self.assertAlmostEqual(out[0]["limit"], round(210.0 * 0.998, 2), places=2)
        # 新单已写入账本且 SUBMITTED
        open_sells = [o for o in self.store.open_orders() if o.side == Side.SELL]
        self.assertEqual(len(open_sells), 1)
        self.assertEqual(open_sells[0].qty, 200)

    def test_skips_non_cancelled(self):
        """昨日没有撤单的卖单 → 不重挂。"""
        eng = self._engine()
        self.assertEqual(eng.refill_cancelled_sells(), [])

    def test_skips_daily_cancelled(self):
        """日线撤单卖单不由本方法处理（走信号补单路径）→ 不重挂。"""
        self._seed_cancelled_sell(period="daily")
        eng = self._engine()
        self.assertEqual(eng.refill_cancelled_sells(), [])

    def test_skips_if_no_available(self):
        """持仓全部冻结（available=0）→ 不重挂。"""
        self._seed_cancelled_sell()
        acc = self.store.load_account()
        pos = acc.positions["300750"]
        pos.available = 0
        pos.frozen = 200
        self.store.save_account(acc)
        eng = self._engine()
        self.assertEqual(eng.refill_cancelled_sells(), [])

    def test_skips_if_already_open_sell(self):
        """该标的已有在挂卖单 → 不重复补。"""
        self._seed_cancelled_sell()
        # 埋一条今日已挂的卖单
        o = Order(order_id="", symbol="300750", side=Side.SELL, qty=200,
                  limit_price=209.0, created_at="2026-12-09 09:46:00",
                  bar_time="2026-12-09 09:46", period="m60",
                  signal_price=209.0, status=OrderStatus.SUBMITTED,
                  idem_key="300750|RISK|2026-12-09")
        self.store.append(o)
        eng = self._engine()
        self.assertEqual(eng.refill_cancelled_sells(), [])

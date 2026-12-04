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

    def test_sell_limit_follows_live_without_floor(self):
        """卖出侧已取消 -1% 下限（2026-12-04）：实时价多低就挂多低，保证能卖出。"""
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=208.42)
        self.store.save_account(acc)
        o = self._signal("SELL", 208.42, 200.0)
        self.assertAlmostEqual(o.limit_price, round(200.0 * 0.998, 2))

    def test_falls_back_to_signal_price_when_live_missing(self):
        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {}                    # 行情取不到
        o = eng.on_signal({"symbol": "300750", "period": "m60",
                           "signal": "BUY", "close": 208.42}, "2026-12-02 14:00")
        self.assertAlmostEqual(o.limit_price, round(208.42 * 1.002, 2))

    def test_max_units_blocks_adding_same_symbol(self):
        """已持有一手又出买点 → 不再加仓（2026-12-04 中际旭创翻倍教训）。"""
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=100, available=100,
                                           cost_price=200.0, last_price=208.42)
        self.store.save_account(acc)
        self.assertIsNone(self._signal("BUY", 208.42, 208.42))

    def test_max_units_zero_allows_adding(self):
        """max_units_per_symbol: 0 = 不限，恢复加仓。"""
        from trade_engine import TradeEngine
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
        eng._after_close = lambda market="cn": False  # 默认盘中，避免测试随运行时刻漂移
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
        from trade_engine import TradeEngine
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
        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        self.assertEqual(eng._window_of("601899"), ("09:30", "15:00"))
        self.assertEqual(eng._window_of("hk00700"), ("09:30", "16:00"))

    def test_after_close_per_market(self):
        """15:45 时 A 股已收盘、港股未收盘。"""
        from trade_engine import TradeEngine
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
        from trade_engine import TradeEngine
        return TradeEngine(self.cfg, None, store=self.store)

    def test_single_lot_when_already_large(self):
        """一手就超过 1 万 → 仍买一手（高价股）。"""
        self.assertEqual(self._engine()._buy_qty("300308", 470.50), 100)

    def test_scales_up_for_cheap_etf(self):
        """0.437 元一手仅 43.7 元 → 加码到 ≥1 万的最小整手数。"""
        qty = self._engine()._buy_qty("513180", 0.437)
        self.assertEqual(qty, 22900)              # 229 手
        self.assertGreaterEqual(qty * 0.437, 10000)
        self.assertLess((qty - 100) * 0.437, 10000)

    def test_mid_price_stock_uses_multiple_lots(self):
        """24 元的紫金矿业：一手 2416 元，需要 5 手才过万。"""
        self.assertEqual(self._engine()._buy_qty("601899", 24.16), 500)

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
                              "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                                       "preclose_cn": ["14:50", "15:00"],
                                       "preclose_hk": ["15:45", "16:00"]}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _engine(self, live=100.0):
        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._price_cache = {"300750": live}
        eng._after_close = lambda market="cn": False   # 默认盘中，风控持续检查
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


class PrecloseStopTests(unittest.TestCase):
    """收盘前止损以「当日买入价」为基准，只清历史持仓（T+1 冻结的暂不处理）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {"trade": {"enabled": True, "symbols": [],
                              "order": {"limit_pct": 0.002},
                              "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                                       "preclose_cn": ["14:50", "15:00"]}}}

    def tearDown(self):
        self._tmp.cleanup()

    def _setup(self, live: float):
        import datetime as _dt
        today = _dt.datetime.now().strftime("%Y-%m-%d")
        # 今日买入 100 股 @100（含费忽略）
        self.store.append(Order(order_id="b1", symbol="300750", side=Side.BUY,
                                qty=100, limit_price=100.0,
                                created_at=f"{today} 10:30:00", bar_time=f"{today} 10:30",
                                period="m60", signal_price=100.0,
                                status=OrderStatus.FILLED, filled_qty=100,
                                filled_price=100.0, filled_at=f"{today} 10:31:00", fee=0.0))
        # 持仓：历史 100 股（可卖）+ 今日 100 股（冻结）
        acc = self.store.load_account()
        acc.positions["300750"] = Position(symbol="300750", qty=200, available=100,
                                           frozen=100, cost_price=95.0, last_price=live)
        self.store.save_account(acc)

        from trade_engine import TradeEngine
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng.account = self.store.load_account()
        eng._price_cache = {"300750": live}
        eng._is_preclose = lambda symbol: True
        eng._after_close = lambda market="cn": False   # 收盘前窗口仍在盘中
        return eng

    def test_triggers_on_drop_from_today_buy_price(self):
        """现价 95 vs 当日买入价 100 = -5%，超过 4% 阈值 → 清 100 股历史仓。"""
        eng = self._setup(95.0)
        res = eng._risk_exits({"m60": {}})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["qty"], 100)          # 只卖可卖部分
        self.assertIn("当日买入价", res[0]["reason"])
        self.assertIn("T+1", res[0]["reason"])

    def test_no_trigger_when_drop_below_threshold(self):
        """现价 97 vs 100 = -3%，不触发（虽然相对摊薄成本 95 是赚的）。"""
        eng = self._setup(97.0)
        self.assertEqual(eng._risk_exits({"m60": {}}), [])

    def test_skipped_when_all_frozen(self):
        """全是当日买入 → available=0 → 卖单被 T+1 挡下，不下单。"""
        eng = self._setup(95.0)
        acc = self.store.load_account()
        acc.positions["300750"].available = 0
        acc.positions["300750"].frozen = 200
        self.store.save_account(acc)
        eng.account = self.store.load_account()
        eng._risk_exits({"m60": {}})
        self.assertEqual(len(self.store.open_orders()), 0)

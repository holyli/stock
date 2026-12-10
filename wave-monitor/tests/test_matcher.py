"""统一撮合单测（2026-12-08 改：交易时间内有挂单即每 interval_seconds 撮一次）。

覆盖：实时价成交判定、统一 interval_seconds 到期、收盘前不再加速、
卖单重挂上限、收盘撤单、幂等不重复成交、无挂单 0 请求。

全部用临时目录隔离，不碰真实 data/ 账本；实时价一律注入，不请求行情接口。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import   Order, OrderStatus, Position, Side  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402
from domains.order_exec.api import   TradeEngine  # noqa: E402

SYMBOL = "300750"


def _ago(seconds: int) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _mk_order(side: Side, qty: int, limit: float, *,
              created: str | None = None, symbol: str = SYMBOL,
              attempts: int = 0, last_match_at: str = "",
              refill_count: int = 0) -> Order:
    created = created or _ago(120)
    return Order(order_id="", symbol=symbol, side=side, qty=qty,
                 limit_price=limit, created_at=created,
                 bar_time=created[:16], period="m60", signal_price=limit,
                 idem_key=(f"{symbol}|RISK|{created[:10]}" if side == Side.SELL
                           else f"{symbol}|m60|{created[:16]}|BUY"),
                 match_attempts=attempts, last_match_at=last_match_at,
                 refill_count=refill_count)


class MatcherTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {
            "trade": {
                "enabled": True, "symbols": [],
                "order": {"limit_pct": 0.002},
                "match": {"enabled": True, "instant": True,
                          "interval_seconds": 300,
                          "max_refill": 3,
                          "window": ["00:00", "23:59"]},
                "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                         "preclose_minutes": 30, "time_exit_days": 5,
                         "time_exit_min_profit_pct": 3.0,
                         "trail_drawdown_pct": 8.0},
            }
        }
        self.live: dict[str, float] = {}
        self.calls = 0

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------ 工具

    def _hold(self, qty: int = 200, cost: float = 213.43) -> None:
        acc = self.store.load_account()
        acc.positions[SYMBOL] = Position(symbol=SYMBOL, qty=qty, available=qty,
                                         cost_price=cost, last_price=cost)
        self.store.save_account(acc)

    def _engine(self, *, closed: bool = False, preclose: bool = False) -> TradeEngine:
        eng = TradeEngine(self.cfg, None, store=self.store)

        def _prices(extra=None):
            self.calls += 1
            return dict(self.live)

        eng._live_prices = _prices
        eng._notify = lambda order: None
        eng._after_close = lambda market="cn": closed
        eng._is_preclose = lambda symbol: preclose
        return eng

    def _submit(self, eng: TradeEngine, order: Order) -> Order:
        order = eng.broker.submit(order)
        eng.store.append(order)
        return order

    def _reload(self, order: Order) -> Order:
        """撮合读的是账本里的副本，断言必须重新加载，不能看提交时的内存对象。"""
        return self.store.latest_states()[order.order_id]

    # ------------------------------------------------------------ 成交判定

    def test_sell_fills_at_live_when_price_above_limit(self):
        """卖单市价 208 ≥ 限价 200.01 → 按实时价成交。"""
        self._hold()
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.SELL, 200, 200.01))
        self.live = {SYMBOL: 208.0}

        res = eng.run_matcher()

        self.assertEqual(len(res["fills"]), 1)
        got = self._reload(o)
        self.assertEqual(got.status, OrderStatus.FILLED)
        self.assertAlmostEqual(got.filled_price, 208.0, places=3)
        self.assertEqual(got.fill_source, "quote")
        self.assertNotIn(SYMBOL, eng.account.positions)      # 清仓

    def test_buy_fills_at_live_when_price_below_limit(self):
        """买单市价 199 ≤ 限价 200.5 → 按实时价成交（比限价更省）。"""
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.BUY, 100, 200.5))
        self.live = {SYMBOL: 199.0}

        eng.run_matcher()

        got = self._reload(o)
        self.assertEqual(got.status, OrderStatus.FILLED)
        self.assertAlmostEqual(got.filled_price, 199.0, places=3)

    def test_buy_not_hit_keeps_order_and_counts_attempt(self):
        """买单市价 201 > 限价 200 → 不成交，只记一次尝试。"""
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.BUY, 100, 200.0))
        self.live = {SYMBOL: 201.0}

        res = eng.run_matcher()

        self.assertEqual(res["fills"], [])
        got = self._reload(o)
        self.assertEqual(got.status, OrderStatus.SUBMITTED)
        self.assertEqual(got.match_attempts, 1)
        self.assertTrue(got.last_match_at)

    # ------------------------------------------------------------ 到期节奏

    def test_first_attempt_due_immediately(self):
        """从未尝试过的单（attempts=0）首个 tick 就到期撮合（含跨日挂单）。"""
        eng = self._engine()
        # created 刚刚（< 1 秒）——旧逻辑会因 age < 60 跳过，新逻辑 attempts=0 直接到期
        order = _mk_order(Side.BUY, 100, 200.0, created=_ago(2))
        self.assertTrue(eng._due_for_match(order, datetime.now()))

        # 跨日挂单（daily 18:30 挂，次日开盘 tick）
        order2 = _mk_order(Side.BUY, 100, 200.0, created=_ago(3600 * 14))
        self.assertTrue(eng._due_for_match(order2, datetime.now()))

    def test_second_attempt_waits_full_interval(self):
        """已尝试 1 次，距上次 < interval_seconds → 不到期；≥ interval → 到期。"""
        eng = self._engine()
        order = _mk_order(Side.BUY, 100, 200.0, created=_ago(900),
                          attempts=1, last_match_at=_ago(299))
        self.assertFalse(eng._due_for_match(order, datetime.now()))
        order.last_match_at = _ago(300)
        self.assertTrue(eng._due_for_match(order, datetime.now()))

    def test_unified_interval_ignores_preclose_state(self):
        """统一节奏：收盘前窗口内不再加速——attempts>=2 仍按 interval_seconds 到期。"""
        eng = self._engine(preclose=True)
        order = _mk_order(Side.BUY, 100, 200.0, created=_ago(900),
                          attempts=2, last_match_at=_ago(299))
        # 收盘前，但距上次 < 300s → 不到期（不再是每分钟密集撮合）
        self.assertFalse(eng._due_for_match(order, datetime.now()))
        # 距上次 >= 300s → 到期
        order.last_match_at = _ago(300)
        self.assertTrue(eng._due_for_match(order, datetime.now()))

    # ------------------------------------------------------------ 重挂与撤单

    def test_sell_refills_when_price_below_limit(self):
        """卖单市价 199 < 限价 200.01 → 卖不掉，撤单按最新价重挂。"""
        self._hold()
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.SELL, 200, 200.01))
        self.live = {SYMBOL: 199.0}

        res = eng.run_matcher()

        self.assertEqual(res["refills"], [o.order_id])
        got = self._reload(o)
        self.assertEqual(got.status, OrderStatus.SUBMITTED)
        self.assertEqual(got.refill_count, 1)
        self.assertAlmostEqual(got.limit_price, round(199.0 * 0.998, 2), places=3)
        self.assertEqual(got.match_attempts, 0)

    def test_refill_stops_at_max(self):
        self._hold()
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.SELL, 200, 200.01, refill_count=3))
        self.live = {SYMBOL: 199.0}

        res = eng.run_matcher()

        self.assertEqual(res["refills"], [])
        got = self._reload(o)
        self.assertEqual(got.status, OrderStatus.SUBMITTED)
        self.assertAlmostEqual(got.limit_price, 200.01, places=3)

    def test_cancel_after_close(self):
        self._hold()
        eng = self._engine(closed=True)
        o = self._submit(eng, _mk_order(Side.SELL, 200, 200.01))
        self.live = {SYMBOL: 208.0}

        res = eng.run_matcher()

        self.assertEqual(res["cancels"], [o.order_id])
        got = self._reload(o)
        self.assertEqual(got.status, OrderStatus.CANCELLED)
        self.assertEqual(got.filled_qty, 0)

    # ------------------------------------------------------------ 幂等与成本

    def test_filled_order_not_matched_twice(self):
        """已成交订单不再出现在挂单里，账本股数不重复变化。"""
        self._hold(qty=200)
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.SELL, 200, 200.01))
        self.live = {SYMBOL: 208.0}
        eng.run_matcher()

        res2 = eng.run_matcher()

        self.assertEqual(res2["fills"], [])
        self.assertEqual(res2["requests"], 0)
        self.assertEqual(self._reload(o).filled_qty, 200)
        self.assertNotIn(SYMBOL, eng.account.positions)

    def test_no_orders_no_request(self):
        """没有挂单时一次行情请求都不发。"""
        eng = self._engine()
        res = eng.run_matcher()
        self.assertEqual(res["requests"], 0)
        self.assertEqual(self.calls, 0)

    def test_instant_fill_helper_rejects_terminal_order(self):
        """apply_fill 无幂等保护，_try_fill_live 必须自己挡住终态订单。"""
        self._hold()
        eng = self._engine()
        o = self._submit(eng, _mk_order(Side.SELL, 200, 200.01))
        o.status = OrderStatus.CANCELLED
        self.assertFalse(eng._try_fill_live(o, 208.0))
        self.assertEqual(o.status, OrderStatus.CANCELLED)


class PurgeStaleOrGhostTests(unittest.TestCase):
    """下单前检查（2026-12-10 用户口径）：僵尸挂单 / 无持仓幽灵卖单清除。

    覆盖两条约束：
    1. 非上一交易日产生的挂单 → 撤单清除（11-25 僵尸单在 12-10 被唤醒成交的根源）。
    2. 当前无持仓的卖单 → 撤单不挂（凭空卖出虚增现金的根源）。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))
        self.cfg = {
            "trade": {
                "enabled": True, "symbols": [],
                "order": {"limit_pct": 0.002},
                "match": {"enabled": True, "instant": False,
                          "interval_seconds": 300, "max_refill": 3,
                          "window": ["00:00", "23:59"]},
            }
        }
        self.live: dict[str, float] = {}

    def tearDown(self):
        self._tmp.cleanup()

    def _engine(self) -> TradeEngine:
        eng = TradeEngine(self.cfg, None, store=self.store)
        eng._live_prices = lambda extra=None: dict(self.live)
        eng._notify = lambda order: None
        eng._after_close = lambda market="cn": False
        eng._is_preclose = lambda symbol: False
        # 日期打桩：今天 12-10、上一交易日 12-09，模拟真实运行日
        eng._today_str = lambda: "2026-12-10"
        eng._prev_trading_day_str = lambda: "2026-12-09"
        return eng

    def _submit(self, eng: TradeEngine, order: Order) -> Order:
        order = eng.broker.submit(order)
        eng.store.append(order)
        return order

    def _mk(self, side, qty, limit, created, *, symbol=SYMBOL) -> Order:
        return Order(order_id="", symbol=symbol, side=side, qty=qty,
                     limit_price=limit, created_at=created,
                     bar_time=created[:16], period="m60", signal_price=limit,
                     idem_key=f"{symbol}|m60|{created[:16]}|{side.value}")

    def _hold(self, eng: TradeEngine, qty: int = 200) -> None:
        """直接在引擎账户里建持仓（与 eng.broker.account 同一引用）。"""
        eng.broker.account.positions[SYMBOL] = Position(
            symbol=SYMBOL, qty=qty, available=qty,
            cost_price=200.0, last_price=200.0)

    # ------------------------------------------------------------ 约束一

    def test_stale_order_cleared(self):
        """非上一交易日（如 11-25）产生的挂单 → 撤单清除。"""
        eng = self._engine()
        self._hold(eng)
        o = self._submit(eng, self._mk(Side.SELL, 200, 200.01,
                                       "2026-11-25 00:00:00"))
        purged = self._purge(eng, o)
        self.assertTrue(purged)
        got = self.store.latest_states()[o.order_id]
        self.assertEqual(got.status, OrderStatus.CANCELLED)
        self.assertIn("下单前检查", got.note)

    def test_prev_day_order_kept(self):
        """上一交易日（12-09）的挂单 → 保留，不拦截。"""
        eng = self._engine()
        self._hold(eng)
        o = self._submit(eng, self._mk(Side.SELL, 200, 200.01,
                                       "2026-12-09 15:00:00"))
        purged = self._purge(eng, o)
        self.assertFalse(purged)
        got = self.store.latest_states()[o.order_id]
        self.assertEqual(got.status, OrderStatus.SUBMITTED)

    def test_today_order_kept(self):
        """今天（12-10）产生的挂单 → 保留。"""
        eng = self._engine()
        self._hold(eng)
        o = self._submit(eng, self._mk(Side.SELL, 200, 200.01,
                                       "2026-12-10 09:31:00"))
        purged = self._purge(eng, o)
        self.assertFalse(purged)
        got = self.store.latest_states()[o.order_id]
        self.assertEqual(got.status, OrderStatus.SUBMITTED)

    # ------------------------------------------------------------ 约束二

    def test_sell_without_position_cleared(self):
        """当前无持仓的卖单（幽灵单）→ 撤单不挂。"""
        eng = self._engine()
        # 不建持仓：账户空仓
        o = self._submit(eng, self._mk(Side.SELL, 200, 200.01,
                                       "2026-12-10 09:31:00"))
        purged = self._purge(eng, o)
        self.assertTrue(purged)
        got = self.store.latest_states()[o.order_id]
        self.assertEqual(got.status, OrderStatus.CANCELLED)
        self.assertIn("无持仓", got.note)

    def test_sell_with_position_kept(self):
        """当前有可卖持仓的卖单 → 保留。"""
        eng = self._engine()
        self._hold(eng)
        o = self._submit(eng, self._mk(Side.SELL, 200, 200.01,
                                       "2026-12-10 09:31:00"))
        purged = self._purge(eng, o)
        self.assertFalse(purged)
        got = self.store.latest_states()[o.order_id]
        self.assertEqual(got.status, OrderStatus.SUBMITTED)

    def test_buy_order_skips_position_check(self):
        """买单不做持仓校验（只有卖单才查持仓）。"""
        eng = self._engine()
        # 空仓的买单：不因无持仓被清（约束二只针对卖单）
        o = self._submit(eng, self._mk(Side.BUY, 100, 200.0,
                                       "2026-12-10 09:31:00"))
        purged = self._purge(eng, o)
        self.assertFalse(purged)

    def test_stale_buy_also_cleared(self):
        """非上一交易日的买单同样清除（约束一不分方向）。"""
        eng = self._engine()
        o = self._submit(eng, self._mk(Side.BUY, 100, 200.0,
                                       "2026-11-25 00:00:00"))
        purged = self._purge(eng, o)
        self.assertTrue(purged)

    # ------------------------------------------------------------ 工具

    def _purge(self, eng, order: Order) -> bool:
        from domains.matching.api import _purge_stale_or_ghost
        return _purge_stale_or_ghost(eng, order)


if __name__ == "__main__":
    unittest.main()

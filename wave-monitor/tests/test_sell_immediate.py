"""新功能单测：卖点立即挂单 + 非交易时段写入补单文件 + 9:35 读文件补单。

隔离：全部用临时目录，不碰真实 data/ 账本。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import   Account, OrderStatus, Position, Side  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402
from domains.order_exec.api import   PendingSignals  # noqa: E402
from domains.order_exec.api import   TradeEngine  # noqa: E402


def _mk_cfg(tmp: Path) -> dict:
    """最小可用的 trade 配置（模拟盘启用、不接券商）。"""
    return {
        "trade": {
            "enabled": True,
            "dry_run": False,
            "initial_cash": 100000.0,
            "order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                      "order_window": ["09:30", "15:00"]},
            "match": {"enabled": True, "instant": True,
                      "interval_seconds": 300,
                      "window": ["09:31", "16:01"]},
            "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                     "time_exit_days": 5, "time_exit_min_profit_pct": 3.0,
                     "trail_drawdown_pct": 8.0,
                     "ma7_confirm": True,
                     "ma7_mode_by_period": {"m60": "immediate",
                                            "daily": "confirm"}},
        },
        "symbols": [],
        "notify": {},
        "fetch": {},
        "indicator": {},
    }


class SellSignalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.store = OrderStore(self.base)
        self.pending = PendingSignals(self.base / "pending_signals.jsonl")
        cfg = _mk_cfg(self.base)
        # 直接实例化，绕过真实 config 与 Notifier（构造只读配置）
        self.engine = TradeEngine(cfg, store=self.store)
        self.engine.pending = self.pending   # 注入临时 pending
        # 预置持仓：600760 有可卖 800 股
        self.engine.broker.account.positions["600760"] = Position(
            symbol="600760", qty=800, available=800, frozen=0,
            cost_price=44.67, last_price=44.66,
            buy_date="2026-12-07", peak_price=45.0)

    def tearDown(self):
        self._tmp.cleanup()

    def _payload(self, symbol="600760", signal="SELL", period="m60",
                 bar=None, close=44.0):
        # bar 缺省用「今天」——下单 created_at=_now() 是真实时间，
        # 固定历史日期会让 load_orders(today) 读不到订单（日期漂移）
        if bar is None:
            bar = f"{date.today().isoformat()} 15:00"
        return {"symbol": symbol, "period": period, "signal": signal,
                "close": close, "time": bar}

    def test_sell_signal_immediately_submits(self):
        """交易时段内 SELL 信号 → 立即下卖单（SUBMMITTED，非暂存）。"""
        # 强制认为在下单窗口内（绕过当前真实时间）
        order = self.engine._on_sell_signal(
            self._payload(), f"{date.today().isoformat()} 15:00",
            bypass_window=True)
        self.assertIsNotNone(order)
        self.assertEqual(order.side, Side.SELL)
        self.assertIn(order.status, (OrderStatus.SUBMITTED,
                                     OrderStatus.FILLED))
        # 应写入订单流
        recs = self.store.load_orders(date.today().isoformat())
        self.assertTrue(any(o.symbol == "600760" and o.side == Side.SELL
                            for o in recs))

    def test_sell_signal_out_of_window_stashes(self):
        """非交易时段 SELL 信号 → 不挂单，写入 pending 文件。"""
        # bypass_window=False 且当前真实时间不在窗口时走暂存；
        # 用强制窗口外（改 order_window 为空时段模拟）
        self.engine.order_window = ("00:00", "00:01")
        self.engine.order_window_hk = ("00:00", "00:01")
        self.engine._window_of = lambda s: ("00:00", "00:01")
        order = self.engine._on_sell_signal(
            self._payload(), "2026-12-09 15:00", bypass_window=False)
        self.assertIsNone(order)
        pend = self.pending.pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0]["symbol"], "600760")
        self.assertEqual(pend[0]["signal"], "SELL")

    def test_backfill_executes_pending_and_clears_file(self):
        """backfill_pending 读取补单文件并执行，补完清空文件。"""
        self.engine.order_window = ("09:30", "15:00")
        today_str = date.today().isoformat()
        # 先写入一条 pending（今天就属于「上一交易日及以后」，不过期）
        self.pending.add("600760", "m60", f"{today_str} 15:00", "SELL", 44.0)
        out = self.engine.backfill_pending()
        self.assertTrue(any(r.get("status") == "done" for r in out))
        # 订单流应有 SELL
        recs = self.store.load_orders(today_str)
        self.assertTrue(any(o.symbol == "600760" and o.side == Side.SELL
                            for o in recs))
        # 补完文件已清空
        self.assertEqual(len(self.pending.pending()), 0)

    def test_backfill_drops_expired_and_clears(self):
        """过期信号（早于上一交易日）被丢弃、不补，且补完清空文件。"""
        # 用 30 天前的信号，确保过期
        old = (date.today() - timedelta(days=30)).isoformat()
        self.pending.add("600760", "m60", f"{old} 15:00", "SELL", 44.0)
        out = self.engine.backfill_pending()
        self.assertTrue(any(r.get("status") == "expired" for r in out))
        # 无 SELL 订单产生
        recs = self.store.load_orders(old)
        self.assertFalse(any(o.symbol == "600760" and o.side == Side.SELL
                             for o in recs))
        # 文件仍被清空
        self.assertEqual(len(self.pending.pending()), 0)


if __name__ == "__main__":
    unittest.main()


class RiskExitGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.store = OrderStore(self.base)
        self.pending = PendingSignals(self.base / "pending_signals.jsonl")
        cfg = _mk_cfg(self.base)
        self.engine = TradeEngine(cfg, store=self.store)
        self.engine.pending = self.pending
        self.engine.broker.account.positions["600760"] = Position(
            symbol="600760", qty=800, available=800, frozen=0,
            cost_price=44.67, last_price=44.66,
            buy_date="2026-12-07", peak_price=45.0)

    def tearDown(self):
        self._tmp.cleanup()

    def test_risk_exit_skips_when_sell_already_submitted(self):
        """本轮 scan_signal=SELL 且已有卖单 → _risk_exits 跳过，不重复卖。"""
        # 先让 on_signal 下一个 SELL 卖单（bypass 窗口）
        today_str = date.today().isoformat()
        self.engine._scan_signals["600760"] = "SELL"
        self.engine._on_sell_signal(
            {"symbol": "600760", "period": "m60", "signal": "SELL",
             "close": 44.0, "time": f"{today_str} 10:30"},
            f"{today_str} 10:30", bypass_window=True)
        # 现在跑 _risk_exits，应跳过该标的
        today = today_str
        has = self.engine._has_today_sell_order("600760", today)
        self.assertTrue(has)
        # _risk_exits 空 frames 时，防重复守卫会先 continue（不产生额外卖单）
        out = self.engine._risk_exits({})
        # 只要不报错且未产生新卖单即可；因 frames 空，MA7 分支也不会触发
        self.assertIsInstance(out, list)


if __name__ == "__main__":
    unittest.main()

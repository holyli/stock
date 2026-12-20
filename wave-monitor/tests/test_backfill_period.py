"""次日补单规则（2026-12-10 用户口径）单测。

规则矩阵：
- m60 买点（含 15:00 收线）：次日不补单，时段外扫描到也不暂存、直接丢弃。
- m60 卖点：次日补单。
- 日线买点 / 日线卖点：次日补单。

隔离：临时目录，不碰真实 data/ 账本。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import   Position, Side  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402
from domains.order_exec.api import   PendingSignals  # noqa: E402
from domains.order_exec.api import   TradeEngine  # noqa: E402


def _mk_cfg() -> dict:
    return {
        "trade": {
            "enabled": True,
            "dry_run": False,
            "initial_cash": 100000.0,
            "order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                      "order_window": ["09:30", "15:00"],
                      "order_window_hk": ["09:30", "16:00"]},
            "verify": {"enabled": False},   # 关闭二次校验，隔离取数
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
        "symbols": [], "notify": {}, "fetch": {}, "indicator": {},
    }


class BackfillPeriodTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.store = OrderStore(self.base)
        self.pending = PendingSignals(self.base / "pending_signals.jsonl")
        self.engine = TradeEngine(_mk_cfg(), store=self.store)
        self.engine.pending = self.pending
        # 强制视为下单时段外（收盘后）——把窗口压到 00:00-00:01
        self.engine.order_window = ("00:00", "00:01")
        self.engine.order_window_hk = ("00:00", "00:01")
        self.engine._window_of = lambda s: ("00:00", "00:01")
        # 持仓：供卖点补单执行时有可卖数量
        self.engine.broker.account.positions["600760"] = Position(
            symbol="600760", qty=800, available=800, frozen=0,
            cost_price=44.67, last_price=44.66,
            buy_date="2026-12-07", peak_price=45.0)

    def tearDown(self):
        self._tmp.cleanup()

    def _bar(self):
        return f"{date.today().isoformat()} 15:00"

    def _payload(self, period, signal, close=44.0):
        return {"symbol": "600760", "period": period, "signal": signal,
                "close": close, "time": self._bar()}

    # ---- 入口：时段外信号是否暂存 ----

    def test_m60_buy_outside_window_not_stashed(self):
        """m60 买点在时段外 → 不暂存、不补单（直接丢弃）。"""
        order = self.engine.on_signal(self._payload("m60", "BUY"), self._bar())
        self.assertIsNone(order)
        self.assertEqual(self.pending.pending(), [], "m60 买点不应写入补单文件")

    def test_daily_buy_outside_window_stashed(self):
        """日线买点在时段外 → 暂存，次日补单。"""
        order = self.engine.on_signal(self._payload("daily", "BUY"), self._bar())
        self.assertIsNone(order)
        pend = self.pending.pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual((pend[0]["period"], pend[0]["signal"]), ("daily", "BUY"))

    def test_m60_sell_outside_window_stashed(self):
        """m60 卖点在时段外 → 暂存，次日补单。"""
        self.engine.on_signal(self._payload("m60", "SELL"), self._bar())
        pend = self.pending.pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual((pend[0]["period"], pend[0]["signal"]), ("m60", "SELL"))

    def test_daily_sell_outside_window_stashed(self):
        """日线卖点在时段外 → 暂存，次日补单。"""
        self.engine.on_signal(self._payload("daily", "SELL"), self._bar())
        pend = self.pending.pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual((pend[0]["period"], pend[0]["signal"]), ("daily", "SELL"))

    # ---- backfill：历史遗留 / 外部写入的 m60 买点也不补 ----

    def test_backfill_skips_legacy_m60_buy(self):
        """补单文件里若有历史遗留 m60 买点 → 跳过不补（防御性）。"""
        today = date.today().isoformat()
        self.pending.add("600760", "m60", f"{today} 15:00", "BUY", 44.0)
        out = self.engine.backfill_pending()
        self.assertTrue(any(r.get("status") == "skip_m60_buy" for r in out))
        recs = self.store.load_orders(today)
        self.assertFalse(any(o.symbol == "600760" and o.side == Side.BUY
                             for o in recs), "m60 买点不应产生买单")
        self.assertEqual(len(self.pending.pending()), 0)   # 补完清空

    def test_backfill_executes_daily_buy(self):
        """补单文件里日线买点 → 正常补单。"""
        today = date.today().isoformat()
        self.pending.add("600760", "daily", f"{today} 15:00", "BUY", 44.0)
        out = self.engine.backfill_pending()
        self.assertTrue(any(r.get("status") == "done" for r in out))
        recs = self.store.load_orders(today)
        self.assertTrue(any(o.symbol == "600760" and o.side == Side.BUY
                            for o in recs))


class NoPositionSellTests(unittest.TestCase):
    """时段外卖点按持仓判断（2026-12-16 用户口径）：无持仓不暂存补单。

    背景：589720 科创创新药ETF国泰 12-09 已清仓，12-16 收盘轮仍出 SELL 信号，
    因持仓检查在时段外分支之后、看板误提示「待次日补单」。本类锁定修复。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.store = OrderStore(self.base)
        self.pending = PendingSignals(self.base / "pending_signals.jsonl")
        self.engine = TradeEngine(_mk_cfg(), store=self.store)
        self.engine.pending = self.pending
        self.engine.order_window = ("00:00", "00:01")
        self.engine.order_window_hk = ("00:00", "00:01")
        self.engine._window_of = lambda s: ("00:00", "00:01")

    def tearDown(self):
        self._tmp.cleanup()

    def _bar(self):
        return f"{date.today().isoformat()} 15:00"

    def _sell(self, symbol="589720"):
        bar = self._bar()
        payload = {"symbol": symbol, "period": "m60", "signal": "SELL",
                   "close": 0.733, "time": bar}
        order = self.engine.on_signal(payload, bar)
        note = self.engine.take_signal_note(symbol, "m60", bar, "SELL")
        return order, note

    def test_no_position_sell_not_stashed(self):
        """完全无持仓的卖点时段外 → 不暂存补单、note=无持仓（不再误报待补）。"""
        order, note = self._sell()
        self.assertIsNone(order)
        self.assertEqual(self.pending.pending(), [], "无持仓不应写入补单文件")
        self.assertEqual(note, "无持仓")

    def test_has_position_sell_stashed(self):
        """有持仓的卖点时段外 → 照常暂存、note=待次日补单。"""
        self.engine.broker.account.positions["589720"] = Position(
            symbol="589720", qty=1000, available=1000, frozen=0,
            cost_price=0.8, last_price=0.733,
            buy_date="2026-12-10", peak_price=0.9)
        order, note = self._sell()
        self.assertIsNone(order)
        self.assertEqual(len(self.pending.pending()), 1)
        self.assertEqual(note, "待次日补单")

    def test_t1_frozen_position_sell_still_stashed(self):
        """T+1 冻结（持仓存在但 available=0）→ 次日解冻可卖，仍允许暂存。"""
        self.engine.broker.account.positions["589720"] = Position(
            symbol="589720", qty=1000, available=0, frozen=1000,
            cost_price=0.8, last_price=0.733,
            buy_date="2026-12-16", peak_price=0.9)
        order, note = self._sell()
        self.assertIsNone(order)
        self.assertEqual(len(self.pending.pending()), 1, "T+1 冻结次日可卖，应暂存")
        self.assertEqual(note, "待次日补单")


if __name__ == "__main__":
    unittest.main()

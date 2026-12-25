"""收盘日K上影线卖点补单（2026-12-25 用户口径）单测。

规则：当日产生卖点 + 当日已收盘 + 收盘后日K是上影线 + 有持仓，
不管是否已有挂出卖单，都写入补单文件，确保下个交易日执行补单。

隔离：临时目录，patch PROJECT_DIR 隔离 scan_history，不碰真实 data/ 账本。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import Order, OrderStatus, Position, Side  # noqa: E402
from domains.order_exec.api import OrderStore, PendingSignals  # noqa: E402
from domains.order_exec.trade_engine import TradeEngine  # noqa: E402

TODAY = date.today().isoformat()
SYMBOL = "600760"
BAR = f"{TODAY} 10:30"


def _mk_cfg() -> dict:
    return {
        "trade": {
            "enabled": True,
            "dry_run": False,
            "initial_cash": 100000.0,
            "symbols": [SYMBOL],
            "order": {"limit_pct": 0.002, "max_slip_pct": 0.01,
                      "order_window": ["09:30", "15:00"],
                      "order_window_hk": ["09:30", "16:00"]},
            "verify": {"enabled": False},
            "match": {"enabled": True, "instant": True,
                      "interval_seconds": 300, "window": ["09:31", "16:01"]},
            "risk": {"stop_loss_pct": 6.0, "preclose_stop_pct": 4.0,
                     "time_exit_days": 5, "time_exit_min_profit_pct": 3.0,
                     "trail_drawdown_pct": 8.0, "ma7_confirm": True},
        },
        "symbols": [{"code": SYMBOL, "name": "测试标的", "period": "m60"}],
        "notify": {}, "fetch": {}, "indicator": {},
    }


def _daily_df(upper: bool = True, day: str = TODAY) -> pd.DataFrame:
    """构造当日日K；upper=True 为显著上影线（upper/total≈0.83 ≥0.6）。"""
    if upper:
        o, c, h, l = 44.0, 43.5, 49.0, 43.0
    else:
        o, c, h, l = 43.0, 46.0, 46.5, 42.5
    return pd.DataFrame([{
        "time": f"{day} 15:00:00", "open": o, "high": h, "low": l, "close": c,
        "volume": 1000, "turnover": 1.0,
    }])


class UpperShadowBackfillTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.store = OrderStore(self.base)
        self.pending = PendingSignals(self.base / "pending_signals.jsonl")
        self.eng = TradeEngine(_mk_cfg(), store=self.store)
        self.eng.pending = self.pending
        self.eng._today_str = lambda: TODAY
        self.eng._after_close = lambda market="cn": True
        self.eng._live_prices = lambda syms: {s: 44.0 for s in syms}
        self.eng._try_fill_live = lambda order, live: False
        self.eng._start_match_timer_if_needed = lambda: None
        self.eng.broker.account.positions[SYMBOL] = Position(
            symbol=SYMBOL, qty=100, available=100, frozen=0,
            cost_price=45.0, last_price=43.5,
            buy_date=TODAY, peak_price=46.0)
        self.eng._today_sell_signals[SYMBOL] = {
            "period": "m60", "bar_time": BAR, "close": 44.0}
        self._patch = patch("domains.order_exec.trade_engine.PROJECT_DIR", self.base)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def _frames(self, upper: bool = True, day: str = TODAY):
        return {"daily": {SYMBOL: _daily_df(upper, day)}}

    def _open_sell(self, idem: str | None = None) -> Order:
        """预置一笔已挂出的当日卖单（未成交）。"""
        o = Order(
            order_id="old-sell-001", symbol=SYMBOL, side=Side.SELL, qty=100,
            limit_price=43.9, created_at=f"{TODAY} 10:31:00", bar_time=BAR,
            period="m60", signal_price=44.0,
            idem_key=idem or f"{SYMBOL}|m60|{BAR}|SELL",
            status=OrderStatus.SUBMITTED)
        self.store.append(o)
        return o

    # ------------------------------------------------------------ 登记条件

    def test_registers_upper_shadow_sell_with_open_order(self):
        """当日卖点 + 已收盘 + 上影线 + 有持仓 + 已有挂出卖单 → 强制补单登记。"""
        self._open_sell()
        out = self.eng.register_upper_shadow_backfills(self._frames())
        self.assertEqual(len(out), 1)
        pend = self.pending.pending()
        self.assertEqual(len(pend), 1)
        self.assertTrue(pend[0]["force_backfill"])
        self.assertEqual(pend[0]["reason"], "upper_shadow")
        self.assertEqual(pend[0]["idem_key"], f"{SYMBOL}|m60|{BAR}|SELL")
        self.assertEqual(pend[0]["signal_date"], TODAY)

    def test_not_registers_before_close(self):
        """当日未收盘 → 不登记。"""
        self.eng._after_close = lambda market="cn": False
        self.assertEqual(
            self.eng.register_upper_shadow_backfills(self._frames()), [])
        self.assertEqual(self.pending.pending(), [])

    def test_not_registers_without_upper_shadow(self):
        """收盘日K不是上影线 → 不登记。"""
        self.assertEqual(
            self.eng.register_upper_shadow_backfills(self._frames(upper=False)), [])
        self.assertEqual(self.pending.pending(), [])

    def test_not_registers_without_position(self):
        """无持仓（即使当日有卖点且上影线）→ 不登记。"""
        self.eng.broker.account.positions.pop(SYMBOL)
        self.assertEqual(
            self.eng.register_upper_shadow_backfills(self._frames()), [])
        self.assertEqual(self.pending.pending(), [])

    def test_not_registers_without_sell_signal(self):
        """当日无卖点 → 不登记。"""
        self.eng._today_sell_signals.clear()
        self.assertEqual(
            self.eng.register_upper_shadow_backfills(self._frames()), [])
        self.assertEqual(self.pending.pending(), [])

    def test_not_registers_when_daily_bar_missing(self):
        """当日日K尚未收线/缓存未更新 → 不登记（留待后续轮次）。"""
        self.assertEqual(
            self.eng.register_upper_shadow_backfills(self._frames(day="2020-01-02")),
            [])
        self.assertEqual(self.pending.pending(), [])

    def test_registers_when_t1_frozen(self):
        """T+1 冻结（有持仓但 available=0）→ 次日解冻可卖，仍登记。"""
        pos = self.eng.broker.account.positions[SYMBOL]
        pos.available, pos.frozen = 0, pos.qty
        out = self.eng.register_upper_shadow_backfills(self._frames())
        self.assertEqual(len(out), 1)
        self.assertTrue(self.pending.pending()[0]["force_backfill"])

    def test_upgrades_existing_plain_stash(self):
        """已有同信号普通暂存 → 升级为强制补单，不产生两条重复记录。"""
        self.eng._stash_pending(SYMBOL, "m60", BAR, "SELL", 44.0)
        self.assertFalse(self.pending.pending()[0].get("force_backfill"))
        self.eng.register_upper_shadow_backfills(self._frames())
        pend = self.pending.pending()
        self.assertEqual(len(pend), 1)
        self.assertTrue(pend[0]["force_backfill"])
        # 重复登记不重复追加
        self.eng.register_upper_shadow_backfills(self._frames())
        self.assertEqual(len(self.pending.pending()), 1)

    def test_today_sell_events_reads_scan_history(self):
        """盘中卖点即使跨进程，也能从当日 scan_history 读到。"""
        self.eng._today_sell_signals.clear()
        hist = self.base / "logs" / "scan_history.jsonl"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text(json.dumps({
            "date": TODAY, "time": "10:30", "items": [
                {"code": SYMBOL, "period": "m60", "bar": BAR,
                 "signal": "SELL", "close": 44.0, "status": "已推送"},
            ],
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        out = self.eng.register_upper_shadow_backfills(self._frames())
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["bar_time"], BAR)

    # ------------------------------------------------------------ 次日执行

    def test_backfill_cancels_old_sell_and_submits_new_one(self):
        """已有未成交卖单时，次日仍执行补单：撤旧单 + 独立幂等键下新单。"""
        self._open_sell()
        self.pending.add(SYMBOL, "m60", BAR, "SELL", 44.0,
                         force_backfill=True, reason="upper_shadow")
        out = self.eng.backfill_pending()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["status"], "done")
        # 旧单已撤销
        latest = self.store.latest_states()
        self.assertEqual(latest["old-sell-001"].status, OrderStatus.CANCELLED)
        # 新补单使用独立幂等键，不与当日卖单冲突
        new_orders = [o for o in latest.values()
                      if o.idem_key.endswith("|UPPER_SHADOW")]
        self.assertEqual(len(new_orders), 1)
        self.assertEqual(new_orders[0].status, OrderStatus.SUBMITTED)
        self.assertEqual(new_orders[0].side, Side.SELL)
        self.assertEqual(self.pending.pending(), [])

    def test_backfill_when_existing_sell_already_filled(self):
        """当日卖单已成交但仍有剩余持仓 → 次日补单卖出剩余可卖部分。"""
        old = self._open_sell()
        old.status = OrderStatus.FILLED
        old.filled_qty, old.filled_price, old.filled_at = 100, 43.9, f"{TODAY} 10:32:00"
        self.store.append(old)
        # 模拟加仓后仍有 100 股可卖
        self.eng.broker.account.positions[SYMBOL].qty = 100
        self.pending.add(SYMBOL, "m60", BAR, "SELL", 44.0,
                         force_backfill=True, reason="upper_shadow")
        out = self.eng.backfill_pending()
        self.assertEqual(out[0]["status"], "done")
        new_orders = [o for o in self.store.latest_states().values()
                      if o.idem_key.endswith("|UPPER_SHADOW")]
        self.assertEqual(len(new_orders), 1)
        self.assertEqual(new_orders[0].status, OrderStatus.SUBMITTED)

    def test_backfill_does_not_duplicate_on_second_run(self):
        """补单完成后文件清空，重复执行不会重复下单。"""
        self.pending.add(SYMBOL, "m60", BAR, "SELL", 44.0,
                         force_backfill=True, reason="upper_shadow")
        self.eng.backfill_pending()
        out2 = self.eng.backfill_pending()
        self.assertEqual(out2, [])
        self.assertEqual(len([o for o in self.store.latest_states().values()
                              if o.idem_key.endswith("|UPPER_SHADOW")]), 1)


if __name__ == "__main__":
    unittest.main()

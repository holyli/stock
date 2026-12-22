"""命中信号时推送 payload 的构造单测（不联网、不推送、不写看板）。

回归背景：2026-12-04 日线扫描中 main._scan 构造 payload 时读了未定义的 ind_cfg，
导致 7 只标的全部 NameError（推送 0 条、失败 7 项）。此用例锁住该分支。
"""

from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402

SYMBOL = {"code": "601318", "name": "中国平安"}
BAR = "2026-12-04 15:00:00"


def _cfg() -> dict:
    return {
        "periods": {"daily": {"enabled": True, "push": True}},
        "symbols": [SYMBOL],
        "indicator": {
            "rho": 0.99,
            "rho_sell": 1.01,
            "signal_mode": "state",
            "ma7_dev_warn_pct": 2.5,
        },
    }


class ScanPayloadTests(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("test-scan-payload")
        self.logger.addHandler(logging.NullHandler())
        self.logger.propagate = False
        self.payloads: list[dict] = []

    def _run(self, cfg: dict | None = None) -> int:
        cfg = cfg or _cfg()

        class FakeFetcher:
            def __init__(self, *_a, **_kw):
                pass

            def fetch_batch(self, codes, period, force=False):
                return {c: ("<df>", "westock") for c in codes}

        notifier = mock.Mock(ready=True)
        notifier.send_signal.side_effect = lambda p: self.payloads.append(p) or True
        store = mock.Mock()
        store.should_push.return_value = True

        with mock.patch.object(main, "MarketFetcher", lambda *a, **k: FakeFetcher()), \
             mock.patch.object(main, "Notifier", lambda *a, **k: notifier), \
             mock.patch.object(main, "StateStore", lambda *a, **k: store), \
             mock.patch.object(main.scan_log, "record_run", lambda *a, **k: None), \
             mock.patch.object(main, "validate_last_bar",
                               lambda df, period, market=None: (True, "", mock.Mock(empty=False))), \
             mock.patch.object(main, "calculate", lambda df, cfg, period, code=None: "<ind>"), \
             mock.patch.object(main, "turnover_multiple", lambda clean: 1.0), \
             mock.patch.object(main, "is_today_bar", lambda bt: True), \
             mock.patch.object(main, "latest_signal", lambda ind: {
                 "time": BAR, "signal": "BUY", "close": 50.0,
                 "state": "持有", "ma7": 49.0,
             }):
            return main._scan(cfg, self.logger, cfg["symbols"], "daily", True)

    def test_signal_builds_payload_without_name_error(self):
        """命中信号时能构造 payload 并推送，不抛 NameError。"""
        rc = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.payloads), 1)

    def test_payload_injects_indicator_config(self):
        """payload 里的 ma7_dev_warn_pct / rho / rho_sell 取自 indicator 配置。"""
        self._run()
        p = self.payloads[0]
        self.assertEqual(p["ma7_dev_warn_pct"], 2.5)
        self.assertEqual(p["rho"], 0.99)
        self.assertEqual(p["rho_sell"], 1.01)
        self.assertEqual(p["signal_mode"], "state")
        self.assertEqual(p["symbol"], "601318")
        self.assertEqual(p["source"], "westock")

    def test_missing_ma7_warn_pct_defaults_to_zero(self):
        """配置缺 ma7_dev_warn_pct 时默认 0，不报错。"""
        cfg = _cfg()
        cfg["indicator"].pop("ma7_dev_warn_pct")
        self._run(cfg)
        self.assertEqual(self.payloads[0]["ma7_dev_warn_pct"], 0.0)


class SignalStatusTextTests(unittest.TestCase):
    def test_unplaced_sell_shows_trade_note(self):
        """未挂单卖点带上执行引擎给出的原因，不再只显示笼统「未挂单」。"""
        from domains.dashboard import scan_log

        h = {"code": "600760", "period": "m60", "bar": "2026-12-14 11:30",
             "signal": "SELL", "status": "已推送",
             "trade_note": "全部被 T+1 冻结"}
        with mock.patch.dict(scan_log._ORDER_BY_IDEM, {}, clear=True):
            self.assertEqual(scan_log._signal_status_text(h),
                             "未挂单·全部被 T+1 冻结")

    def test_unplaced_sell_without_note_keeps_legacy_text(self):
        from domains.dashboard import scan_log

        h = {"code": "600760", "period": "m60", "bar": "2026-12-14 11:30",
             "signal": "SELL", "status": "已推送"}
        with mock.patch.dict(scan_log._ORDER_BY_IDEM, {}, clear=True):
            self.assertEqual(scan_log._signal_status_text(h), "未挂单")


class CrossDayFillDisplayTests(unittest.TestCase):
    """跨日成交展示（2026-12-22）：成交只归成交日；挂单日显示挂单中/仅信号。"""

    def setUp(self):
        from domains.dashboard import scan_log
        self.sl = scan_log
        self._saved = dict(scan_log._ORDER_BY_IDEM)

    def tearDown(self):
        self.sl._ORDER_BY_IDEM.clear()
        self.sl._ORDER_BY_IDEM.update(self._saved)

    def _idem(self, key="002261|m60|2026-12-03 15:00:00|SELL",
              created="2026-12-03 15:00:00", filled="2026-12-04 09:35:00",
              **kw):
        o = {"status": "FILLED", "side": "SELL", "symbol": "002261",
             "filled_price": 30.46, "filled_at": filled,
             "limit_price": 30.4, "created_at": created,
             "qty": 2000, "order_qty": 2000, "idem_key": key}
        o.update(kw)
        self.sl._ORDER_BY_IDEM[key] = o

    def test_cross_day_filled_shows_pending_on_order_day(self):
        """挂单日显示挂单中，成交日才显示成交。"""
        self._idem()
        h = {"code": "002261", "period": "m60", "bar": "2026-12-03 15:00:00",
             "signal": "SELL", "status": "卖出成交·次日补单"}
        self.assertEqual(self.sl._signal_status_text(h, day="2026-12-03"),
                         "挂单中 @30.40 15:00挂出")
        self.assertEqual(self.sl._signal_status_text(h, day="2026-12-04"),
                         "成交 @30.46 09:35成")

    def test_cross_day_filled_without_order_on_day_shows_only_signal(self):
        """挂单日并非 created_at 当天（无真实挂单）→ 只显示信号本身。"""
        self._idem(created="2026-12-04 09:35:00")
        h = {"code": "002261", "period": "m60", "bar": "2026-12-03 15:00:00",
             "signal": "SELL", "status": "卖出成交·次日补单"}
        self.assertEqual(self.sl._signal_status_text(h, day="2026-12-03"), "")

    def test_same_day_filled_keeps_filled_text(self):
        """当日成交不变，仍显示成交价/时间。"""
        self._idem(key="001979|m60|2026-12-03 14:00:00|SELL",
                   created="2026-12-03 14:00:00",
                   filled="2026-12-03 14:00:00", symbol="001979",
                   filled_price=7.47, limit_price=7.46)
        h = {"code": "001979", "period": "m60", "bar": "2026-12-03 14:00:00",
             "signal": "SELL", "status": "卖出成交"}
        self.assertEqual(self.sl._signal_status_text(h, day="2026-12-03"),
                         "成交 @7.47 14:00成")

    def test_close_round_buy_signal_shows_only_signal(self):
        """收盘后出的买点（无挂单）不再显示状态文案。"""
        h = {"code": "601318", "period": "m60", "bar": "2026-12-03 15:00:00",
             "signal": "BUY", "status": "收盘轮买点·已过下单时段"}
        self.assertEqual(self.sl._signal_status_text(h, day="2026-12-03"), "")

    def test_split_cross_day_moves_fill_and_adds_pending(self):
        """跨日成交从挂单日 run 移除 fills，并补一条挂单中记录。"""
        self._idem()
        run = {"ts": "2026-12-03 15:00:00", "date": "2026-12-03",
               "items": [{"code": "002261", "name": "拓维信息", "period": "m60",
                          "bar": "2026-12-03 15:00:00", "signal": "SELL"}],
               "fills": [{"symbol": "002261", "side": "SELL", "qty": 2000,
                          "price": 30.46, "at": "2026-12-04 09:35:00",
                          "order_at": "2026-12-03 15:00:00"}],
               "pending": []}
        out = self.sl._split_cross_day([run], "2026-12-03",
                                       {"002261": "拓维信息"})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["fills"], [])
        pend = out[0]["pending"]
        self.assertEqual(len(pend), 1)
        self.assertEqual((pend[0]["symbol"], pend[0]["name"], pend[0]["side"],
                          pend[0]["qty"], pend[0]["limit"], pend[0]["at"]),
                         ("002261", "拓维信息", "SELL", 2000, 30.4,
                          "2026-12-03 15:00:00"))
        # 同日成交的 fill 保留；只剩跨日 fill、无 items 的 run 被丢弃
        same = dict(run, fills=[{"symbol": "002261", "at": "2026-12-03 14:00:00"}])
        self.assertEqual(
            self.sl._split_cross_day([same], "2026-12-03", {})[0]["fills"][0]["at"],
            "2026-12-03 14:00:00")
        orphan = {"date": "2026-12-03", "ts": "2026-12-03 15:00:00",
                  "items": [],
                  "fills": [{"symbol": "002261", "at": "2026-12-04 09:35:00"}]}
        self.assertEqual(self.sl._split_cross_day([orphan], "2026-12-03", {}), [])


class SellFillPnlDisplayTests(unittest.TestCase):
    """卖出成交行展示该笔实现盈亏（2026-12-22 用户要求）。

    口径：加权平均成本（卖出净价 − 卖出前含费加权平均成本）× 卖出股数，
    与 daily_pnl 的「已实现」及历史持仓表一致；实盘与重放成交行都展示。
    """

    @staticmethod
    def _order(side, qty, price, fee, at, symbol="600000", created=None):
        from types import SimpleNamespace
        from domains.matching.api import OrderStatus, Side

        return SimpleNamespace(
            status=OrderStatus.FILLED, symbol=symbol,
            side=Side.BUY if side == "BUY" else Side.SELL,
            filled_qty=qty, filled_price=price,
            notional=qty * price, fee=fee,
            filled_at=at, created_at=created or at,
        )

    def setUp(self):
        from domains.dashboard import scan_log
        self.sl = scan_log

    def test_ledger_fills_compute_weighted_avg_pnl(self):
        """账本重放逐笔算盈亏：含费买入均价、净卖出价，与 _daily_realized 一致。"""
        orders = [
            self._order("BUY", 1000, 10.0, 10.0, "2026-12-21 10:00:00"),
            self._order("SELL", 400, 20.0, 8.0, "2026-12-22 10:30:00"),
            self._order("SELL", 600, 15.0, 9.0, "2026-12-22 11:30:00"),
        ]
        fake_store = mock.Mock()
        fake_store.load_orders.return_value = orders
        with mock.patch("domains.order_exec.api.OrderStore", lambda *a, **k: fake_store):
            by_date = self.sl._ledger_fills_by_date({"600000": "测试股"})
        fills = by_date["2026-12-22"]
        self.assertEqual([f["pnl"] for f in fills], [3988.0, 2985.0])
        # 盈亏比例 = 盈亏 ÷ 该笔成本（含费均价 10.01 × 股数）：3988/4004、2985/6006
        self.assertEqual([f["pnl_pct"] for f in fills], [99.6, 49.7])
        self.assertEqual(fills[0]["pos_qty"], 600)
        self.assertEqual(fills[1]["pos_qty"], 0)
        # 与 daily_pnl 的「已实现」口径逐日一致
        from domains.common.paper_report import _daily_realized
        self.assertEqual(
            round(sum(f["pnl"] for f in fills), 2),
            _daily_realized(orders)["2026-12-22"]["pnl"])

    def test_sell_without_position_has_no_pnl(self):
        """无持仓成本可分摊的卖单不显示盈亏（与 _daily_realized 跳过一致）。"""
        orders = [self._order("SELL", 100, 20.0, 1.0, "2026-12-22 10:30:00")]
        fake_store = mock.Mock()
        fake_store.load_orders.return_value = orders
        with mock.patch("domains.order_exec.api.OrderStore", lambda *a, **k: fake_store):
            by_date = self.sl._ledger_fills_by_date({})
        self.assertIsNone(by_date["2026-12-22"][0]["pnl"])

    def test_attach_fill_pnl_to_scan_history_fills(self):
        """实盘/原记录 fills 按 (symbol, at) 补账本 pnl，不原地改原 dict。"""
        fill = {"symbol": "600000", "name": "测试股", "side": "SELL",
                "qty": 400, "price": 20.0, "at": "2026-12-22 10:30:00"}
        run = {"ts": "2026-12-22 10:30:00", "date": "2026-12-22",
               "items": [], "fills": [fill], "pending": []}
        out = self.sl._attach_fill_pnl(
            [run], {("600000", "2026-12-22 10:30:00"): 3988.0},
            {("600000", "2026-12-22 10:30:00"): 99.6})
        self.assertEqual(out[0]["fills"][0]["pnl"], 3988.0)
        self.assertEqual(out[0]["fills"][0]["pnl_pct"], 99.6)
        self.assertNotIn("pnl", fill)  # 原 dict 未被修改

    def test_run_row_renders_sell_pnl_and_pct(self):
        """卖出成交行末尾显示「· 盈亏 ±X (+Y%)」；买入行和无 pnl 卖单不显示。"""
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {}, clear=True):
            run = {"ts": "2026-12-22 10:30:00", "date": "2026-12-22", "items": [],
                   "fills": [
                       {"symbol": "600000", "name": "测试股", "side": "SELL",
                        "qty": 400, "price": 20.0, "pos_qty": 600, "cost": 10.01,
                        "pnl": 3988.0, "pnl_pct": 99.6,
                        "at": "2026-12-22 10:30:00"},
                       {"symbol": "600001", "name": "测试股2", "side": "SELL",
                        "qty": 100, "price": 5.0, "pos_qty": 0, "cost": 0,
                        "pnl": -123.45, "pnl_pct": -19.8,
                        "at": "2026-12-22 10:31:00"},
                       {"symbol": "600002", "name": "测试股3", "side": "BUY",
                        "qty": 100, "price": 5.0, "pos_qty": 100, "cost": 5.0,
                        "at": "2026-12-22 10:32:00"},
                       {"symbol": "600003", "name": "测试股4", "side": "SELL",
                        "qty": 100, "price": 5.0, "pos_qty": 0, "cost": 0,
                        "at": "2026-12-22 10:33:00"},
                   ]}
            html = self.sl._run_row(run)
        self.assertIn('盈亏 <span class="fill-pnl up">+3,988.00 (+99.60%)</span>', html)
        self.assertIn('盈亏 <span class="fill-pnl down">-123.45 (-19.80%)</span>', html)
        # 买入行与无 pnl 卖单不带盈亏字样
        self.assertEqual(html.count("盈亏"), 2)


class PendingDedupeTests(unittest.TestCase):
    """同一股票当日只展示最新挂单中状态（2026-12-22 用户确认）。

    - 当日未成交：多轮重复的挂单中行只保留最后一次（轮次最晚的一条）；
    - 当日有成交：该股当日不展示挂单中行，只保留成交行。
    """

    @staticmethod
    def _pend(sym, at, limit=296.79, side="BUY", qty=100):
        return {"symbol": sym, "name": sym, "side": side, "qty": qty,
                "limit": limit, "at": at}

    def _run(self, ts, pending=None, fills=None):
        return {"ts": ts, "date": ts[:10], "items": [], "pending": pending or [],
                "fills": fills or []}

    def setUp(self):
        from domains.dashboard import scan_log
        self.sl = scan_log

    def test_unfilled_keeps_only_latest_pending(self):
        runs = [
            self._run("2026-12-21 14:16:08", [self._pend("688017", "2026-12-21 10:48:00")]),
            self._run("2026-12-21 11:45:39", [self._pend("688017", "2026-12-21 10:48:00")]),
            self._run("2026-12-21 10:48:03", [self._pend("688017", "2026-12-21 10:48:00")]),
        ]
        out = self.sl._dedupe_pending(runs)
        self.assertEqual([len(r["pending"]) for r in out], [1, 0, 0])
        self.assertEqual(out[0]["pending"][0]["symbol"], "688017")
        # 原 run 的 pending 不被原地修改
        self.assertEqual([len(r["pending"]) for r in runs], [1, 1, 1])

    def test_filled_symbol_drops_all_pending(self):
        """当日有成交 → 该股挂单中行全部移除，成交行保留。"""
        fill = {"symbol": "300251", "side": "BUY", "qty": 3600,
                "price": 11.03, "at": "2026-12-21 13:12:00"}
        runs = [
            self._run("2026-12-21 14:16:08", [], [fill]),
            self._run("2026-12-21 11:45:39",
                      [self._pend("300251", "2026-12-21 10:47:00", 11.03, qty=3600)]),
            self._run("2026-12-21 10:48:03",
                      [self._pend("300251", "2026-12-21 10:47:00", 11.03, qty=3600)]),
        ]
        out = self.sl._dedupe_pending(runs)
        self.assertEqual([len(r["pending"]) for r in out], [0, 0, 0])
        self.assertEqual(len(out[0]["fills"]), 1)

    def test_cross_day_order_day_keeps_pending(self):
        """跨日成交：挂单日当日无成交 → 保留挂单中。"""
        runs = [self._run("2026-12-03 15:00:00",
                          [self._pend("002261", "2026-12-03 15:00:00",
                                      30.4, side="SELL", qty=2000)])]
        out = self.sl._dedupe_pending(runs)
        self.assertEqual([len(r["pending"]) for r in out], [1])

    def test_same_run_multiple_pending_keeps_latest_at(self):
        """同一轮同股多笔挂单取挂出时间最晚的一笔。"""
        runs = [self._run("2026-12-21 14:16:08", [
            self._pend("688017", "2026-12-21 10:48:00", 296.79),
            self._pend("688017", "2026-12-21 11:30:00", 290.0),
        ])]
        out = self.sl._dedupe_pending(runs)
        self.assertEqual(len(out[0]["pending"]), 1)
        self.assertEqual(out[0]["pending"][0]["at"], "2026-12-21 11:30:00")

    def test_different_symbols_independent(self):
        runs = [
            self._run("2026-12-21 14:16:08", [
                self._pend("688017", "2026-12-21 10:48:00"),
                self._pend("300251", "2026-12-21 10:47:00", 11.03, qty=3600),
            ]),
            self._run("2026-12-21 11:45:39", [
                self._pend("688017", "2026-12-21 10:48:00"),
                self._pend("600000", "2026-12-21 11:45:00", 10.0),
            ]),
        ]
        out = self.sl._dedupe_pending(runs)
        self.assertEqual([sorted(p["symbol"] for p in r["pending"]) for r in out],
                         [["300251", "688017"], ["600000"]])


class UnfilledPendingDisplayTests(unittest.TestCase):
    """当日挂单未成交：灰字「当日未成交」+「挂单中」事件行（2026-12-22）。"""

    def setUp(self):
        from domains.dashboard import scan_log
        self.sl = scan_log

    def _item(self, code="688017", bar="2026-12-21 10:30:00", limit=296.79):
        return {"code": code, "name": "绿的谐波", "period": "m60", "bar": bar,
                "day": bar[:10], "signal": "BUY", "close": 298.68, "limit": limit,
                "status": "收盘撤单·未成交（限价 296.79，信号确认价 298.68）"}

    def _run(self, ts, items=None, pending=None):
        return {"ts": ts, "date": ts[:10], "items": items or [],
                "pending": pending or [], "fills": []}

    def test_signal_status_shows_daily_uncancelled(self):
        """账本 CANCELLED（当日挂出）及 scan 收盘撤单兜底 → 「当日未成交」。"""
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {
            "688017|m60|2026-12-21 10:30:00|BUY": {
                "status": "CANCELLED", "side": "BUY", "symbol": "688017",
                "created_at": "2026-12-21 10:48:02", "limit_price": 296.79,
                "order_qty": 100,
            },
        }, clear=True):
            self.assertEqual(self.sl._signal_status_text(
                self._item(), day="2026-12-21"), "当日未成交")
        # 无账本订单时按 scan_history 状态兜底
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {}, clear=True):
            self.assertEqual(self.sl._signal_status_text(
                self._item(), day="2026-12-21"), "当日未成交")

    def test_signal_status_cross_day_cancel_keeps_generic(self):
        """跨日的历史撤单残留不标「当日未成交」。"""
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {
            "688017|m60|2026-12-21 10:30:00|BUY": {
                "status": "CANCELLED", "side": "BUY", "symbol": "688017",
                "created_at": "2026-12-20 10:48:02", "limit_price": 296.79,
                "order_qty": 100,
            },
        }, clear=True):
            self.assertEqual(self.sl._signal_status_text(
                self._item(), day="2026-12-21"), "未成交")

    def test_attach_unfilled_pending_from_cancelled_order(self):
        """账本 CANCELLED 订单还原「挂单中」事件行，挂到当日最晚轮次。"""
        item = self._item()
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {
            "688017|m60|2026-12-21 10:30:00|BUY": {
                "status": "CANCELLED", "side": "BUY", "symbol": "688017",
                "created_at": "2026-12-21 10:48:02", "limit_price": 296.7945,
                "order_qty": 100,
            },
        }, clear=True):
            runs = [self._run("2026-12-21 16:00:00", [item]),
                    self._run("2026-12-21 10:30:00")]
            out = self.sl._attach_unfilled_pending(runs, "2026-12-21", {})
        self.assertEqual(len(out[0]["pending"]), 1)
        self.assertEqual(out[0]["pending"][0]["qty"], 100)
        self.assertEqual(out[0]["pending"][0]["limit"], 296.795)
        self.assertEqual(out[0]["pending"][0]["at"], "2026-12-21 10:48:02")
        self.assertEqual(len(out[1]["pending"]), 0)
        # 原 run 不被原地修改
        self.assertEqual(runs[0]["pending"], [])

    def test_attach_unfilled_pending_skips_existing_and_missing_order(self):
        """已有挂单中事件行不重复；账本无当日订单不凭空补行。"""
        existing = {"symbol": "688017", "side": "BUY", "qty": 100,
                    "limit": 296.79, "at": "2026-12-21 10:48:02"}
        item = self._item()
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {
            "688017|m60|2026-12-21 10:30:00|BUY": {
                "status": "CANCELLED", "side": "BUY", "symbol": "688017",
                "created_at": "2026-12-21 10:48:02", "limit_price": 296.79,
                "order_qty": 100,
            },
        }, clear=True):
            runs = [self._run("2026-12-21 16:00:00", [item], [existing])]
            out = self.sl._attach_unfilled_pending(runs, "2026-12-21", {})
        self.assertEqual(out[0]["pending"], [existing])
        # 无账本订单 → 不补事件行（灰字仍显示「当日未成交」）
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {}, clear=True):
            out = self.sl._attach_unfilled_pending(runs, "2026-12-21", {})
        self.assertEqual(len(out[0]["pending"]), 1)

    def test_dedupe_pending_after_attach(self):
        """补行后与既有挂单中行按同股票当日只留最新一条。"""
        item = self._item()
        with mock.patch.dict(self.sl._ORDER_BY_IDEM, {
            "688017|m60|2026-12-21 10:30:00|BUY": {
                "status": "CANCELLED", "side": "BUY", "symbol": "688017",
                "created_at": "2026-12-21 14:00:02", "limit_price": 296.79,
                "order_qty": 100,
            },
        }, clear=True):
            runs = [self._run("2026-12-21 16:00:00", [item]),
                    self._run("2026-12-21 11:45:39", [], [
                        {"symbol": "688017", "side": "BUY", "qty": 100,
                         "limit": 296.79, "at": "2026-12-21 10:48:02"}])]
            runs = self.sl._attach_unfilled_pending(runs, "2026-12-21", {})
            out = self.sl._dedupe_pending(runs)
        self.assertEqual([len(r["pending"]) for r in out], [1, 0])
        self.assertEqual(out[0]["pending"][0]["at"], "2026-12-21 14:00:02")


if __name__ == "__main__":
    unittest.main()

"""观察标的行为单测：仍参与批量取数但不算信号/不推送/不下单；看板观察区计算。"""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

import main
import domains.dashboard.scan_log as sl

PROJECT_DIR = Path(__file__).resolve().parents[1]


def _df() -> pd.DataFrame:
    return pd.DataFrame({
        "time": pd.date_range("2026-12-08 10:30", periods=30, freq="h"),
        "open": [10.0] * 30, "close": [10.5] * 30,
        "high": [11.0] * 30, "low": [9.5] * 30,
        "volume": [1000.0] * 30, "turnover": [1.0] * 30,
    })


class ObserveScanTests(unittest.TestCase):
    """观察标的在主扫描循环里被跳过（不调 calculate / 推送 / 下单）。"""

    def setUp(self):
        self.logger = logging.getLogger("test-observe")
        self.logger.addHandler(logging.NullHandler())
        self.logger.propagate = False
        self.cfg = {
            "periods": {"m60": {"enabled": True, "push": True}},
            "symbols": [
                {"code": "OBS", "name": "观察股", "period": "m60", "mode": "observe"},
                {"code": "TRD", "name": "交易股", "period": "m60", "mode": "trade"},
            ],
            "trade": {"enabled": False},
            "fetch": {}, "notify": {}, "buy_filter": {},
            "general": {},
        }
        self.batch = {"OBS": (_df(), "cache"), "TRD": (_df(), "cache")}

    def test_observe_symbol_skipped_trade_symbol_calculated(self):
        sig = {"signal": "BUY", "time": "2026-12-08 14:00:00",
               "close": 10.5, "state": "持有", "ma7": 10.4}
        with patch.object(main, "MarketFetcher") as MF, \
             patch.object(main, "Notifier") as NF, \
             patch.object(main, "StateStore") as SS, \
             patch.object(main, "calculate", return_value=None) as calc, \
             patch.object(main, "latest_signal", return_value=sig), \
             patch.object(main, "validate_last_bar", return_value=(True, "OK", _df())), \
             patch.object(main, "is_today_bar", return_value=True), \
             patch.object(main.scan_log, "record_run"):
            MF.return_value.fetch_batch.return_value = self.batch
            NF.return_value.ready = True
            NF.return_value.send_signal.return_value = True
            SS.return_value.should_push.return_value = True
            main._scan(self.cfg, self.logger, self.cfg["symbols"], None, False)

        # calculate 调用时带的 code 只应是交易标的
        codes = [c.kwargs.get("code") for c in calc.call_args_list]
        self.assertNotIn("OBS", codes)
        self.assertIn("TRD", codes)
        # 批量取数仍含 observe 标的
        fetch_codes = MF.return_value.fetch_batch.call_args[0][0]
        self.assertIn("OBS", fetch_codes)
        self.assertIn("TRD", fetch_codes)
        # 只推送交易标的
        sent = [c.args[0].get("symbol") for c in NF.return_value.send_signal.call_args_list]
        self.assertEqual(sent, ["TRD"])


class ObserveBoardTests(unittest.TestCase):
    def test_week_pct_and_observe_symbols(self):
        closes = {d: v for d, v in zip(
            ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-08"],
            [10.0, 11.0, 12.0, 13.0, 14.0, 15.0])}
        pct, asof = sl._week_pct(closes)
        self.assertAlmostEqual(pct, 50.0)
        self.assertEqual(asof, "2026-12-08")
        self.assertEqual(sl._week_pct({}), (None, ""))
        self.assertEqual(sl._week_pct({"2026-12-01": 10.0}), (None, "2026-12-01"))

    def test_pct_change_three_windows(self):
        """当日=上一交易日；近一周=5交易日；近一月=30自然日前最近收盘。"""
        closes = {d: v for d, v in zip(
            ["2026-11-01", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"],
            [10.0, 11.0, 12.0, 13.0, 14.0])}
        day, asof = sl._pct_change(closes)
        self.assertAlmostEqual(day, (14.0 / 13.0 - 1) * 100)
        self.assertEqual(asof, "2026-12-08")
        week, _ = sl._pct_change(closes, trade_days=5)
        self.assertIsNone(week)                         # 只有 5 根，不足 5 交易日前
        month, _ = sl._pct_change(closes, natural_days=30)
        self.assertAlmostEqual(month, (14.0 / 10.0 - 1) * 100)
        self.assertEqual(sl._pct_change({}), (None, ""))

    def test_observe_block_renders_and_uses_cache(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cfg = {"symbols": [
                {"code": "OBS", "name": "观察股", "period": "m60", "mode": "observe"},
                {"code": "TRD", "name": "交易股", "period": "m60", "mode": "trade"},
            ]}
            (root / "config.yaml").write_text(
                __import__("yaml").safe_dump(cfg, allow_unicode=True), encoding="utf-8")
            orig = sl.PROJECT_DIR
            sl.PROJECT_DIR = root
            try:
                syms = sl._observe_symbols()
                self.assertEqual(syms, [("OBS", "观察股")])
                closes = {"OBS": {d: v for d, v in zip(
                    ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-08"],
                    [10.0, 11.0, 12.0, 13.0, 14.0, 15.0])}}
                html = sl._observe_block(closes)
                self.assertIn("仅观察标的", html)
                self.assertIn("观察股", html)
                for col in ("当日涨跌", "近一周涨跌", "近一月涨跌", "数据截止"):
                    self.assertIn(col, html)
                self.assertIn("+50.00%", html)           # 近一周
                self.assertIn("2026-12-08", html)
                self.assertNotIn("交易股", html)
                self.assertEqual(html.count("<th style"), 4)
                self.assertEqual(html.count("<tr>"), 2)  # 表头 + 1 行
                # 无观察标的时返回空块
                (root / "config.yaml").write_text(
                    __import__("yaml").safe_dump(
                        {"symbols": [{"code": "TRD", "name": "交易股", "mode": "trade"}]},
                        allow_unicode=True), encoding="utf-8")
                self.assertEqual(sl._observe_block(closes), "")
            finally:
                sl.PROJECT_DIR = orig


if __name__ == "__main__":
    unittest.main()

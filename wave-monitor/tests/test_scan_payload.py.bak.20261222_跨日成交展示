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


if __name__ == "__main__":
    unittest.main()

"""回放时间口径单测（2026-12-10 用户口径）。

daily 信号的 bar_time 是日线 K 线时间戳「YYYY-MM-DD 00:00」，
排序/挂单/成交都必须用真实交易时刻（daily→18:30、m60→K线时点），
不能出现 0 点，也不能让 daily 排到 00:00 破坏时间顺序。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unittest  # noqa: E402

from tools.replay_recent import DAILY_SLOT, signal_slot_ts  # noqa: E402


class SignalSlotTsTests(unittest.TestCase):

    def test_daily_uses_1830_not_midnight(self):
        """daily 信号真实时刻 = 当日 18:30，不是 bar_time 的 00:00。"""
        sig = {"period": "daily", "day": "2026-11-24",
               "bar_time": "2026-11-24 00:00:00"}
        self.assertEqual(signal_slot_ts(sig), f"2026-11-24 {DAILY_SLOT}:00")
        self.assertEqual(signal_slot_ts(sig)[11:16], "18:30")

    def test_m60_uses_bar_time_hhmm(self):
        """m60 信号真实时刻 = K 线自身时点。"""
        sig = {"period": "m60", "day": "2026-11-24",
               "bar_time": "2026-11-24 14:00:00"}
        self.assertEqual(signal_slot_ts(sig), "2026-11-24 14:00:00")

    def test_daily_sorts_after_same_day_m60(self):
        """同一天 daily 排在 m60 之后（18:30 > 14:00），不再被排到 00:00。"""
        daily = {"period": "daily", "day": "2026-11-24",
                 "bar_time": "2026-11-24 00:00:00"}
        m60 = {"period": "m60", "day": "2026-11-24",
               "bar_time": "2026-11-24 14:00:00"}
        sigs = [daily, m60]
        sigs.sort(key=lambda x: signal_slot_ts(x))
        self.assertEqual(sigs[0], m60)     # 14:00 在前
        self.assertEqual(sigs[1], daily)   # 18:30 在后

    def test_no_signal_has_midnight_slot(self):
        """任何信号的真实时刻都不会是 00 点（挂单/成交同理）。"""
        for period, bar in (("daily", "2026-11-24 00:00:00"),
                            ("m60", "2026-11-24 00:00:00")):
            sig = {"period": period, "day": "2026-11-24", "bar_time": bar}
            self.assertNotEqual(signal_slot_ts(sig)[11:13], "00")


if __name__ == "__main__":
    unittest.main()

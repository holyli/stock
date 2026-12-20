"""sar 域单测：Wilder 逐值对照、反转/af 封顶、时间点回溯、无未来信息、周期分档。"""

from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from domains.sar.api import (
    SarAf,
    SarConfig,
    load_sar_config,
    sar_at,
    sar_series,
)
from domains.sar.sar import RESULT_COLUMNS, sar_at_index


def _df(high: list[float], low: list[float], close: list[float],
        start: str = "2026-01-01", freq: str = "D") -> pd.DataFrame:
    n = len(close)
    return pd.DataFrame({
        "time": pd.date_range(start, periods=n, freq=freq),
        "open": close,
        "close": close,
        "high": high,
        "low": low,
    })


def _uptrend() -> pd.DataFrame:
    return _df([1.5, 2.5, 3.5, 4.5, 3.5, 2.5],
               [0.5, 1.5, 2.5, 3.5, 2.5, 1.5],
               [1, 2, 3, 4, 3, 2])


def _rise_then_drop() -> pd.DataFrame:
    return _df([2, 3, 4, 5, 4, 3, 2, 1],
               [1, 2, 3, 4, 3, 2, 1, 0],
               [1.5, 2.5, 3.5, 4.5, 3.5, 2.5, 1.5, 0.5])


class TestSarSeries(unittest.TestCase):
    def test_wilder_uptrend_exact_values(self):
        """手工逐值核对：sar 递推 + 前两根 low 约束 + AF 递增。"""
        out = sar_series(_uptrend(), period="daily")
        self.assertEqual(list(out.columns), list(RESULT_COLUMNS))
        expected_sar = [0.5, 0.5, 0.5, 0.68, 0.9856, 1.266752]
        expected_af = [0.02, 0.04, 0.06, 0.08, 0.08, 0.08]
        np.testing.assert_allclose(out["sar"], expected_sar, rtol=0, atol=1e-9)
        np.testing.assert_allclose(out["af"], expected_af, rtol=0, atol=1e-9)
        self.assertTrue((out["trend"] == "up").all())
        self.assertTrue((out["color"] == "红").all())
        np.testing.assert_allclose(out["ep"], [1.5, 2.5, 3.5, 4.5, 4.5, 4.5])

    def test_reversal_to_down(self):
        """价格跌破 SAR → 反转：SAR 取前 EP，AF 复位，颜色转绿。"""
        out = sar_series(_rise_then_drop(), period="daily")
        self.assertEqual(list(out["trend"][:6]), ["up"] * 6)
        self.assertEqual(list(out["trend"][6:]), ["down", "down"])
        self.assertEqual(list(out["color"][6:]), ["绿", "绿"])
        # 第 7 根（idx=6）反转：SAR = 前一根 EP = 5，AF 复位 0.02
        self.assertAlmostEqual(out["sar"].iloc[6], 5.0, places=9)
        self.assertAlmostEqual(out["af"].iloc[6], 0.02, places=9)
        self.assertAlmostEqual(out["ep"].iloc[6], 1.0, places=9)
        # 反转后 SAR 从上方压回：5 + 0.02*(1-5) = 4.92
        self.assertAlmostEqual(out["sar"].iloc[7], 4.92, places=9)
        self.assertAlmostEqual(out["af"].iloc[7], 0.04, places=9)

    def test_af_cap(self):
        """EP 持续创新高时 AF 递增并封顶 af_max。"""
        n = 20
        close = [10 + i for i in range(n)]
        df = _df([c + 1 for c in close], [c - 1 for c in close], close)
        out = sar_series(df)
        self.assertAlmostEqual(out["af"].iloc[0], 0.02)
        self.assertAlmostEqual(out["af"].iloc[5], 0.12)
        self.assertLessEqual(out["af"].max(), 0.2 + 1e-12)
        self.assertAlmostEqual(out["af"].iloc[10], 0.2)
        self.assertAlmostEqual(out["af"].iloc[-1], 0.2)

    def test_initial_trend_down(self):
        """首两根收阴 → 初始趋势为下降，SAR 起点为首个 high。"""
        df = _df([5, 4, 3], [4, 3, 2], [4.5, 3.5, 2.5])
        out = sar_series(df)
        self.assertEqual(out["trend"].iloc[0], "down")
        self.assertEqual(out["color"].iloc[0], "绿")
        self.assertAlmostEqual(out["sar"].iloc[0], 5.0)

    def test_empty_input(self):
        out = sar_series(pd.DataFrame())
        self.assertTrue(out.empty)
        self.assertEqual(list(out.columns), list(RESULT_COLUMNS))

    def test_config_custom_af(self):
        """自定义 af 参数生效（不走默认）。"""
        cfg = SarConfig(af_start=0.1, af_step=0.1, af_max=0.3)
        out = sar_series(_uptrend(), cfg=cfg)
        self.assertAlmostEqual(out["af"].iloc[0], 0.1)
        self.assertAlmostEqual(out["af"].iloc[1], 0.2)
        self.assertAlmostEqual(out["af"].iloc[2], 0.3)

    def test_period_af_override(self):
        """按级别覆盖 AF 分档：m60 与 daily 结果不同。"""
        cfg = SarConfig(by_period={
            "m60": SarAf(0.1, 0.1, 0.3),
            "daily": SarAf(0.02, 0.02, 0.2),
        })
        a = sar_series(_uptrend(), period="m60", cfg=cfg)
        b = sar_series(_uptrend(), period="daily", cfg=cfg)
        # 前 3 根受「前两根 low」约束 SAR 相同，从第 4 根起 AF 差异显现
        self.assertGreater(abs(a["sar"].iloc[3] - b["sar"].iloc[3]), 1e-6)
        self.assertAlmostEqual(a["af"].iloc[1], 0.2)
        self.assertAlmostEqual(b["af"].iloc[1], 0.04)


class TestSarAt(unittest.TestCase):
    def test_at_exact_bar(self):
        full = sar_series(_uptrend(), period="daily")
        r = sar_at(_uptrend(), "2026-01-03", period="daily",
                   cfg=SarConfig())
        self.assertEqual(r.as_of, full["time"].iloc[2])
        self.assertAlmostEqual(r.sar, full["sar"].iloc[2])
        self.assertEqual(r.color, "红")

    def test_no_future_leak(self):
        """在 at 之后追加 K 线不改变结果。"""
        df = _uptrend()
        r1 = sar_at(df, "2026-01-03", cfg=SarConfig())
        more = _df([8, 9, 10], [7, 8, 9], [7.5, 8.5, 9.5],
                   start="2026-01-07")
        r2 = sar_at(pd.concat([df, more], ignore_index=True),
                    "2026-01-03", cfg=SarConfig())
        self.assertEqual(r1.sar, r2.sar)
        self.assertEqual(r1.trend, r2.trend)

    def test_at_between_bars_takes_previous(self):
        r = sar_at(_uptrend(), "2026-01-02 12:00", cfg=SarConfig())
        self.assertEqual(r.as_of, pd.Timestamp("2026-01-02"))

    def test_at_before_first_bar(self):
        r = sar_at(_uptrend(), "2025-01-01", cfg=SarConfig())
        self.assertIsNone(r.sar)
        self.assertIsNone(r.as_of)

    def test_at_timezone_converted(self):
        # 2026-01-03 20:00 +08:00 → 北京时间 2026-01-03 20:00，取 01-03
        r = sar_at(_uptrend(), "2026-01-03T20:00:00+08:00", cfg=SarConfig())
        self.assertEqual(r.as_of, pd.Timestamp("2026-01-03"))

    def test_sar_at_index_out_of_range(self):
        r = sar_at_index(_uptrend(), 99, SarConfig())
        self.assertIsNone(r.sar)

    def test_load_config_defaults(self):
        cfg = load_sar_config()
        self.assertAlmostEqual(cfg.af_start, 0.02)
        self.assertAlmostEqual(cfg.af_step, 0.02)
        self.assertAlmostEqual(cfg.af_max, 0.2)
        self.assertIn("m60", cfg.by_period)
        self.assertIn("daily", cfg.by_period)


if __name__ == "__main__":
    unittest.main()

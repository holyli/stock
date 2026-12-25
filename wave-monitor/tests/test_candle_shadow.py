"""candle_shadow 域单测：显著影线口径、几何量、阈值边界、异常数据、只回溯与配置加载。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from domains.candle_shadow.api import (
    ShadowConfig,
    ShadowResult,
    load_shadow_config,
    shadow_at,
    shadow_series,
)
from domains.candle_shadow.shadow import METRIC_COLUMNS, RESULT_COLUMNS, shadow_metrics


def _bars(rows: list[tuple], start: str = "2026-01-01",
          columns=("time", "open", "high", "low", "close")) -> pd.DataFrame:
    """rows: (open, high, low, close) 列表。"""
    return pd.DataFrame({
        "time": pd.date_range(start, periods=len(rows), freq="D"),
        "open": [r[0] for r in rows],
        "high": [r[1] for r in rows],
        "low": [r[2] for r in rows],
        "close": [r[3] for r in rows],
    }).loc[:, list(columns)]


class TestShadowGeometry(unittest.TestCase):
    def test_upper_shadow_bullish_and_bearish(self):
        """阳线/阴线的上影都按 high - max(open, close) 计。"""
        df = _bars([(10, 13, 9.8, 11), (11, 13, 10, 10.5)])
        out = shadow_series(df, cfg=ShadowConfig())
        self.assertEqual(list(out.columns), list(RESULT_COLUMNS))
        np.testing.assert_allclose(out["upper"], [2.0, 2.0], atol=1e-9)
        np.testing.assert_allclose(out["lower"], [0.2, 0.5], atol=1e-9)
        np.testing.assert_allclose(out["body"], [1.0, 0.5], atol=1e-9)
        self.assertEqual(list(out["shadow_type"]), ["upper", "upper"])

    def test_lower_shadow_bullish_and_bearish(self):
        """下影都按 min(open, close) - low 计。"""
        df = _bars([(11, 11.2, 8.0, 10), (10, 10.3, 7.0, 9)])
        out = shadow_series(df, cfg=ShadowConfig())
        np.testing.assert_allclose(out["lower"], [2.0, 2.0], atol=1e-9)
        np.testing.assert_allclose(out["upper"], [0.2, 0.3], atol=1e-9)
        self.assertEqual(list(out["shadow_type"]), ["lower", "lower"])

    def test_both_shadows_doji_default_0_6_is_none(self):
        """默认 0.6 下，等长十字星两端占比各 0.5，均不达标 → none。"""
        out = shadow_series(_bars([(10, 12, 8, 10)]), cfg=ShadowConfig())
        row = out.iloc[0]
        self.assertEqual(row["body"], 0.0)
        self.assertEqual(row["upper"], 2.0)
        self.assertEqual(row["lower"], 2.0)
        self.assertEqual(row["upper_ratio"], 0.5)
        self.assertEqual(row["lower_ratio"], 0.5)
        self.assertFalse(bool(row["has_upper"]))
        self.assertFalse(bool(row["has_lower"]))
        self.assertEqual(row["shadow_type"], "none")

    def test_both_shadows_when_range_ratio_permits(self):
        """把占比门调到 0.5 时，等长十字星记 both（验证 both 分支）。"""
        cfg = ShadowConfig(min_range_ratio=0.5)
        out = shadow_series(_bars([(10, 12, 8, 10)]), cfg=cfg)
        self.assertTrue(bool(out["has_upper"].iloc[0]))
        self.assertTrue(bool(out["has_lower"].iloc[0]))
        self.assertEqual(out["shadow_type"].iloc[0], "both")

    def test_small_shadows_none(self):
        """实体占主导、两端影线均不显著 → none。"""
        out = shadow_series(_bars([(10, 12.5, 9.8, 12)]), cfg=ShadowConfig())
        row = out.iloc[0]
        self.assertFalse(bool(row["has_upper"]))
        self.assertFalse(bool(row["has_lower"]))
        self.assertEqual(row["shadow_type"], "none")
        self.assertAlmostEqual(row["upper_ratio"], 0.5 / 2.7, places=9)

    def test_zero_range_bar_has_no_shadow(self):
        """一字板（high==low==open==close）→ 分母 0 不误判为影线。"""
        df = _bars([(10, 10, 10, 10)])
        metrics = shadow_metrics(df)
        row = metrics.iloc[0]
        self.assertEqual(row["total"], 0.0)
        self.assertEqual(row["upper_ratio"], 0.0)
        self.assertEqual(row["body_ratio"], 0.0)
        self.assertEqual(shadow_series(df, cfg=ShadowConfig())["shadow_type"].iloc[0], "none")

    def test_ratios_sum_to_one(self):
        """上影/实体/下影三段占比之和为 1。"""
        out = shadow_metrics(_bars([(10, 13, 8, 11), (9, 12, 7, 8)]))
        self.assertEqual(list(out.columns), list(METRIC_COLUMNS))
        sums = out["upper_ratio"] + out["lower_ratio"] + out["body_ratio"]
        np.testing.assert_allclose(sums, [1.0, 1.0], atol=1e-9)

    def test_missing_ohlc_row_is_none(self):
        """OHLC 任一缺数 → 几何量 NaN、判定为 none、不抛异常。"""
        df = _bars([(10, 13, 9.8, 11), (10, np.nan, 9, 11)])
        out = shadow_series(df, cfg=ShadowConfig())
        self.assertEqual(list(out["shadow_type"]), ["upper", "none"])
        self.assertTrue(np.isnan(out["lower"].iloc[1]))
        self.assertFalse(bool(out["has_upper"].iloc[1]))

    def test_chinese_columns_and_unsorted_time(self):
        """中文列名 + 时间乱序 → 归一化为标准列名并按时间升序判定。"""
        df = pd.DataFrame({
            "时间": ["2026-01-03", "2026-01-01"],
            "开盘": [10.0, 10.0],
            "最高": [10.5, 13.0],
            "最低": [7.5, 9.8],
            "收盘": [10.0, 11.0],
        })
        out = shadow_series(df, cfg=ShadowConfig())
        self.assertEqual(list(out["shadow_type"]), ["upper", "lower"])
        self.assertEqual(list(out["time"]), list(pd.to_datetime(["2026-01-01", "2026-01-03"])))

    def test_empty_frame(self):
        out = shadow_series(pd.DataFrame(), cfg=ShadowConfig())
        self.assertEqual(list(out.columns), list(RESULT_COLUMNS))
        self.assertTrue(out.empty)
        metrics = shadow_metrics(None)
        self.assertEqual(list(metrics.columns), list(METRIC_COLUMNS))
        self.assertTrue(metrics.empty)

    def test_missing_time_column_raises(self):
        with self.assertRaises(ValueError):
            shadow_series(pd.DataFrame({"open": [1], "high": [2], "low": [0], "close": [1]}))


class TestShadowThreshold(unittest.TestCase):
    def test_inclusive_boundary(self):
        """upper_ratio == 0.6 时命中上影线（>= 边界）。"""
        out = shadow_series(_bars([(10, 11.0, 10, 10.4)]), cfg=ShadowConfig())
        row = out.iloc[0]
        self.assertAlmostEqual(row["upper"], 0.6, places=9)
        self.assertAlmostEqual(row["body"], 0.4, places=9)
        self.assertAlmostEqual(row["upper_ratio"], 0.6, places=9)
        self.assertEqual(row["shadow_type"], "upper")

    def test_body_mult_inclusive_boundary(self):
        """占比门放松到 0.4 时，upper == body × min_body_mult 命中（>= 边界）。"""
        cfg = ShadowConfig(min_body_mult=2.0, min_range_ratio=0.4)
        out = shadow_series(_bars([(10, 13, 10, 11)]), cfg=cfg)  # upper=2, body=1, ratio=2/3
        self.assertEqual(out["shadow_type"].iloc[0], "upper")

    def test_body_mult_gate(self):
        """提高实体倍数门后，影线短于实体则不命中。"""
        df = _bars([(10, 13, 10, 11)])  # upper=2, body=1, total=3, ratio=2/3
        strict = shadow_series(df, cfg=ShadowConfig(min_body_mult=2.5, min_range_ratio=0.5))
        loose = shadow_series(df, cfg=ShadowConfig(min_body_mult=2.0, min_range_ratio=0.5))
        self.assertEqual(strict["shadow_type"].iloc[0], "none")
        self.assertEqual(loose["shadow_type"].iloc[0], "upper")

    def test_range_ratio_gate(self):
        """提高全幅占比门后，占比不足则不命中。"""
        df = _bars([(10, 13, 10, 11)])  # upper_ratio=2/3
        strict = shadow_series(df, cfg=ShadowConfig(min_body_mult=1.0, min_range_ratio=0.7))
        self.assertEqual(strict["shadow_type"].iloc[0], "none")

    def test_invalid_config_rejected(self):
        with self.assertRaises(ValueError):
            ShadowConfig(min_body_mult=-0.1)
        with self.assertRaises(ValueError):
            ShadowConfig(min_range_ratio=1.2)
        with self.assertRaises(ValueError):
            ShadowConfig(min_body_mult=float("nan"))

    def test_multi_bar_mixed_types(self):
        """混合序列逐根类型：upper / lower / both / none。"""
        df = _bars([
            (10, 13, 10, 11),    # upper_ratio=2/3 → upper
            (11, 11.2, 8.0, 10), # lower_ratio=2/3.2 → lower
            (10, 12, 8, 10),     # 比值 0.5/0.5，默认 0.6 下不达标 → none
            (10, 12.5, 9.8, 12), # none
        ])
        self.assertEqual(list(shadow_series(df, cfg=ShadowConfig())["shadow_type"]),
                         ["upper", "lower", "none", "none"])


class TestShadowAt(unittest.TestCase):
    def setUp(self):
        self.df = _bars([
            (10, 13, 10, 11),     # 01-01 upper
            (11, 11.2, 8.0, 10),  # 01-02 lower
            (10, 12, 8, 10),      # 01-03 none（0.5 < 0.6）
        ])

    def test_at_takes_last_bar_not_after(self):
        r = shadow_at(self.df, "2026-01-02 15:00", cfg=ShadowConfig(), period="daily")
        self.assertEqual(r.shadow_type, "lower")
        self.assertEqual(str(r.as_of.date()), "2026-01-02")
        self.assertEqual(r.period, "daily")
        self.assertAlmostEqual(r.lower, 2.0, places=9)

    def test_at_before_first_bar_returns_empty(self):
        r = shadow_at(self.df, "2025-12-31", cfg=ShadowConfig())
        self.assertIsInstance(r, ShadowResult)
        self.assertEqual(r.shadow_type, "none")
        self.assertIsNone(r.upper)
        self.assertIsNone(r.as_of)
        self.assertEqual(r.to_dict()["period"], "m60")

    def test_at_timezone_converted_to_shanghai(self):
        """带 UTC 时区的时间先转北京时间再比较。"""
        # 2026-01-01T16:30:00Z = 2026-01-02 00:30 北京时间 → 命中 01-02
        r = shadow_at(self.df, "2026-01-01T16:30:00Z", cfg=ShadowConfig())
        self.assertEqual(str(r.as_of.date()), "2026-01-02")
        self.assertEqual(r.shadow_type, "lower")

    def test_at_invalid_time_raises(self):
        with self.assertRaises(ValueError):
            shadow_at(self.df, "not-a-time", cfg=ShadowConfig())

    def test_at_index_out_of_range(self):
        from domains.candle_shadow.shadow import shadow_at_index
        self.assertEqual(shadow_at_index(self.df, -1).shadow_type, "none")
        self.assertEqual(shadow_at_index(self.df, 99).shadow_type, "none")


class TestLoadShadowConfig(unittest.TestCase):
    def test_default_config(self):
        cfg = load_shadow_config()
        self.assertEqual(cfg, ShadowConfig(min_body_mult=1.0, min_range_ratio=0.6))

    def test_custom_yaml(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.yaml"
            p.write_text(yaml.safe_dump({"candle_shadow": {
                "min_body_mult": 1.5, "min_range_ratio": 0.7,
            }}), encoding="utf-8")
            self.assertEqual(load_shadow_config(p),
                             ShadowConfig(min_body_mult=1.5, min_range_ratio=0.7))

    def test_missing_and_invalid_section_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.yaml"
            p.write_text("general: {}\n", encoding="utf-8")
            self.assertEqual(load_shadow_config(p), ShadowConfig())
            p.write_text(yaml.safe_dump({"candle_shadow": {
                "min_body_mult": "bad", "min_range_ratio": 2.0,
            }}), encoding="utf-8")
            self.assertEqual(load_shadow_config(p), ShadowConfig())


if __name__ == "__main__":
    unittest.main()

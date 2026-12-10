"""kdj_score 域单测：六档判定、时间点回溯、无未来信息、周期分档。"""

from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

from domains.kdj_score.api import (
    KdjScoreConfig,
    load_score_config,
    score_at,
    score_series,
)
from domains.kdj_score.scorer import STATES, score_at_index
from domains.signals.api import kdj_series, normalize_columns


def _make_df(closes: list[float], *, flat_range: bool = True,
             start: str = "2026-01-01") -> pd.DataFrame:
    high = [101.0] * len(closes) if flat_range else [c + 1 for c in closes]
    low = [79.0] * len(closes) if flat_range else [c - 1 for c in closes]
    return pd.DataFrame({
        "time": pd.date_range(start, periods=len(closes), freq="h"),
        "open": closes, "close": closes, "high": high, "low": low,
    })


def _sharp_cycle() -> pd.DataFrame:
    """10 平 → 急跌(死叉) → 拉升(金叉) → 回落(死叉) → 深跌 → 反弹。"""
    closes = ([100] * 10 + [88] * 6 + [92, 96, 100, 104, 108, 112]
              + [100] * 4 + [80] * 8 + [86, 92, 98, 104, 110, 116])
    return _make_df(closes, flat_range=False)


def _slow_recovery() -> pd.DataFrame:
    """死叉后 K 自下方缓慢贴近 D，但尚未上穿。"""
    closes = [100] * 9 + [80] + [80 + 0.1 * i for i in range(1, 31)]
    return _make_df(closes)


def _long_uptrend() -> pd.DataFrame:
    """金叉后长距离拉升，越过 far_bars 进入远离档。"""
    closes = [100] * 10 + [80] * 10 + [
        84, 88, 92, 96, 100, 104, 108, 112, 116, 120, 124, 128,
    ]
    return _make_df(closes, flat_range=False)


class KdjScoreStateTests(unittest.TestCase):
    """六档状态逐一命中。"""

    def setUp(self):
        self.cfg = KdjScoreConfig()
        self.df = _sharp_cycle()
        self.tbl = score_series(self.df, cfg=self.cfg)

    def row(self, idx):
        return self.tbl.iloc[idx]

    def test_insufficient_before_warmup(self):
        r = self.row(0)
        self.assertEqual(r.state, "insufficient")
        self.assertEqual(r.score, 0)

    def test_neutral_when_flat(self):
        r = self.row(8)
        self.assertEqual(r.state, "neutral")
        self.assertEqual(r.score, 0)

    def test_death_cross_negative(self):
        r = self.row(10)
        self.assertEqual(r.state, "death_cross")
        self.assertEqual(r.score, -10)
        self.assertEqual(r.cross_type, "death")
        self.assertEqual(r.age, 0)

    def test_just_golden_full_score_on_cross_bar(self):
        r = self.row(16)
        self.assertEqual(r.state, "just_golden")
        self.assertEqual(r.score, 10)
        self.assertEqual(r.cross_type, "golden")

    def test_just_golden_decays_by_age(self):
        self.assertEqual((self.row(17).state, self.row(17).score),
                         ("just_golden", 8))

    def test_wide_gap_penalty(self):
        # 金叉后 K−D 超过 wide_gap=12 → 再扣 2 分
        self.assertGreater(self.row(18).gap, self.cfg.wide_gap)
        self.assertEqual(self.row(18).score, 4)

    def test_aged_golden_linear_decay(self):
        r = self.row(19)
        self.assertEqual(r.state, "aged_golden")
        self.assertEqual(r.score, 3)

    def test_far_from_golden_negative(self):
        tbl = score_series(_long_uptrend(), cfg=self.cfg)
        r = tbl.iloc[27]
        self.assertEqual(r.state, "far_from_golden")
        self.assertEqual(r.score, -5)
        self.assertGreater(r.age, self.cfg.bars_for("m60").far_bars)

    def test_all_states_in_vocabulary_and_scores_bounded(self):
        self.assertLessEqual(set(self.tbl.state), set(STATES))
        scores = self.tbl.score.to_numpy()
        self.assertTrue(np.issubdtype(scores.dtype, np.integer))
        self.assertTrue(bool((scores >= -10).all() and (scores <= 10).all()))


class ImminentGoldenTests(unittest.TestCase):
    """「即将金叉」与新形态优先。"""

    def setUp(self):
        self.cfg = KdjScoreConfig()
        self.df = _slow_recovery()
        self.tbl = score_series(self.df, cfg=self.cfg)

    def test_approach_scores_positive_and_rises_toward_ten(self):
        s22, s23 = int(self.tbl.iloc[22].score), int(self.tbl.iloc[23].score)
        self.assertEqual(self.tbl.iloc[22].state, "imminent_golden")
        self.assertEqual(self.tbl.iloc[23].state, "imminent_golden")
        self.assertLess(s22, s23)
        self.assertLessEqual(s23, 10)
        self.assertLess(self.tbl.iloc[23].gap, 0)

    def test_new_form_overrides_old_death_cross(self):
        r = self.tbl.iloc[23]
        self.assertEqual(r.cross_type, "death")  # 最近一次交叉仍是死叉
        self.assertEqual(r.state, "imminent_golden")
        self.assertGreater(r.score, 0)


class TimeLookupTests(unittest.TestCase):
    """时间点回溯与无未来数据。"""

    def setUp(self):
        self.cfg = KdjScoreConfig()
        self.df = _sharp_cycle()

    def test_at_between_bars_uses_previous_bar(self):
        target = self.df["time"].iloc[16] + timedelta(minutes=30)
        r = score_at(self.df, target, cfg=self.cfg)
        self.assertEqual(r.as_of, self.df["time"].iloc[16])
        self.assertEqual((r.state, r.score), ("just_golden", 10))

    def test_timezone_aware_at(self):
        target = self.df["time"].iloc[16].tz_localize("Asia/Shanghai")
        r = score_at(self.df, target, cfg=self.cfg)
        self.assertEqual(r.as_of, self.df["time"].iloc[16])
        self.assertEqual(r.score, 10)

    def test_at_before_first_bar(self):
        r = score_at(self.df, "2025-12-31 00:00", cfg=self.cfg)
        self.assertEqual((r.score, r.state, r.as_of), (0, "insufficient", None))
        self.assertIn("早于首根", r.reason)

    def test_truncated_future_does_not_change_score(self):
        full = score_at_index(self.df, 16, self.cfg)
        cut = score_at(self.df.iloc[:17], self.df["time"].iloc[16], cfg=self.cfg)
        for field in ("score", "state", "gap", "age", "cross_type"):
            self.assertEqual(getattr(full, field), getattr(cut, field))
        self.assertAlmostEqual(full.k, cut.k)
        self.assertAlmostEqual(full.d, cut.d)

    def test_input_dataframe_not_modified(self):
        before = self.df.copy(deep=True)
        score_at(self.df, self.df["time"].iloc[16], cfg=self.cfg)
        score_series(self.df, cfg=self.cfg)
        pd.testing.assert_frame_equal(self.df, before)


class ConfigAndPeriodTests(unittest.TestCase):
    """配置加载与周期分档。"""

    def test_config_keys_from_repo_yaml(self):
        cfg = load_score_config()
        self.assertEqual(cfg.n, 9)
        self.assertEqual(cfg.near_band, 3.0)
        self.assertEqual(cfg.bars_for("m60").fresh_bars, 2)
        self.assertEqual(cfg.bars_for("m60").far_bars, 8)
        self.assertEqual(cfg.bars_for("daily").fresh_bars, 1)
        self.assertEqual(cfg.bars_for("daily").far_bars, 5)

    def test_missing_config_section_falls_back_to_defaults(self):
        with patch("domains.kdj_score.api.load_config", return_value={}):
            cfg = load_score_config()
        self.assertEqual(cfg, KdjScoreConfig())

    def test_daily_period_uses_own_fresh_window(self):
        df = _sharp_cycle()
        m60 = score_at_index(df, 18, KdjScoreConfig(), period="m60")
        daily = score_at_index(df, 18, KdjScoreConfig(), period="daily")
        self.assertEqual(m60.state, "just_golden")
        self.assertEqual(daily.state, "aged_golden")
        self.assertNotEqual(m60.score, daily.score)

    def test_kdj_values_match_signals_exactly(self):
        df = _sharp_cycle()
        k, d, j = kdj_series(normalize_columns(df))
        tbl = score_series(df)
        valid = tbl.k.notna()
        np.testing.assert_allclose(tbl.loc[valid, "k"], k[valid])
        np.testing.assert_allclose(tbl.loc[valid, "d"], d[valid])
        np.testing.assert_allclose(tbl.loc[valid, "j"], j[valid])


if __name__ == "__main__":
    unittest.main()

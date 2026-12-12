"""买点 KDJ 打分门单测：分数 >= min 才保留买点，卖点与其他过滤不变。"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from domains.kdj_score.api import KdjScoreConfig, score_series  # noqa: E402
from domains.signals.api import compute_indicators  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parents[1]


def _wave_df() -> pd.DataFrame:
    """三段起伏，ma7 口径有 3 个买点（15/23/28）与 3 个卖点。"""
    closes = ([10.0] * 15 +
              [11, 12, 13, 14, 13, 12, 11, 12, 13, 14, 15, 14, 13, 14, 15, 16])
    return pd.DataFrame({
        "time": pd.date_range("2026-11-02 10:30", periods=len(closes), freq="60min"),
        "open": [c - 0.5 for c in closes],
        "close": closes,
        "high": [c + 1 for c in closes],
        "low": [c - 1 for c in closes],
        "turnover": [1.5] * len(closes),
        "volume": [1000] * len(closes),
    })


class KdjScoreFilterTests(unittest.TestCase):
    def setUp(self):
        self.df = _wave_df()
        self.kw = dict(signal_mode="ma7", turnover_threshold=0.1)
        self.base = compute_indicators(self.df, **self.kw)
        self.buy_idx = list(self.base.index[self.base["buy"].fillna(False).to_numpy()])

    def _scores(self, by_idx):
        s = pd.Series([0.0] * len(self.df))
        for i, v in by_idx.items():
            s.iloc[int(i)] = v
        return s

    def test_threshold_keeps_ge_8_drops_lt_8(self):
        scores = self._scores({self.buy_idx[0]: 8, self.buy_idx[1]: 10,
                               self.buy_idx[2]: 7.99})
        out = compute_indicators(self.df, kdj_score_min=8, kdj_scores=scores, **self.kw)
        self.assertEqual(list(out.index[out["buy"].fillna(False).to_numpy()]),
                         self.buy_idx[:2])
        self.assertEqual(out["kdj_score"].iloc[self.buy_idx[0]], 8.0)

    def test_score_column_is_nan_when_gate_off(self):
        out = compute_indicators(self.df, **self.kw)
        self.assertIn("kdj_score", out.columns)
        self.assertTrue(out["kdj_score"].isna().all())

    def test_missing_scores_fails_fast(self):
        with self.assertRaisesRegex(ValueError, "kdj_scores"):
            compute_indicators(self.df, kdj_score_min=8, **self.kw)

    def test_length_mismatch_fails_fast(self):
        with self.assertRaisesRegex(ValueError, "长度"):
            compute_indicators(self.df, kdj_score_min=8,
                               kdj_scores=pd.Series([10.0] * (len(self.df) - 1)), **self.kw)

    def test_gate_off_is_bitwise_identical(self):
        out = compute_indicators(self.df, kdj_score_min=0,
                                 kdj_scores=self._scores({self.buy_idx[0]: 0}), **self.kw)
        for col in ("buy", "sell", "hold", "state", "cross_up", "cross_down"):
            self.assertTrue(out[col].equals(self.base[col]), col)

    def test_sell_unchanged_when_gate_on(self):
        scores = self._scores({self.buy_idx[0]: 10})
        out = compute_indicators(self.df, kdj_score_min=8, kdj_scores=scores, **self.kw)
        self.assertTrue(out["sell"].equals(self.base["sell"]))

    def test_both_signal_modes_apply_gate(self):
        for mode in ("ma7", "cross", "state"):
            with self.subTest(mode=mode):
                kw = dict(signal_mode=mode, turnover_threshold=0.1)
                base = compute_indicators(self.df, **kw)
                idx = list(base.index[base["buy"].fillna(False).to_numpy()])
                self.assertTrue(idx, mode)
                by_idx = {idx[0]: 10}
                if len(idx) > 1:
                    by_idx[idx[-1]] = 5
                scores = self._scores(by_idx)
                out = compute_indicators(self.df, kdj_score_min=8,
                                         kdj_scores=scores, **kw)
                self.assertEqual(list(out.index[out["buy"].fillna(False).to_numpy()]),
                                 [idx[0]])

    def test_main_calculate_uses_configured_threshold(self):
        cfg = copy.deepcopy(main.load_config())
        # 本用例只验证打分门，先关掉会掩盖买点的其他门
        cfg["buy_filter"].update(kdj_d_max=0.0, buy_close_pos_min=0.0,
                                ma7_max_dev_pct=0.0, kdj_score_min=8)
        cfg_off = copy.deepcopy(cfg)
        cfg_off["buy_filter"]["kdj_score_min"] = 0
        with patch.object(main, "load_score_config", return_value=KdjScoreConfig()):
            base = main.calculate(self.df, cfg_off, "m60")
            gated = main.calculate(self.df, cfg, "m60")
        scores = score_series(self.df, period="m60", cfg=KdjScoreConfig())["score"]
        expected = list(base.index[(base["buy"].fillna(False).to_numpy())
                                   & (scores.to_numpy() >= 8)])
        self.assertEqual(list(gated.index[gated["buy"].fillna(False).to_numpy()]), expected)
        self.assertLess(len(expected), len(base.index[base["buy"].fillna(False).to_numpy()]))

    def test_configs_declare_threshold(self):
        for name in ("config.yaml", "config.example.yaml"):
            with self.subTest(name=name):
                cfg = yaml.safe_load((PROJECT_DIR / name).read_text(encoding="utf-8"))
                value = cfg["buy_filter"]["kdj_score_min"]
                self.assertIsInstance(value, (int, float))
                self.assertGreaterEqual(value, 0)


if __name__ == "__main__":
    unittest.main()

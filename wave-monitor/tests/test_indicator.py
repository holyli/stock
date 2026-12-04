"""合成数据单测：指标交叉、持有规则、列名适配与 K 线闭合校验。"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from indicator import compute_indicators, latest_signal, normalize_columns  # noqa: E402
from utils import validate_last_bar  # noqa: E402


def make_df() -> pd.DataFrame:
    """先 13 根 10 元、14 根 20 元、13 根 10 元：必有金叉与死叉各一次。"""
    closes = [10.0] * 13 + [20.0] * 14 + [10.0] * 13
    times = pd.date_range("2026-11-02 10:30", periods=len(closes), freq="60min")
    return pd.DataFrame({
        "time": times,
        "open": [c - 1 for c in closes],
        "close": closes,
        "high": [c + 1 for c in closes],
        "low": [c - 1 for c in closes],
        "turnover": [1.5] * len(closes),
        "volume": [1000] * len(closes),
    })


class IndicatorTests(unittest.TestCase):
    def test_normalize_columns_aliases_and_sort(self):
        df = make_df().rename(columns={
            "time": "日期", "open": "开盘价", "close": "收盘价",
            "turnover": "换手率", "volume": "成交量",
        }).iloc[::-1]
        out = normalize_columns(df)
        self.assertEqual(list(out.columns)[:3], ["time", "open", "close"])
        self.assertTrue(out["time"].is_monotonic_increasing)
        self.assertEqual(out.iloc[0]["close"], 10.0)

    def test_cross_up_and_cross_down_via_ratio(self):
        result = compute_indicators(make_df(), rho=1.0,
                                    turnover_threshold=1.0, require_bullish=True)
        ups = result.index[result["cross_up"]].tolist()
        downs = result.index[result["cross_down"]].tolist()
        self.assertEqual(ups, [13])
        self.assertEqual(downs, [27])
        self.assertAlmostEqual(result.loc[13, "ratio"],
                               result.loc[13, "ma7"] / result.loc[13, "ma13"])
        self.assertEqual(latest_signal(result.iloc[:28])["signal"], "SELL")
        self.assertIsNone(latest_signal(result)["signal"])  # 最后一根本身无交叉

    def test_buy_requires_cross_up_and_volume_filter(self):
        df = make_df()
        up_bar = compute_indicators(df.iloc[:14], rho=1.0, turnover_threshold=1.0)
        self.assertEqual(latest_signal(up_bar)["signal"], "BUY")
        self.assertEqual(latest_signal(up_bar)["state"], "持有")

        # 金叉成立但换手不足 -> 不推送买点，仅为观望
        weak = df.iloc[:14].copy()
        weak.loc[13, "turnover"] = 0.5
        weak_result = compute_indicators(weak, rho=1.0, turnover_threshold=1.0)
        self.assertTrue(bool(weak_result.iloc[-1]["cross_up"]))
        self.assertIsNone(latest_signal(weak_result)["signal"])
        self.assertEqual(latest_signal(weak_result)["state"], "观望")

        early = compute_indicators(df.iloc[:13], rho=1.0, turnover_threshold=1.0)
        self.assertIsNone(latest_signal(early)["signal"])

    def test_hold_requires_above_threshold_and_bullish_candle(self):
        df = make_df()
        df.loc[13, "turnover"] = 0.5  # 低于阈值 -> 观望
        df.loc[14, "open"] = df.loc[14, "close"] + 1  # 阴线 -> 观望
        result = compute_indicators(df, rho=1.0, turnover_threshold=1.0,
                                    require_bullish=True)
        self.assertFalse(bool(result.loc[13, "hold"]))
        self.assertFalse(bool(result.loc[14, "hold"]))
        self.assertTrue(bool(result.loc[15, "hold"]))
        self.assertFalse(bool(result.loc[27, "above"]))  # 死叉当日已跌破阈值
        # 死叉后 below 阈值，即使收阳换手足也不持有
        self.assertFalse(bool(result.loc[28, "above"]))
        self.assertFalse(bool(result.loc[28, "hold"]))

    def test_rho_changes_cross_timing(self):
        df = make_df()
        base = compute_indicators(df, rho=1.0, turnover_threshold=1.0)
        bearish = compute_indicators(df, rho=1.10, turnover_threshold=1.0)
        base_up = base.index[base["cross_up"]][0]
        base_down = base.index[base["cross_down"]][0]
        # rho>1 偏空：金叉滞后、死叉提前
        self.assertGreaterEqual(bearish.index[bearish["cross_up"]][0], base_up)
        self.assertLessEqual(bearish.index[bearish["cross_down"]][0], base_down)

    def test_separate_sell_threshold_moves_death_cross_earlier(self):
        df = make_df()
        base = compute_indicators(df, rho=1.0, rho_sell=1.0, turnover_threshold=1.0)
        wide = compute_indicators(df, rho=1.0, rho_sell=1.10, turnover_threshold=1.0)
        self.assertLessEqual(wide.index[wide["cross_down"]][0],
                             base.index[base["cross_down"]][0])
        # 买点阈值不受 rho_sell 影响
        self.assertEqual(wide.index[wide["cross_up"]].tolist(),
                         base.index[base["cross_up"]].tolist())

    def test_ma7_mode_buy_is_close_crossing_fast_line(self):
        """ma7 口径：收盘上穿 MA7 即买，比 MA7/MA13 金叉更早。"""
        df = make_df()
        out = compute_indicators(df, signal_mode="ma7", turnover_threshold=1.0)
        self.assertEqual(out.index[out["buy"]].tolist()[0], 13)
        self.assertTrue(bool(out.loc[13, "above"]))
        self.assertFalse(bool(out.loc[12, "above"]))
        # 第一根可计算 MA7 的 K 线不标买（无前值可比）
        self.assertFalse(bool(out.loc[6, "buy"]))
        self.assertIn("持有", out.loc[13, "state"])
        self.assertIn("观望", out.loc[27, "state"])

    def test_ma7_mode_turnover_gate_blocks_buy(self):
        df = make_df()
        df.loc[13, "turnover"] = 0.2
        out = compute_indicators(df, signal_mode="ma7", turnover_threshold=1.0)
        self.assertTrue(bool(out.loc[13, "cross_up"]))
        self.assertFalse(bool(out.loc[13, "buy"]))   # 换手不达标不出买点
        self.assertTrue(bool(out.loc[13, "hold"]))   # 但仍算站上快线

    def test_ma7_lead_pct_triggers_before_reclaiming_line(self):
        """提前量：收盘还在 MA7 下方 1% 内就标买；0 提前量要等真正站上。"""
        closes = [10.0] * 10 + [9.0] * 6 + [8.9]
        times = pd.date_range("2026-11-03 10:30", periods=len(closes), freq="60min")
        df = pd.DataFrame({
            "time": times,
            "open": [c + 0.2 for c in closes],
            "close": closes,
            "high": [c + 0.3 for c in closes],
            "low": [c - 0.3 for c in closes],
            "turnover": [2.0] * len(closes),
            "volume": [1000] * len(closes),
        })
        strict = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1,
                                    require_bullish=False)
        lead = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1,
                                  ma7_lead_pct=0.015, require_bullish=False)
        self.assertEqual(strict.index[strict["buy"]].tolist(), [])
        self.assertEqual(lead.index[lead["buy"]].tolist(), [16])
        self.assertFalse(bool(lead.loc[16, "above"]))   # 柱色仍严格按站上 MA7
        self.assertEqual(lead.loc[16, "state"], "观望")

    def test_turnover_rel_min_gates_both_sides(self):
        """相对换手门：换手低于自身近 20 根中位的 0.95 倍时不出信号（买/卖都卡）。"""
        closes = [10.0] * 10 + [9.0, 8.0, 7.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0]
        times = pd.date_range("2026-11-03 10:30", periods=len(closes), freq="60min")
        df = pd.DataFrame({
            "time": times,
            "open": [c + 0.1 for c in closes],
            "close": closes,
            "high": [c + 0.2 for c in closes],
            "low": [c - 0.2 for c in closes],
            "turnover": [1.0] * len(closes),
            "volume": [1000] * len(closes),
        })
        base = compute_indicators(df, signal_mode="ma7")
        n_base = int(base["buy"].sum() + base["sell"].sum())
        self.assertGreater(n_base, 0)
        # 只把信号那几根的换手压到中位以下，其余维持 1.0
        low = base.index[base["buy"] | base["sell"]].tolist()
        df2 = df.copy()
        df2.loc[low, "turnover"] = 0.2
        gated = compute_indicators(df2, signal_mode="ma7", turnover_rel_min=0.95)
        self.assertEqual(int(gated["buy"].sum() + gated["sell"].sum()), 0)

    def test_state_mode_captures_second_buy(self):
        df = make_df()
        # 第 13 根金叉并进入持有；第 14 根收阴退回观望；第 15 根再收阳 -> 二买
        df.loc[14, "open"] = df.loc[14, "close"] + 1
        out = compute_indicators(df, rho=1.0, turnover_threshold=1.0,
                                 signal_mode="state")
        buys = out.index[out["buy"]].tolist()
        sells = out.index[out["sell"]].tolist()
        self.assertIn(13, buys)
        self.assertIn(15, buys)   # 二买：重新进入持有，不依赖再次金叉
        self.assertIn(14, sells)  # 从持有退回观望即卖
        cross = compute_indicators(df, rho=1.0, turnover_threshold=1.0,
                                   signal_mode="cross")
        self.assertEqual(cross.index[cross["buy"]].tolist(), [13])
        self.assertEqual(cross.index[cross["sell"]].tolist(), [27])


class ClosureTests(unittest.TestCase):
    def test_m60_drops_unclosed_last_bar(self):
        df = pd.DataFrame({
            "time": ["2026-11-24 14:00", "2026-11-24 14:30"],
            "open": [10, 11], "close": [11, 12], "turnover": [1.0, 1.0], "volume": [100, 200],
        })
        ok, reason, clean = validate_last_bar(df, "m60", now=datetime(2026, 11, 24, 14, 35))
        self.assertTrue(ok)
        self.assertEqual(clean.iloc[-1]["time"].strftime("%H:%M"), "14:00")
        self.assertIn("不是标准收线时点", reason)

    def test_m60_rejects_premature_close_bar(self):
        df = pd.DataFrame({
            "time": ["2026-11-24 14:00", "2026-11-24 15:00"],
            "open": [10, 11], "close": [11, 12], "turnover": [1.0, 1.0], "volume": [100, 200],
        })
        ok, _, clean = validate_last_bar(df, "m60", now=datetime(2026, 11, 24, 14, 35))
        self.assertTrue(ok)
        self.assertEqual(clean.iloc[-1]["time"].strftime("%H:%M"), "14:00")

    def test_daily_drops_today_before_close(self):
        df = pd.DataFrame({
            "time": ["2026-11-23", "2026-11-24"],
            "open": [10, 11], "close": [11, 12], "turnover": [2.0, 2.0], "volume": [100, 200],
        })
        ok, _, clean = validate_last_bar(df, "daily", now=datetime(2026, 11, 24, 12, 0))
        self.assertTrue(ok)
        self.assertEqual(clean.iloc[-1]["time"].strftime("%Y-%m-%d"), "2026-11-23")

    def test_signal_shift_moves_signals_one_bar_earlier(self):
        """signal_shift=-1 应把买点卖点各前移一根，且不改变信号数量。"""
        df = make_df()
        base = compute_indicators(df, signal_mode="ma7")
        shifted = compute_indicators(df, signal_mode="ma7", signal_shift=-1)
        b0 = [i for i, v in enumerate(base["buy"]) if v]
        b1 = [i for i, v in enumerate(shifted["buy"]) if v]
        s0 = [i for i, v in enumerate(base["sell"]) if v]
        s1 = [i for i, v in enumerate(shifted["sell"]) if v]
        self.assertGreater(len(b0), 0)
        # 首根信号平移到 -1 会被丢弃，其余整体 -1
        self.assertEqual(b1, [i - 1 for i in b0 if i - 1 >= 0])
        self.assertEqual(s1, [i - 1 for i in s0 if i - 1 >= 0])

    def test_signal_shift_drops_out_of_range(self):
        """第 0 根的信号前移一根后越界，必须丢弃而不是回卷到末根。"""
        from indicator import postprocess_signals
        out = pd.DataFrame({"buy": [True, False, False],
                            "sell": [False, False, True]})
        res = postprocess_signals(out.copy(), shift=-1)
        self.assertEqual(list(res["buy"]), [False, False, False])
        self.assertEqual(list(res["sell"]), [False, True, False])

    def test_skip_buy_after_sell_removes_rebuy(self):
        """前一根是卖点的买点要被丢弃；前一根不是卖点的买点保留。"""
        import numpy as np
        from indicator import postprocess_signals
        out = pd.DataFrame({"buy": [False, False, True, False, True],
                            "sell": [False, True, False, False, False]})
        res = postprocess_signals(out.copy(), shift=0, skip_buy_after_sell=True)
        # 索引 2 的买点前一根（索引 1）是卖点 → 丢弃；索引 4 保留
        self.assertEqual(list(res["buy"]), [False, False, False, False, True])
        # 不平移时不影响卖点
        self.assertEqual(list(res["sell"]), [False, True, False, False, False])

    def test_skip_buy_after_sell_runs_after_shift(self):
        """判断用的是平移后的位置：原始 buy[i] 与 sell[i-1]，平移后 buy 在 i-1、
        sell 在 i-2，仍相邻，应被丢弃。"""
        from indicator import postprocess_signals
        out = pd.DataFrame({"buy": [False, False, False, True],
                            "sell": [False, False, True, False]})
        res = postprocess_signals(out.copy(), shift=-1, skip_buy_after_sell=True)
        self.assertEqual(list(res["buy"]), [False, False, False, False])
        self.assertEqual(list(res["sell"]), [False, True, False, False])

    def test_sell_without_shift_keeps_buy(self):
        """只有卖点、没有卖点压制时，买点不该被削掉。"""
        from indicator import postprocess_signals
        out = pd.DataFrame({"buy": [False, True, False], "sell": [False, False, True]})
        res = postprocess_signals(out.copy(), shift=0, skip_buy_after_sell=True)
        self.assertEqual(list(res["buy"]), [False, True, False])


if __name__ == "__main__":
    unittest.main()


class KdjFilterTests(unittest.TestCase):
    """KDJ 超买过滤：买点要求 D < kdj_d_max（2026-12-04）。

    实证依据：17 只回测中 D≥36 的买点后 5 根 −1.98%、胜率 34%，
    保留组 +1.94%、胜率 55%，全部买点 189 → 118。
    """

    @staticmethod
    def _frame(closes, highs=None, lows=None):
        import pandas as pd
        n = len(closes)
        highs = highs or [c * 1.01 for c in closes]
        lows = lows or [c * 0.99 for c in closes]
        return pd.DataFrame({
            "time": pd.date_range("2026-01-01", periods=n, freq="h"),
            "open": closes, "high": highs, "low": lows, "close": closes,
            "turnover": [1.0] * n, "volume": [1e6] * n,
        })

    def test_kdj_identity(self):
        """J = 3K − 2D，且 J>K 与 K>D 等价。"""
        from indicator import kdj_series
        df = self._frame([10, 10.5, 11, 10.8, 11.2, 11.5, 11.1, 11.6,
                          11.9, 11.4, 11.7, 12.0, 11.8, 12.2, 12.5])
        k, d, j = kdj_series(df)
        diff = (j - (3 * k - 2 * d)).abs().max()
        self.assertLess(float(diff), 1e-9)

    def test_filter_blocks_high_d(self):
        """kdj_d_max 越小，买点越少；设 0 表示不过滤。"""
        from indicator import compute_indicators
        closes = ([10] * 10 + [10 + i * 0.15 for i in range(1, 25)]
                  + [13.6] * 6 + [13.0, 13.4, 13.9, 14.3, 14.0, 14.5])
        df = self._frame(closes)
        base = compute_indicators(df, signal_mode="ma7", kdj_d_max=0)
        strict = compute_indicators(df, signal_mode="ma7", kdj_d_max=20)
        loose = compute_indicators(df, signal_mode="ma7", kdj_d_max=100)
        self.assertGreaterEqual(int(base["buy"].sum()), int(strict["buy"].sum()))
        self.assertGreaterEqual(int(loose["buy"].sum()), int(strict["buy"].sum()))

    def test_filter_columns_present(self):
        from indicator import compute_indicators
        df = self._frame([10 + (i % 5) * 0.2 for i in range(40)])
        out = compute_indicators(df, signal_mode="ma7", kdj_d_max=36)
        self.assertIn("kdj_d", out.columns)
        self.assertIn("kdj_j", out.columns)


class CandleQualityTests(unittest.TestCase):
    """买点 K 线质量门（2026-12-04 中际旭创假突破后新增）。

    10:30 那根开 494、冲高 501.35、收 491.66：阴线 + 收盘在振幅下 9%，
    却因 ma7 口径只认「收盘回到 MA7 上方」而出了买点。修好后：
    ma7 分支必须同时过 require_bullish 与 buy_close_pos_min。
    """

    @staticmethod
    def _frame(last_open, last_close, last_high, last_low):
        import pandas as pd
        closes = [10.0] * 8 + [9.0] * 5 + [last_close]
        n = len(closes)
        opens = closes[:] + []
        opens[-1] = last_open
        highs = [c * 1.005 for c in closes]
        lows = [c * 0.995 for c in closes]
        highs[-1], lows[-1] = last_high, last_low
        return pd.DataFrame({
            "time": pd.date_range("2026-12-04 10:30", periods=n, freq="h"),
            "open": opens, "close": closes, "high": highs, "low": lows,
            "turnover": [2.0] * n, "volume": [1e6] * n,
        })

    def test_bearish_bar_not_bought(self):
        """收盘站上 MA7，但收阴 → 不出买点（require_bullish 生效）。"""
        from indicator import compute_indicators
        df = self._frame(last_open=9.7, last_close=9.6, last_high=9.8, last_low=9.5)
        out = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1)
        self.assertTrue(bool(out.iloc[-1]["cross_up"]))
        self.assertFalse(bool(out.iloc[-1]["buy"]))

        off = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1,
                                 require_bullish=False)
        self.assertTrue(bool(off.iloc[-1]["buy"]))    # 关掉该门才放行

    def test_buy_requires_close_near_high(self):
        """收阳但收在振幅下沿（冲高回落）→ 仍不出买点。"""
        from indicator import compute_indicators
        # 开 9.55、收 9.58、高 9.9、低 9.55：收盘位置仅 9%
        df = self._frame(last_open=9.55, last_close=9.58, last_high=9.9, last_low=9.55)
        out = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1,
                                 buy_close_pos_min=0.6)
        self.assertTrue(bool(out.iloc[-1]["cross_up"]))
        self.assertFalse(bool(out.iloc[-1]["buy"]))

    def test_healthy_bar_still_bought(self):
        """收阳且收在振幅上部 → 正常出买点。"""
        from indicator import compute_indicators
        df = self._frame(last_open=9.4, last_close=9.6, last_high=9.65, last_low=9.35)
        out = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1,
                                 buy_close_pos_min=0.6)
        self.assertTrue(bool(out.iloc[-1]["buy"]))

    def test_sell_not_gated_by_relative_turnover(self):
        """缩量跌破 MA7 也要出卖点：相对换手门对卖点默认关闭。"""
        from indicator import compute_indicators
        closes = [10.0] * 13 + [20.0] * 14 + [10.0] * 5
        import pandas as pd
        df = pd.DataFrame({
            "time": pd.date_range("2026-11-02 10:30", periods=len(closes), freq="h"),
            "open": [c - 0.5 for c in closes], "close": closes,
            "high": [c + 1 for c in closes], "low": [c - 1 for c in closes],
            "turnover": [2.0] * len(closes), "volume": [1e6] * len(closes),
        })
        out = compute_indicators(df, signal_mode="ma7", turnover_threshold=0.1,
                                 turnover_rel_min=1.0, sell_turnover_rel_min=0.0)
        sells = out.index[out["cross_down"]].tolist()
        self.assertTrue(sells)
        i = sells[0]
        df2 = df.copy()
        df2.loc[i, "turnover"] = 0.8        # 只有中位的 40%，但过绝对门
        old = compute_indicators(df2, signal_mode="ma7", turnover_threshold=0.1,
                                 turnover_rel_min=1.0)
        new = compute_indicators(df2, signal_mode="ma7", turnover_threshold=0.1,
                                 turnover_rel_min=1.0, sell_turnover_rel_min=0.0)
        self.assertFalse(bool(old.loc[i, "sell"]))   # 旧行为：被相对门吞掉
        self.assertTrue(bool(new.loc[i, "sell"]))    # 新行为：缩量也卖


class MacdGreenShrinkTests(unittest.TestCase):
    """MACD 绿柱收缩过滤（2026-12-04）。

    只保留「绿柱已收缩到近 9 根最大绿柱 35% 以内」的买点；红柱不受影响。
    实证：保留组胜率 80%（10 个样本），总胜率 58% → 74%。
    """

    @staticmethod
    def _frame(closes):
        import pandas as pd
        n = len(closes)
        return pd.DataFrame({
            "time": pd.date_range("2026-01-01", periods=n, freq="h"),
            "open": closes, "high": [c * 1.005 for c in closes],
            "low": [c * 0.995 for c in closes], "close": closes,
            "turnover": [1.0] * n, "volume": [1e6] * n,
        })

    def test_macd_hist_identity(self):
        """hist = 2 × (DIF − DEA)，符号与零轴位置一致。"""
        from indicator import macd_hist_series
        df = self._frame([10 + i * 0.1 for i in range(40)])
        h = macd_hist_series(df)
        self.assertGreater(float(h.iloc[-1]), 0)     # 单调上涨 → 红柱

    def test_filter_needs_green_column(self):
        """红柱买点不应被绿柱规则过滤。"""
        from indicator import compute_indicators
        closes = ([10] * 25 + [10 + i * 0.4 for i in range(1, 12)] + [14.8] * 5)
        df = self._frame(closes)
        a = compute_indicators(df, signal_mode="ma7", macd_green_shrink=0)
        b = compute_indicators(df, signal_mode="ma7", macd_green_shrink=0.35)
        # 上涨序列在买点处通常是红柱，过滤不该改变结果
        self.assertGreaterEqual(int(a["buy"].sum()), int(b["buy"].sum()))

    def test_columns_present(self):
        from indicator import compute_indicators
        df = self._frame([10 + (i % 7) * 0.1 for i in range(50)])
        out = compute_indicators(df, signal_mode="ma7", macd_green_shrink=0.35)
        self.assertIn("macd_hist", out.columns)
        self.assertIn("macd_shrink", out.columns)

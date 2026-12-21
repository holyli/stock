"""market_trend 域单测：指标、结构、方向、短线计数、关键位、环境、缓存、看板容错。

全部纯函数/本地数据，不联网、不写运行时账本。
"""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from domains.market_trend import engine
from domains.market_trend.source import (IndexCache, _last_week_close_date, _parse_kline,
                                         _load_breadth_cache, _save_breadth_cache,
                                         fetch_breadth)


def _ohlc(closes: list[float], highs=None, lows=None, amount=1000.0) -> pd.DataFrame:
    n = len(closes)
    highs = highs or [c + 5 for c in closes]
    lows = lows or [c - 5 for c in closes]
    return pd.DataFrame({
        "trade_date": pd.date_range("2025-01-01", periods=n, freq="B"),
        "open": closes, "high": highs, "low": lows, "close": closes,
        "volume": [1000.0] * n, "amount": [amount] * n,
    })


def _uptrend(n=120, base=3000.0, step=4.0) -> pd.DataFrame:
    closes = [base + step * i for i in range(n)]
    return _ohlc(closes)


def _downtrend(n=120, base=3600.0, step=4.0) -> pd.DataFrame:
    closes = [base - step * i for i in range(n)]
    return _ohlc(closes)


class IndicatorTests(unittest.TestCase):
    def test_sma_basic(self):
        s = pd.Series([1, 2, 3, 4, 5], dtype=float)
        out = engine.sma(s, 3)
        self.assertTrue(np.isnan(out.iloc[0]))
        self.assertTrue(np.isnan(out.iloc[1]))
        self.assertAlmostEqual(out.iloc[2], 2.0)
        self.assertAlmostEqual(out.iloc[4], 4.0)

    def test_macd_formula(self):
        close = pd.Series([float(x) for x in range(1, 60)])
        m = engine.macd(close, {"fast": 12, "slow": 26, "signal": 9})
        self.assertAlmostEqual(m["hist"].iloc[-1], 2 * (m["dif"].iloc[-1] - m["dea"].iloc[-1]))

    def test_boll_formula(self):
        close = pd.Series([float(x % 7) for x in range(50)])
        b = engine.boll(close, {"n": 20, "k": 2.0})
        self.assertAlmostEqual(b["upper"].iloc[-1], b["mid"].iloc[-1] + 2 * close.iloc[-20:].std())

    def test_atr_positive(self):
        d = _ohlc([10 + i * 0.1 for i in range(40)], amount=1.0)
        a = engine.atr(d, 14)
        self.assertTrue((a.dropna() > 0).all())

    def test_indicators_adds_all_columns(self):
        d = engine.indicators(_uptrend(300), engine.load_config({}))
        for col in ("ma5", "ma20", "ma60", "ma120", "ma250", "macd_dif",
                    "boll_mid", "atr", "amt_ma5", "amt_ma20"):
            self.assertIn(col, d.columns)

    def test_ma_direction_up_down_flat(self):
        s = pd.Series([100.0] * 10)
        self.assertEqual(engine.ma_direction(s, 9, 1.0), "flat")
        s2 = pd.Series([100.0 + i for i in range(10)])
        self.assertEqual(engine.ma_direction(s2, 9, 1.0), "up")
        s3 = pd.Series([100.0 - i for i in range(10)])
        self.assertEqual(engine.ma_direction(s3, 9, 1.0), "down")


class StructureTests(unittest.TestCase):
    def test_swing_finds_highs_and_lows(self):
        closes = [10, 12, 10, 14, 10, 16, 10]
        highs = [c + 0.5 for c in closes]
        highs[1] = 20.0   # 局部高点
        highs[3] = 21.0
        lows = [c - 0.5 for c in closes]
        lows[2] = 2.0     # 局部低点
        lows[4] = 1.0
        d = engine.indicators(_ohlc(closes, highs, lows), engine.load_config({}))
        sw = engine.find_swings(d, 2, 0.0)
        self.assertIn("high", set(sw["kind"]))
        self.assertIn("low", set(sw["kind"]))

    def test_swing_structure_higher_and_lower(self):
        sw = pd.DataFrame({"kind": ["low", "low", "low"], "price": [10, 11, 12]})
        self.assertEqual(engine.swing_structure(sw, "low"), "higher")
        sw2 = pd.DataFrame({"kind": ["high", "high", "high"], "price": [12, 11, 10]})
        self.assertEqual(engine.swing_structure(sw2, "high"), "lower")

    def test_pivot_state_inside_outside(self):
        piv = {"zg": 100.0, "zd": 90.0, "zz": 95.0}
        self.assertEqual(engine.pivot_state(95, piv), "中枢震荡")
        self.assertEqual(engine.pivot_state(101, piv), "向上离开")
        self.assertEqual(engine.pivot_state(89, piv), "向下离开")
        self.assertEqual(engine.pivot_state(95, None), "无中枢")

    def test_find_gaps_up_and_down(self):
        # day0 high=11；day1 low=12.5 → 向上缺口(11,12.5)，之后收盘维持 13+ 不回补
        # day3 high=9 < day2 low=10 → 向下缺口(9,10)，末尾无后续K线自然未回补
        d = pd.DataFrame({
            "trade_date": pd.date_range("2025-01-01", periods=4, freq="B"),
            "open": [10, 13, 13, 8], "high": [11, 14, 14, 9],
            "low": [9, 12.5, 10, 7], "close": [10.5, 13.5, 13.5, 8.5],
            "volume": [100.0] * 4, "amount": [1000.0] * 4,
        })
        gaps = engine.find_gaps(d)
        self.assertTrue(any(g["kind"] == "up" for g in gaps))
        self.assertTrue(any(g["kind"] == "down" for g in gaps))


class DirectionTests(unittest.TestCase):
    def test_uptrend_is_bullish(self):
        cfg = engine.load_config({})
        res = engine.direction(_uptrend(300), cfg)
        self.assertEqual(res["mid"], "中期多头")

    def test_downtrend_is_bearish(self):
        cfg = engine.load_config({})
        res = engine.direction(_downtrend(300), cfg)
        self.assertEqual(res["mid"], "中期空头")

    def test_short_data_returns_insufficient(self):
        res = engine.direction(_ohlc([1, 2, 3]), engine.load_config({}))
        self.assertEqual(res["mid"], "数据不足")

    def test_switch_conditions_three_states(self):
        for mid in ("中期多头", "中期空头", "震荡"):
            sw = engine.switch_conditions({"mid": mid})
            self.assertIn("strong_to", sw)
            self.assertIn("weak_to", sw)
            self.assertTrue(sw["strong_to"] and sw["weak_to"])


class ShortCountTests(unittest.TestCase):
    def test_score_range_and_env(self):
        cfg = engine.load_config({})
        d = engine.indicators(_uptrend(300), cfg)
        d["sar_bull"] = True
        out = engine.short_count(d, None, cfg)
        self.assertIsNotNone(out["score"])
        self.assertTrue(0 <= out["score"] <= 10)
        self.assertEqual(out["breadth_flag"], "N/A")

    def test_width_available_counts_s8(self):
        cfg = engine.load_config({})
        d = engine.indicators(_uptrend(300), cfg)
        d["sar_bull"] = True
        breadth = {"up_ratio": 0.7, "new_high": 100, "new_low": 10, "limit_net": 20}
        out = engine.short_count(d, breadth, cfg)
        self.assertTrue(out["flags"]["S8"] is True)
        self.assertTrue(out["flags"]["S9"] is True)
        self.assertEqual(out["breadth_flag"], "OK")

    def test_width_missing_flags_none_not_counted(self):
        cfg = engine.load_config({})
        d = engine.indicators(_uptrend(300), cfg)
        d["sar_bull"] = False
        out = engine.short_count(d, None, cfg)
        self.assertIsNone(out["flags"]["S8"])
        self.assertIsNone(out["flags"]["S9"])


class KeyLevelTests(unittest.TestCase):
    def test_key_levels_returns_zones(self):
        cfg = engine.load_config({})
        d = _uptrend(300)
        out = engine.key_levels(d, cfg)
        self.assertIn("pressure", out)
        self.assertIn("support", out)
        if out["pressure"]:
            self.assertLess(out["pressure"]["lower"], out["pressure"]["upper"])

    def test_key_levels_empty_data_safe(self):
        out = engine.key_levels(pd.DataFrame(), engine.load_config({}))
        self.assertIn("info", out)

    def test_merge_by_side_keeps_below_and_above_separate(self):
        """回归：现价下方密集候选不得被上方候选跨价吞并（恒指12-18缺陷）。

        复现场景：下方 21714/21928/21929，上方 22167~22348，merge_thr=350，
        全部相邻间距<350。旧逻辑会连成一条链、滚动平均抬高组心到现价上方导致
        支撑侧为空；新逻辑分侧后下组心必<=现价、上组心必>现价。
        """
        close = 22006.64
        thr = 348.87
        cands = [
            {"price": 21714.37, "source": "swing_low", "hits": 1, "vol": False},
            {"price": 21928.18, "source": "gap", "hits": 1, "vol": False},
            {"price": 21929.93, "source": "gap", "hits": 1, "vol": False},
            {"price": 22167.57, "source": "gap", "hits": 1, "vol": False},
            {"price": 22348.07, "source": "ma20", "hits": 1, "vol": False},
        ]
        merged = engine.merge_by_side(cands, thr, close)
        below = [g for g in merged if g["price"] <= close]
        above = [g for g in merged if g["price"] > close]
        # 两侧各自成组，且合并后组心都不越过现价
        self.assertEqual(len(below), 1, "下方候选应合并为 1 组")
        self.assertEqual(len(above), 1, "上方候选应合并为 1 组")
        self.assertLess(below[0]["price"], close)
        self.assertGreater(above[0]["price"], close)
        # 下方组心仍在下方（旧逻辑会被抬高到 22000+）
        self.assertLess(below[0]["price"], 21900)

    def test_zone_point_resonance_uses_raw_mean(self):
        """多来源共振 → 用原始价算术均值；单来源 → 用区间中值。"""
        # 共振：两个不同来源
        g = {"price": 102.0, "sources": ["ma20", "gap"], "prices": [100.0, 105.0]}
        point, basis = engine.zone_point(g, 99.0, 105.0)
        self.assertEqual(point, 102.5)          # (100+105)/2，非区间中值 102.0
        self.assertEqual(basis, "resonance")
        # 单来源：退回区间中值
        g2 = {"price": 102.0, "sources": ["gap"], "prices": [100.0, 105.0]}
        point2, basis2 = engine.zone_point(g2, 99.0, 105.0)
        self.assertEqual(point2, 102.0)
        self.assertEqual(basis2, "mid")
        # 无原始价：退回中值
        point3, basis3 = engine.zone_point({"sources": []}, 100.0, 106.0)
        self.assertEqual(point3, 103.0)
        self.assertEqual(basis3, "mid")

    def test_zone_point_picks_densest_cluster_not_global_mean(self):
        """取点拟合到不同来源最密集重合价，不被较远的单来源候选拉偏（用户 12-21）。

        上证 12-18 支撑组：缺口 3526/3539(同源) + 摆动低点 3574 + 中枢下沿 3574，
        全体均值 3553.47，但两渠道精确重合在 3574 → 应取 3574。
        """
        g = {"prices": [3526.34, 3539.01, 3574.27, 3574.27],
             "sources": ["gap", "gap", "swing_low", "pivot_zd"]}
        point, basis = engine.zone_point(g, 3530.0, 3570.0, tolerance=7.0)
        self.assertEqual(point, 3574.27)          # 密度峰值，非全体均值 3553.47
        self.assertEqual(basis, "resonance")
        # 默认容差 0（仅精确同价）：仍取 3574（两来源精确同价）
        self.assertEqual(engine.zone_point(g, 3530.0, 3570.0)[0], 3574.27)
        # 无重合（每个价单来源、来源各异）→ 退回全体均值
        g2 = {"prices": [100.0, 110.0], "sources": ["gap", "ma20"]}
        self.assertEqual(engine.zone_point(g2, 95.0, 115.0, tolerance=2.0)[0], 105.0)

    def test_key_level_zones_have_point_and_basis(self):
        cfg = engine.load_config({})
        out = engine.key_levels(_uptrend(300), cfg)
        for key in ("pressure", "support"):
            z = out.get(key)
            if z:
                self.assertIn("point", z)
                self.assertIn(z["basis"], ("resonance", "mid"))
                self.assertIn(z["strength"], ("强", "中等", "一般"))
                self.assertLessEqual(z["lower"], z["point"])
                self.assertGreaterEqual(z["upper"], z["point"])

    def test_zone_strength_three_tiers(self):
        """强度分档：≥4强 / =3中等 / ≤2一般。"""
        # 3来源(3)+重要(1)+测试(1)=5 → 强
        self.assertEqual(engine.zone_strength(
            {"sources": ["gap", "ma20", "swing_low"], "hits": 2, "vol": False})[0], "强")
        # 2来源(2)+重要(1)=3 → 中等
        self.assertEqual(engine.zone_strength(
            {"sources": ["gap", "ma20"], "hits": 1, "vol": False})[0], "中等")
        # 单来源(1)+重要(1)=2 → 一般
        self.assertEqual(engine.zone_strength(
            {"sources": ["gap"], "hits": 1, "vol": False})[0], "一般")
        # 单来源非重要+放量 = 1+0+1=2 → 一般
        self.assertEqual(engine.zone_strength(
            {"sources": ["ma20"], "hits": 1, "vol": True})[0], "一般")
        # 2来源(2)+重要(1)+放量(1)=4 → 强
        self.assertEqual(engine.zone_strength(
            {"sources": ["gap", "ma60"], "hits": 1, "vol": True})[0], "强")

    def test_zone_strength_resonance_with_mid_anchors(self):
        """与中线锚点共振才判强；不共振则按质量降为中等/一般。"""
        # 点位贴近 MA60(3610)、阈值 10 → 强（即使单来源）
        g = {"sources": ["gap"], "hits": 1, "vol": False, "point": 3612.0}
        self.assertEqual(engine.zone_strength(g, [3610.0, 3680.0], 10.0)[0], "强")
        # 不共振：多来源质量达标 → 中等
        g2 = {"sources": ["gap", "ma20"], "hits": 1, "vol": False, "point": 3553.0}
        self.assertEqual(engine.zone_strength(g2, [3610.0, 3680.0], 10.0)[0], "中等")
        # 不共振：单一普通来源 → 一般
        g3 = {"sources": ["ma20"], "hits": 1, "vol": False, "point": 3553.0}
        self.assertEqual(engine.zone_strength(g3, [3610.0, 3680.0], 10.0)[0], "一般")

    def test_key_levels_picks_strongest_not_nearest(self):
        """选点按最高质量分，不再按离现价最近；zone 带 mid_resonance 字段。"""
        cfg = engine.load_config({})
        out = engine.key_levels(_uptrend(300), cfg)
        for k in ("pressure", "support"):
            z = out.get(k)
            if z:
                self.assertIn("mid_resonance", z)
                self.assertIsInstance(z["mid_resonance"], bool)
                self.assertIn(z["strength"], ("强", "中等", "一般"))

    def test_merge_by_side_keeps_raw_prices(self):
        cands = [
            {"price": 100.0, "source": "ma20", "hits": 1, "vol": False},
            {"price": 101.0, "source": "gap", "hits": 1, "vol": False},
        ]
        merged = engine.merge_by_side(cands, 5.0, 105.0)
        self.assertEqual(merged[0]["prices"], [100.0, 101.0])

    def test_merge_by_side_all_below_or_all_above(self):
        """全部在现价一侧时，另一侧为空，不产生伪组。"""
        cands = [
            {"price": 100.0, "source": "gap", "hits": 1, "vol": False},
            {"price": 101.0, "source": "gap", "hits": 1, "vol": False},
        ]
        merged = engine.merge_by_side(cands, 5.0, 105.0)
        self.assertTrue(all(g["price"] <= 105.0 for g in merged))
        self.assertEqual(len(merged), 1)


class EnvironmentTests(unittest.TestCase):
    def test_all_bullish_is_strong(self):
        res = [{"mid": "中期多头", "close_above_ma60": True, "vol_price": "放量上涨"} for _ in range(4)]
        self.assertEqual(engine.classify_environment(res), "强势")

    def test_all_bearish_is_weak_or_systemic(self):
        res = [{"mid": "中期空头", "close_above_ma60": False, "vol_price": "放量下跌"} for _ in range(4)]
        self.assertIn(engine.classify_environment(res), ("弱势", "系统性弱势"))

    def test_cross_market_consistency(self):
        results = [
            {"code": "sh000001", "mid": "中期多头"},
            {"code": "sz399006", "mid": "中期多头"},
            {"code": "hkHSI", "mid": "中期多头"},
            {"code": "hkHSTECH", "mid": "中期多头"},
        ]
        out = engine.cross_market(results, {})
        self.assertEqual(out["consistency"], "一致多头")

    def test_relative_strength(self):
        base = pd.Series([100 + i for i in range(80)])
        other = pd.Series([100 + i * 1.5 for i in range(80)])
        out = engine.relative_strength({"sh000001": base, "sz399006": other}, "sh000001", 20)
        self.assertGreater(out["sz399006"]["rs20"], 0)


class SourceCacheTests(unittest.TestCase):
    def test_week_close_date_weekday(self):
        # 2026-12-21 是周一，本周五为 12-25
        for dd in range(21, 26):
            self.assertEqual(_last_week_close_date(date(2026, 12, dd)), date(2026, 12, 25))

    def test_cache_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            cache = IndexCache(Path(td))
            df = pd.DataFrame({"time": pd.date_range("2025-01-01", periods=5, freq="B"),
                               "close": [1, 2, 3, 4, 5], "high": [2] * 5, "low": [0] * 5,
                               "open": [1] * 5, "volume": [10.0] * 5, "amount": [100.0] * 5})
            merged = cache.merge("sh000001", "daily", df, 10)
            self.assertEqual(len(merged), 5)
            loaded = cache.load("sh000001", "daily")
            self.assertEqual(len(loaded), 5)
            # 增量追加同一天 → 去重不增长
            merged2 = cache.merge("sh000001", "daily", df, 10)
            self.assertEqual(len(merged2), 5)

    def test_parse_kline_table(self):
        text = """| code | date | open | last | high | low | volume | amount |
| --- | --- | --- | --- | --- | --- | --- | --- |
| sh000001 | 2026-12-18 | 10 | 11 | 12 | 9 | 100 | 1000 |
| sh000001 | 2026-12-17 | 9 | 10 | 11 | 8 | 90 | 900 |
"""
        out = _parse_kline(text)
        self.assertIn("sh000001", out)
        self.assertEqual(len(out["sh000001"]), 2)
        # 解析后按 time 升序：第一行是 12-17（close=10），末行是 12-18（close=11）
        self.assertEqual(float(out["sh000001"]["close"].iloc[0]), 10.0)
        self.assertEqual(float(out["sh000001"]["close"].iloc[-1]), 11.0)


class RenderTests(unittest.TestCase):
    def test_board_block_empty_when_no_snapshot(self):
        from domains.market_trend import render
        orig = render.LATEST
        render.LATEST = Path("/tmp/no_such_market_trend_snapshot_xyz.json")
        try:
            self.assertEqual(render.board_block(), "")
        finally:
            render.LATEST = orig

    def test_board_block_renders_rows(self):
        from domains.market_trend import render
        payload = {
            "as_of": "2026-12-18", "environment": "震荡", "consistency": "结构分化",
            "a_style": "均衡", "hk_style": "科技占优",
            "breadth": {"up_ratio": 0.45},
            "indices": [
                {"name": "上证指数", "close": 3600.0, "pct_chg": 0.5,
                 "mid": "中期多头", "phase": "多头延续", "short_score": 6,
                 "short_env": "短线偏强或修复",
                 "breadth_flag": "OK",
                 "pressure": {"lower": 3700, "upper": 3750, "point": 3725.0,
                              "basis": "resonance", "strength": "强", "distance_pct": 3.47},
                 "support": {"lower": 3500, "upper": 3550, "point": 3525.0,
                             "basis": "mid", "strength": "中等", "distance_pct": 2.08}},
                {"name": "恒生指数", "close": 22000.0, "pct_chg": -0.3,
                 "mid": "中期空头", "phase": "空头衰减", "short_score": 2,
                 "short_env": "短线弱势确认",
                 "breadth_flag": "N/A", "pressure": {"lower": 22300, "upper": 22500},
                 "support": None},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            from domains.market_trend import render as r
            orig = r.LATEST
            r.LATEST = Path(td) / "latest.json"
            r.LATEST.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            try:
                html = r.board_block()
                self.assertIn("收盘市场总结", html)
                self.assertIn("上证指数", html)
                # 关键点位：点位(取整) + 强度 + 距离，不再显示区间/小数
                self.assertIn("3,725 （强， 距离: 3.47%）", html)
                self.assertIn("3,525 （中等， 距离: 2.08%）", html)
                self.assertNotIn("3700~3750", html)
                self.assertNotIn("3,725.00", html)
                self.assertIn("短线方向", html)
                self.assertIn("短线偏强或修复", html)
                # 表头：核心压力/核心支撑（不带「区」字）
                self.assertIn("核心压力", html)
                self.assertIn("核心支撑", html)
                self.assertNotIn("核心压力区", html)
                self.assertNotIn("核心支撑区", html)
                # 短线数列已去除（与短线方向重复），仅 7 列
                self.assertNotIn("短线数", html)
                self.assertEqual(html.count("<th>") + html.count("<th class"), 7)
                # 港股宽度 N/A 标注并入短线方向列
                self.assertIn("宽度N/A", html)
            finally:
                r.LATEST = orig


    def test_day_line_reads_specific_day(self):
        """day_line 读指定交易日快照，四指数各一行、中线+短线方向都展示。"""
        from domains.market_trend import render as r
        payload = {
            "as_of": "2026-12-18", "environment": "弱势", "consistency": "一致空头",
            "indices": [
                {"name": "上证指数", "close": 3619.74, "mid": "中期空头",
                 "phase": "空头衰减", "short_env": "短线震荡、信号分化"},
                {"name": "创业板指", "close": 2338.39, "mid": "中期空头",
                 "phase": "空头衰减", "short_env": "短线弱势确认"},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            orig = r.SNAPSHOT_DIR
            r.SNAPSHOT_DIR = Path(td)
            (Path(td) / "2026-12-18.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            try:
                html = r.day_line("2026-12-18")
                self.assertIn("收盘市场总结", html)
                self.assertIn("弱势", html)
                self.assertIn("上证指数", html)
                self.assertIn("中期空头", html)      # 中线方向
                self.assertIn("短线弱势确认", html)  # 短线方向
                # 表头 1 行 + 每指数 1 行（共 3 行 tr）
                self.assertEqual(html.count("<tr>"), 3)
                # 中线/短线两列表头都在
                self.assertIn("中线方向", html)
                self.assertIn("短线方向", html)
            finally:
                r.SNAPSHOT_DIR = orig

    def test_day_line_empty_for_missing_or_degraded(self):
        """无当日快照，或全计算失败降级快照 → 不显示。"""
        from domains.market_trend import render as r
        degraded = {
            "as_of": "2026-12-20", "environment": "偏弱震荡", "consistency": "震荡",
            "indices": [{"name": "上证指数", "close": None, "mid": "计算失败"}],
        }
        with tempfile.TemporaryDirectory() as td:
            orig = r.SNAPSHOT_DIR
            r.SNAPSHOT_DIR = Path(td)
            (Path(td) / "2026-12-20.json").write_text(
                json.dumps(degraded, ensure_ascii=False), encoding="utf-8")
            try:
                self.assertEqual(r.day_line("2026-12-17"), "")  # 无快照
                self.assertEqual(r.day_line("2026-12-20"), "")  # 全失败降级
            finally:
                r.SNAPSHOT_DIR = orig

    def test_zone_falls_back_to_mid_for_legacy_snapshot(self):
        """旧快照只有 lower/upper：点位取中值，距离用 close 现场算，强度兜底一般。"""
        from domains.market_trend import render
        z = {"lower": 3500, "upper": 3550, "_close": 3600}
        txt = render._zone(z)
        self.assertIn("3,525", txt)
        self.assertIn("（一般， 距离: 2.08%）", txt)

    def test_zone_empty_placeholder(self):
        from domains.market_trend import render
        self.assertIn("—", render._zone(None))

    def test_api_exports_day_line(self):
        from domains.market_trend.api import day_line, DAY_STYLE
        self.assertTrue(callable(day_line))
        self.assertIn(".mt-block", DAY_STYLE)

    def test_day_style_no_wrap_and_compact_padding(self):
        """收盘市场总结单元格不折行、内边距收紧，避免不必要折行。"""
        from domains.market_trend import render
        self.assertIn("white-space:nowrap", render.DAY_STYLE)
        self.assertIn("width:max-content", render.DAY_STYLE)
        self.assertIn("padding:5px 8px", render.DAY_STYLE)
        self.assertIn("white-space:nowrap", render.STYLE)

    def test_with_distance_computes_pct(self):
        from domains.market_trend.runner import _with_distance
        z = {"lower": 100, "upper": 110, "point": 108.0, "basis": "resonance"}
        out = _with_distance(z, 100.0)
        self.assertEqual(out["distance_pct"], 8.0)
        self.assertEqual(out["point"], 108.0)   # 不改原点位
        self.assertIsNone(_with_distance(None, 100.0))


class SameDayDataTests(unittest.TestCase):
    """每天的结论只用当天数据：宽度按日落盘 + K 线按日截断（2026-12-21）。"""

    def _df(self, days):
        return pd.DataFrame({
            "time": pd.to_datetime(days),
            "close": [10.0 + i for i in range(len(days))],
        })

    def test_slice_to_day_caps_each_frame(self):
        from domains.market_trend.runner import _slice_to_day
        frames = {
            "sh000001": self._df(["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19"]),
            "hkHSI": self._df(["2026-12-17", "2026-12-18", "2026-12-19"]),
        }
        out = _slice_to_day(frames, "2026-12-18")
        self.assertEqual(str(out["sh000001"]["time"].iloc[-1])[:10], "2026-12-18")
        self.assertEqual(str(out["hkHSI"]["time"].iloc[-1])[:10], "2026-12-18")
        self.assertEqual(len(out["sh000001"]), 3)

    def test_slice_to_day_future_yields_empty(self):
        from domains.market_trend.runner import _slice_to_day
        frames = {"sh000001": self._df(["2026-12-16", "2026-12-17"])}
        out = _slice_to_day(frames, "2026-12-01")
        self.assertTrue(out["sh000001"].empty)

    def test_slice_to_day_none_passthrough(self):
        from domains.market_trend.runner import _slice_to_day
        frames = {"sh000001": self._df(["2026-12-16", "2026-12-17"])}
        out = _slice_to_day(frames, None)
        self.assertEqual(len(out["sh000001"]), 2)

    def test_breadth_cache_roundtrip_and_isolation(self):
        from domains.market_trend import source
        with tempfile.TemporaryDirectory() as td:
            orig = source.BREADTH_DIR
            source.BREADTH_DIR = Path(td)
            try:
                self.assertEqual(_load_breadth_cache("2026-12-18"), {})
                _save_breadth_cache("2026-12-18", {"up_ratio": 0.45, "up": 100, "down": 80})
                self.assertEqual(_load_breadth_cache("2026-12-18")["up_ratio"], 0.45)
                # 另一交易日互不污染
                self.assertEqual(_load_breadth_cache("2026-12-17"), {})
                self.assertEqual((Path(td) / "2026-12-18.json").read_text(encoding="utf-8").count("as_of"), 1)
            finally:
                source.BREADTH_DIR = orig

    def test_fetch_breadth_history_reads_cache_without_request(self):
        """历史复跑只读缓存，且绝不调用 changedist（用 mock 断言不取实时）。"""
        from domains.market_trend import source
        with tempfile.TemporaryDirectory() as td:
            orig = source.BREADTH_DIR
            source.BREADTH_DIR = Path(td)
            _save_breadth_cache("2026-12-18", {"up_ratio": 0.42})
            called = {"n": 0}

            def fake_live(cfg, logger):
                called["n"] += 1
                return {"up_ratio": 0.99}

            orig_live = source._fetch_breadth_live
            source._fetch_breadth_live = fake_live
            try:
                data = fetch_breadth({}, logging.getLogger("t"), "2026-12-18")
                self.assertEqual(data["up_ratio"], 0.42)
                self.assertEqual(called["n"], 0)
                # 无缓存日 → 空，不发请求、不用实时冒充
                self.assertEqual(fetch_breadth({}, logging.getLogger("t"), "2026-01-02"), {})
                self.assertEqual(called["n"], 0)
            finally:
                source._fetch_breadth_live = orig_live
                source.BREADTH_DIR = orig

    def test_fetch_breadth_live_saves_to_kline_day(self):
        """正跑时宽度按 K 线实际截止日（save_day）落盘，而非墙上时钟。"""
        from domains.market_trend import source
        with tempfile.TemporaryDirectory() as td:
            orig = source.BREADTH_DIR
            source.BREADTH_DIR = Path(td)
            orig_live = source._fetch_breadth_live
            source._fetch_breadth_live = lambda cfg, logger: {"up_ratio": 0.61}
            try:
                fetch_breadth({}, logging.getLogger("t"), save_day="2026-12-18")
                self.assertEqual(_load_breadth_cache("2026-12-18")["up_ratio"], 0.61)
            finally:
                source._fetch_breadth_live = orig_live
                source.BREADTH_DIR = orig


if __name__ == "__main__":
    unittest.main()

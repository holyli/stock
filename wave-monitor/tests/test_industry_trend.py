"""industry_trend 域单测：五维评分、状态、按日隔离、缓存命中、三 Tab 渲染。"""
from __future__ import annotations

import json
import logging
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from domains.industry_trend import engine, render, runner, source

LOG = logging.getLogger("test_industry_trend")


def _kline(code: str, days: int = 120, end: str = "2026-12-22") -> pd.DataFrame:
    times = pd.bdate_range(end=end, periods=days)
    n = len(times)
    close = 1000 + np.arange(n) * 1.5
    return pd.DataFrame({
        "time": times, "open": close - 2, "high": close + 5, "low": close - 5,
        "close": close, "volume": 1e6, "amount": 1e9 + np.arange(n) * 1e6,
        "exchange": 2.0, "change_pct": 0.5,
    })


class EngineTests(unittest.TestCase):
    def test_weights_sum_to_one(self):
        self.assertAlmostEqual(sum(engine.WEIGHTS.values()), 1.0)

    def test_score_row_full_dimensions(self):
        row = pd.Series({
            "rs": 1.10, "rs_ma20": 1.05, "rs_ma20_prev": 1.04,
            "excess_20d": 3.0, "excess_5d": 1.0,
            "close": 110, "ma5": 108, "ma20": 105, "ma60": 100,
            "amount_ratio_20d": 1.3, "pct_chg": 2.0,
            "advance_ratio": 0.75, "main_net_5d": 100.0, "main_net_10d": 200.0,
        })
        s = engine.score_row(row)
        self.assertEqual(s["relative_score"], 100.0)
        self.assertEqual(s["trend_score"], 100.0)
        self.assertEqual(s["volume_score"], 100.0)
        self.assertEqual(s["breadth_score"], 95.0)
        self.assertEqual(s["capital_score"], 90.0)
        self.assertAlmostEqual(s["strength_score"], 0.25*100 + 0.25*100 + 0.15*100
                               + 0.20*95 + 0.15*90, places=2)
        self.assertEqual(s["data_complete_ratio"], 1.0)

    def test_missing_dimensions_renormalized(self):
        row = pd.Series({
            "rs": 1.10, "rs_ma20": 1.05, "rs_ma20_prev": 1.04, "excess_20d": 3.0,
            "close": 110, "ma5": 108, "ma20": 105, "ma60": 100,
            "amount_ratio_20d": 1.3, "pct_chg": 2.0,
        })
        s = engine.score_row(row)
        # 广度 20% + 资金 15% 缺失，其余 65% 归一化
        self.assertAlmostEqual(s["data_complete_ratio"], 0.65)
        self.assertAlmostEqual(s["strength_score"], 100.0)

    def test_status_thresholds(self):
        base = {"strength_score": 85, "data_complete_ratio": 1.0,
                "close": 110, "ma20": 105, "ma60": 100, "rs": 1.1,
                "rs_ma20": 1.05, "advance_ratio": 0.7, "amount_ratio_5d": 1.2}
        self.assertEqual(engine.generate_status(base, [70, 75, 80]), "强势确认")
        # 连续确认不足 → 转强观察
        self.assertEqual(engine.generate_status(base, [50, 60, 70]), "转强观察")
        self.assertEqual(engine.generate_status({**base, "strength_score": 70}), "转强观察")
        self.assertEqual(engine.generate_status({**base, "strength_score": 55}), "震荡")
        self.assertEqual(engine.generate_status({**base, "strength_score": 35}), "弱势反弹")
        weak = {**base, "strength_score": 15, "close": 90, "ma20": 100,
                "ma60": 110, "rs": 0.9, "rs_ma20": 1.0, "advance_ratio": 0.2}
        self.assertEqual(engine.generate_status(weak), "走弱确认")
        self.assertEqual(engine.generate_status({**base, "strength_score": None}), "数据不足")
        self.assertEqual(engine.generate_status({**base, "data_complete_ratio": 0.45}), "数据不足")

    def test_add_indicators_uses_breadth_only_on_last_bar(self):
        df = _kline("pt01801081", 100)
        bench = _kline("sh000001", 100)
        out = engine.add_indicators(df, bench, {"advance_ratio": 0.8,
                                                 "main_net_inflow_5d": 100.0,
                                                 "main_net_inflow_20d": 300.0})
        self.assertAlmostEqual(float(out["advance_ratio"].iloc[-1]), 0.8)
        self.assertTrue(pd.isna(out["advance_ratio"].iloc[0]))
        self.assertFalse(pd.isna(out["excess_20d"].iloc[-1]))


class SourceCacheTests(unittest.TestCase):
    def test_cache_hit_zero_requests_and_incremental_window(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now1 = datetime(2026, 12, 22, 18, 30)
            csv_out = (
                "| code | date | open | last | high | low | volume | amount | exchange | change_pct |\n"
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
                "| pt01801081 | 2026-12-22 | 100 | 102 | 103 | 99 | 1000 | 50000 | 2 | 2.0 |\n"
                "| pt01801081 | 2026-12-21 | 99 | 100 | 101 | 98 | 900 | 45000 | 2 | 1.0 |\n"
            )
            proc = mock.Mock(returncode=0, stdout=csv_out, stderr="")
            with mock.patch.object(source, "CACHE_DIR", root), \
                 mock.patch.object(source, "sh_now", return_value=now1), \
                 mock.patch.object(source.time, "sleep"), \
                 mock.patch.object(source.subprocess, "run", return_value=proc) as run:
                r1 = source.fetch_klines(["pt01801081"], 300, {}, LOG, now1)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(len(r1["pt01801081"]), 2)
                # 同日再调用：缓存命中，0 请求
                r2 = source.fetch_klines(["pt01801081"], 300, {}, LOG, now1)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(len(r2["pt01801081"]), 2)
                # 次日收盘后：只取增量（start = 上次末日 - LOOKBACK_DAYS）
                now2 = datetime(2026, 12, 23, 18, 30)
                source.fetch_klines(["pt01801081"], 300, {}, LOG, now2)
                self.assertEqual(run.call_count, 2)
                args = run.call_args[0][0]
                self.assertEqual(args[args.index("--start") + 1], "2026-12-10")  # 12-22 - 12 天
                self.assertEqual(args[args.index("--end") + 1], "2026-12-23")

    def test_parse_ranking(self):
        text = (
            "| code | name | changePct | mainNetInflow | mainNetInflow5d | mainNetInflow20d "
            "| turnover | turnoverRate | upCount | mainInflow | mainOutflow | leader |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
            "| pt01801750 | 计算机 | 1.5 | 100 | 200 | 300 | 50000 | 3.2 | 60/100 | 900 | 800 | 某股(9.9) |\n"
        )
        out = source.parse_ranking(text)
        self.assertIn("pt01801750", out)
        r = out["pt01801750"]
        self.assertEqual(r["name"], "计算机")
        self.assertAlmostEqual(r["advance_ratio"], 0.6)
        self.assertEqual(r["up"], 60)
        self.assertEqual(r["down"], 40)

    def test_parse_single_code_kline_without_code_column(self):
        """westock 单码查询不带 code 列，须用 fallback_code 补齐，否则单只增量永不刷新。"""
        text = (
            "| date | open | last | high | low | volume | amount | exchange | change_pct |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
            "| 2026-12-22 | 554.52 | 548.74 | 554.53 | 546.69 | 50182058 | 21928860000 | 1.94 | -1.33 |\n"
        )
        out = source._parse_kline(text, fallback_code="pt02311023")
        self.assertIn("pt02311023", out)
        self.assertEqual(len(out["pt02311023"]), 1)
        self.assertAlmostEqual(float(out["pt02311023"]["close"].iloc[0]), 548.74)

    def test_ranking_replay_reads_only_day_cache(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(source, "RANKING_DIR", Path(td)), \
                 mock.patch.object(source.subprocess, "run") as run:
                cache = {"industry": {"pt01801750": {"name": "计算机"}}, "concept": {}}
                source.save_ranking("2026-12-18", cache)
                out = source.fetch_ranking({}, LOG, trade_date="2026-12-18")
                self.assertEqual(run.call_count, 0)
                self.assertIn("pt01801750", out["industry"])
                # 无当日缓存也必须 0 请求，返回空
                empty = source.fetch_ranking({}, LOG, trade_date="2026-12-17")
                self.assertEqual(run.call_count, 0)
                self.assertEqual(empty, {"industry": {}, "concept": {}})


class RunnerAndRenderTests(unittest.TestCase):
    def _payload(self):
        return {
            "as_of": "2026-12-22", "trade_date": "2026-12-22",
            "themes": [{"name": "半导体", "code": "pt01801081", "close": 7165.95,
                        "pct_chg": -4.25, "excess_5d": 1.0, "excess_20d": 2.0,
                        "rs_status": "RS>MA20", "ma_status": "多头排列",
                        "amount_ratio_5d": 1.1, "advance_ratio": 0.6,
                        "main_net_5d": 10.0, "strength_score": 78.0, "status": "转强观察"}],
            "top_industries": [
                {"rank": 1, "name": "计算机", "code": "pt01801750", "pct_chg": 2.51,
                 "strength_score": 88.0, "relative_score": 100, "trend_score": 90,
                 "volume_score": 70, "breadth_score": 95, "capital_score": 65,
                 "status": "强势确认", "excess_20d": 3.2, "advance_ratio": 0.72},
            ],
        }

    def test_tabs_html_three_panes_and_content(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "2026-12-22.json").write_text(
                json.dumps(self._payload(), ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(render, "SNAPSHOT_DIR", Path(td)):
                html = render.tabs_html("2026-12-22", "<div>TAB1-CONTENT</div>")
        self.assertEqual(html.count('class="mt-pane"'), 3)
        self.assertIn("<div>TAB1-CONTENT</div>", html)
        self.assertIn("大盘指数", html)
        self.assertIn("六大主题", html)
        self.assertIn("最强行业 Top6", html)
        self.assertIn("半导体", html)
        self.assertIn("RS&gt;MA20", html)
        self.assertIn("计算机", html)
        self.assertIn("强势确认", html)
        self.assertIn("white-space:nowrap", render.DAY_STYLE)

    def test_runner_replay_slices_kline_and_keeps_latest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snap = root / "snapshots"
            cache = root / "cache"
            rank = root / "ranking"
            for p in (snap, cache, rank):
                p.mkdir()
            # 缓存含 12-18 与 12-22 两根；复跑 12-18 时只能取 12-18
            df = pd.DataFrame([
                {"time": pd.Timestamp("2026-12-17"), "open": 100, "high": 102, "low": 99,
                 "close": 101, "volume": 1000, "amount": 50000, "exchange": 2.0, "change_pct": 0.5},
                {"time": pd.Timestamp("2026-12-18"), "open": 101, "high": 104, "low": 100,
                 "close": 103, "volume": 1100, "amount": 55000, "exchange": 2.0, "change_pct": 2.0},
                {"time": pd.Timestamp("2026-12-22"), "open": 103, "high": 106, "low": 102,
                 "close": 105, "volume": 1200, "amount": 60000, "exchange": 2.0, "change_pct": 1.9},
            ])
            codes = ["sh000001"] + [t["code"] for t in engine.DEFAULT_THEMES]
            for code in codes:
                df.to_csv(cache / f"{code}_daily.csv", index=False)
            # 缓存文件为收盘后写入，视为当日已收线
            import os
            close_ts = datetime(2026, 12, 22, 16, 0).timestamp()
            for code in codes:
                os.utime(cache / f"{code}_daily.csv", (close_ts, close_ts))
            import datetime as _dt
            now = _dt.datetime(2026, 12, 22, 19, 0)
            with mock.patch.object(runner, "SNAPSHOT_DIR", snap), \
                 mock.patch.object(runner, "LATEST", snap / "latest.json"), \
                 mock.patch.object(source, "CACHE_DIR", cache), \
                 mock.patch.object(source, "RANKING_DIR", rank), \
                 mock.patch.object(source, "sh_now", return_value=now), \
                 mock.patch.object(source.time, "sleep"):
                # 正跑 12-22：模拟板块榜 1 次请求
                def fake_run(args, **kw):
                    if "ranking" in args:
                        text = ("| code | name | changePct | mainNetInflow | mainNetInflow5d | "
                                "mainNetInflow20d | turnover | turnoverRate | upCount | mainInflow "
                                "| mainOutflow | leader |\n| --- | --- | --- | --- | --- | --- | --- "
                                "| --- | --- | --- | --- |\n"
                                "| pt01801081 | 半导体 | 1.0 | 10 | 20 | 30 | 500 | 2 | 6/10 | 1 | 1 | x |\n"
                                if "--kind" in args and args[args.index("--kind") + 1] == "industry"
                                else "| code | name |\n| --- | --- |\n")
                        return mock.Mock(returncode=0, stdout=text, stderr="")
                    return mock.Mock(returncode=0, stdout="", stderr="")
                with mock.patch.object(source.subprocess, "run", side_effect=fake_run):
                    runner.run_daily({}, LOG)  # 正跑 → 写 latest
                self.assertTrue((snap / "latest.json").exists())
                latest_before = (snap / "latest.json").read_text(encoding="utf-8")
                with mock.patch.object(source.subprocess, "run", side_effect=fake_run) as run2:
                    p = runner.run_daily({}, LOG, trade_date="2026-12-18")
                self.assertEqual(run2.call_count, 0)  # 历史复跑 0 请求
                self.assertEqual(p["as_of"], "2026-12-18")
                self.assertEqual(p["themes"][0]["date"], "2026-12-18")
                self.assertIsNone(p["themes"][0]["advance_ratio"])  # 无当日榜 → 缺失
                self.assertEqual((snap / "latest.json").read_text(encoding="utf-8"), latest_before)
                self.assertTrue((snap / "2026-12-18.json").exists())


if __name__ == "__main__":
    unittest.main()

"""交易日判断单测：A 股 / 港股双市场 OR 语义（不依赖网络，用打桩替换取数函数）。"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.common import utils  # noqa: E402


def _kline_proc(dates, returncode=0):
    """伪造 westock kline 的 markdown 输出。"""
    rows = ["| date | open | last |", "| --- | --- | --- |"]
    rows += [f"| {d} | 100 | 101 |" for d in dates]
    return mock.Mock(returncode=returncode, stdout="\n".join(rows), stderr="")


class _Stub:
    """临时替换 utils 里的两个市场判断函数。"""

    def __init__(self, cn: bool, hk: bool | None):
        self.cn, self.hk = cn, hk
        self._orig = (utils.is_trading_day, utils.is_hk_trading_day)

    def __enter__(self):
        utils.is_trading_day = lambda now=None: self.cn
        utils.is_hk_trading_day = lambda now=None: self.hk
        return self

    def __exit__(self, *exc):
        utils.is_trading_day, utils.is_hk_trading_day = self._orig


class TradingDayTests(unittest.TestCase):
    def test_scan_when_only_cn_open(self):
        """A 股开市、港股休市（如 7/1 香港回归纪念日）→ 仍要跑。"""
        with _Stub(cn=True, hk=False):
            self.assertTrue(utils.is_any_trading_day())
            self.assertTrue(utils.trading_day_status()["any"])

    def test_scan_when_only_hk_open(self):
        """港股开市、A 股休市（如国庆期间的 10/02）→ 仍要跑。"""
        with _Stub(cn=False, hk=True):
            self.assertTrue(utils.is_any_trading_day())
            self.assertTrue(utils.trading_day_status()["any"])

    def test_skip_when_both_closed(self):
        """两个市场都休市（如 10/01、周末）→ 不跑。"""
        with _Stub(cn=False, hk=False):
            self.assertFalse(utils.is_any_trading_day())
            self.assertFalse(utils.trading_day_status()["any"])

    def test_hk_unknown_falls_back_to_cn(self):
        """港股日历取不到（None）时，退化为只看 A 股，不阻断扫描。"""
        with _Stub(cn=True, hk=None):
            self.assertTrue(utils.is_any_trading_day())
        with _Stub(cn=False, hk=None):
            self.assertFalse(utils.is_any_trading_day())

    def test_is_today_bar_filters_stale(self):
        """非当日 K 线一律判 False，用于拦掉数据滞后产生的过期提醒。"""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime(2026, 11, 25, 15, 5, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertTrue(utils.is_today_bar("2026-11-25 15:00", now))
        self.assertTrue(utils.is_today_bar("2026-11-25 00:00", now))   # 日线
        self.assertTrue(utils.is_today_bar("2026-11-25", now))
        self.assertFalse(utils.is_today_bar("2026-11-24 15:00", now))
        self.assertFalse(utils.is_today_bar("", now))

    def test_turnover_multiple(self):
        """量能倍数 = 当根换手 ÷ 前 20 根中位（不含当根）。"""
        import pandas as pd
        df = pd.DataFrame({"turnover": [1.0] * 20 + [3.0]})
        self.assertAlmostEqual(utils.turnover_multiple(df), 3.0, places=2)
        # 当根不参与中位计算：把当根算进去会得到不同结果
        df2 = pd.DataFrame({"turnover": [1.0] * 20 + [5.0]})
        self.assertAlmostEqual(utils.turnover_multiple(df2), 5.0, places=2)
        # 数据不足 / 全零时返回 0，不抛异常
        self.assertEqual(utils.turnover_multiple(pd.DataFrame({"turnover": [1.0]})), 0.0)
        self.assertEqual(utils.turnover_multiple(pd.DataFrame({"turnover": [0.0] * 25})), 0.0)

    def test_volume_tier(self):
        """量能档位分界：≥2.5 放量、≥1.5 温和放量、≥1.0 平量、否则缩量。"""
        self.assertEqual(utils.volume_tier(3.2)[0], "放量")
        self.assertEqual(utils.volume_tier(2.5)[0], "放量")
        self.assertEqual(utils.volume_tier(2.4)[0], "温和放量")
        self.assertEqual(utils.volume_tier(1.5)[0], "温和放量")
        self.assertEqual(utils.volume_tier(1.0)[0], "平量")
        self.assertEqual(utils.volume_tier(0.6)[0], "缩量")
        self.assertEqual(utils.volume_tier(0)[0], "")

    def test_status_fields(self):
        """状态字典要带 date/cn/hk/any 四项，供日志输出。"""
        with _Stub(cn=True, hk=True):
            st = utils.trading_day_status()
        self.assertEqual(set(st), {"date", "cn", "hk", "any"})
        self.assertRegex(st["date"], r"^\d{4}-\d{2}-\d{2}$")


class HkIntradayProbeTests(unittest.TestCase):
    """恒指日线集合缺当天时，用 60 分钟线兜底判断港股是否开市。

    背景（2026-12-01 实盘误判）：交易日集合来自恒指**日线**，而日线收盘后才
    生成；盘前 09:25 建的缓存必然不含当天，导致 12-01 这个正常交易日被判成
    「港股休市」，3 只港股（00700/00772/01810）整天被跳过。
    """

    TODAY = datetime(2026, 12, 1, 11, 40)          # 周二，港股正常交易
    DAILY = {"2026-11-27", "2026-11-30"}           # 盘前建的缓存：不含 12-01

    def setUp(self):
        utils._hk_probe_cache.clear()
        self._patches = [
            mock.patch.object(utils, "hk_trade_dates", lambda force=False: set(self.DAILY)),
            mock.patch.object(utils, "sh_now", lambda: self.TODAY),
            mock.patch.object(utils.os.path, "exists", lambda p: True),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        utils._hk_probe_cache.clear()

    def test_open_day_falls_back_to_m60(self):
        """日线集合缺当天，但分钟线有当天 → 判开市，且确实走的是 m60。"""
        stamps = ["2026-11-30 16:00:00", "2026-12-01 10:30:00", "2026-12-01 11:30:00"]
        with mock.patch.object(utils.subprocess, "run",
                               return_value=_kline_proc(stamps)) as run:
            self.assertTrue(utils.is_hk_trading_day(self.TODAY))
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[cmd.index("--period") + 1], "m60")
        self.assertEqual(cmd[cmd.index("--code") + 1], "hkHSI")

    def test_m60_stamp_parsed(self):
        """分钟线首列带时分秒，也要能抽出日期。

        实盘踩过：只认裸日期 → 探针恒取到空集 → 修完仍判休市，白改一轮。
        """
        proc = _kline_proc(["2026-12-01 12:00:00", "2026-12-01 11:30:00", "2026-11-30 16:00:00"])
        self.assertEqual(utils._kline_dates_from_stdout(proc.stdout), {"2026-12-01", "2026-11-30"})

    def test_holiday_stays_closed(self):
        """分钟线也没有当天（真休市，如圣诞）→ 仍判休市。"""
        with mock.patch.object(utils.subprocess, "run",
                               return_value=_kline_proc(["2026-11-28", "2026-11-30"])):
            self.assertFalse(utils.is_hk_trading_day(self.TODAY))

    def test_probe_failure_degrades_to_closed(self):
        """探针取数失败（CLI 报错）→ 退化为休市，不抛异常、不阻断扫描。"""
        with mock.patch.object(utils.subprocess, "run",
                               return_value=_kline_proc([], returncode=1)):
            self.assertFalse(utils.is_hk_trading_day(self.TODAY))

    def test_weekend_skips_probe(self):
        """周末不做探针，直接判休市，省一次进程。"""
        saturday = datetime(2026, 12, 5, 11, 40)
        with mock.patch.object(utils.subprocess, "run") as run:
            self.assertFalse(utils.is_hk_trading_day(saturday))
        run.assert_not_called()

    def test_historical_gap_is_not_probed(self):
        """历史日期不在集合里就是真休市，不该为它起进程。"""
        past = datetime(2026, 11, 29, 15, 0)       # 周日，不在集合内
        with mock.patch.object(utils.subprocess, "run") as run:
            self.assertFalse(utils.is_hk_trading_day(past))
        run.assert_not_called()

    def test_probe_cached_within_ttl(self):
        """同一轮扫描多次调用只探一次（market_open_on 会被反复调用）。"""
        with mock.patch.object(utils.subprocess, "run",
                               return_value=_kline_proc(["2026-12-01"])) as run:
            for _ in range(5):
                self.assertTrue(utils.is_hk_trading_day(self.TODAY))
        self.assertEqual(run.call_count, 1)

    def test_expected_bar_advances_after_fix(self):
        """修好之后，m60 的「应已收线」基准推进到当天 11:30，缓存不再假新鲜。"""
        with mock.patch.object(utils.subprocess, "run",
                               return_value=_kline_proc(["2026-12-01"])):
            bar = utils.expected_last_bar("m60", "hk", self.TODAY)
        self.assertEqual(bar.strftime("%Y-%m-%d %H:%M"), "2026-12-01 11:30")


if __name__ == "__main__":
    unittest.main()


class Ma7DevWarnTests(unittest.TestCase):
    """追高风险提示（2026-12-04）：偏离超阈值时推送加一行警告，但不改判定。"""

    @staticmethod
    def _payload(**kw):
        base = {"signal": "BUY", "period": "m60", "name": "测试", "symbol": "000001",
                "time": "2026-12-04 10:30", "close": 100.0, "ma7": 100.0,
                "ma13": 99.0, "ratio": 1.01, "fast": 100.0, "slow": 99.0,
                "turnover": 1.2, "hold": True, "signal_mode": "ma7",
                "ma7_dev_warn_pct": 2.0, "source": "westock", "rho": 1.0}
        base.update(kw)
        return base

    def test_warns_when_deviation_exceeds(self):
        from domains.notify.api import   format_signal
        out = format_signal(self._payload(close=105.0))
        self.assertIn("追高阈值", out)
        self.assertIn("+5.00%", out)

    def test_silent_below_threshold(self):
        from domains.notify.api import   format_signal
        out = format_signal(self._payload(close=101.0))
        self.assertNotIn("追高阈值", out)

    def test_no_warn_for_sell(self):
        from domains.notify.api import   format_signal
        out = format_signal(self._payload(signal="SELL", close=105.0))
        self.assertNotIn("追高阈值", out)

    def test_disabled_when_zero(self):
        from domains.notify.api import   format_signal
        out = format_signal(self._payload(close=105.0, ma7_dev_warn_pct=0))
        self.assertNotIn("追高阈值", out)

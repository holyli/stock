"""撮合定时器启停单测（2026-12-10 用户口径）。

覆盖两部分：
1. `timer.py`：is_running / ensure_started / stop 对 launchctl 的封装与幂等
2. `matcher_gate.py`：三种跳过场景（非交易日/非窗口/无挂单）真正停掉定时器；
   满足条件时确保定时器在跑并拉起主 matcher。

全部 mock subprocess/os.execv/Path.exists，不碰真实 launchd 与账本。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import domains.matching.timer as timer  # noqa: E402
import tools.matcher_gate as gate  # noqa: E402


class FakeProc:
    def __init__(self, rc: int = 0, out: str = "", err: str = ""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class TimerTests(unittest.TestCase):
    """timer.py 的 launchctl 封装：幂等与失败降级。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._real_run = timer._run
        self._real_plist = timer.PLIST_PATH
        # 用临时 plist 文件替代真实路径（存在性由文件真实存在与否控制）
        self._tmp_plist = Path(self._tmp.name) / "com.wave-monitor.matcher.plist"
        self._tmp_plist.write_text("{}", encoding="utf-8")
        timer.PLIST_PATH = self._tmp_plist

    def tearDown(self):
        timer._run = self._real_run
        timer.PLIST_PATH = self._real_plist
        self._tmp.cleanup()

    def _mock_run(self, rc_map: dict[str, int], log: list | None = None):
        """按命令子串返回 returncode，并记录调用。"""
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            key = next((k for k in rc_map if k in " ".join(cmd)), None)
            rc = rc_map.get(key, 0)
            return FakeProc(rc, "", "")

        timer._run = fake_run
        return calls

    def test_is_running_true_when_print_ok(self):
        calls = self._mock_run({"print": 0})
        self.assertTrue(timer.is_running())
        self.assertIn("print", " ".join(calls[0]))

    def test_is_running_false_when_print_fails(self):
        self._mock_run({"print": 113})   # 服务不存在
        self.assertFalse(timer.is_running())

    def test_ensure_started_noop_when_running(self):
        """已装载 → 不再 bootstrap。"""
        calls = self._mock_run({"print": 0})
        self.assertTrue(timer.ensure_started())
        self.assertFalse(any("bootstrap" in " ".join(c) for c in calls))

    def test_ensure_started_bootstraps_when_not_running(self):
        calls = self._mock_run({"print": 113, "bootstrap": 0})
        self.assertTrue(timer.ensure_started())
        self.assertTrue(any("bootstrap" in " ".join(c) for c in calls))

    def test_ensure_started_fails_when_plist_missing(self):
        self._tmp_plist.unlink()          # plist 缺失
        self._mock_run({"print": 113})
        self.assertFalse(timer.ensure_started())   # plist 缺失 → 无法启动

    def test_ensure_started_degrades_on_bootstrap_error(self):
        """bootstrap 报 EIO（沙箱已知限制）→ 返回 False 不抛异常。"""
        self._mock_run({"print": 113, "bootstrap": 5})
        self.assertFalse(timer.ensure_started())

    def test_stop_noop_when_not_running(self):
        calls = self._mock_run({"print": 113})
        self.assertTrue(timer.stop())
        self.assertFalse(any("bootout" in " ".join(c) for c in calls))

    def test_stop_bootouts_when_running(self):
        calls = self._mock_run({"print": 0, "bootout": 0})
        self.assertTrue(timer.stop())
        self.assertTrue(any("bootout" in " ".join(c) for c in calls))


class MatcherGateTests(unittest.TestCase):
    """matcher_gate.py：真正停定时器 / 启动定时器 + 拉起主 matcher。"""

    def setUp(self):
        self._execv = gate.os.execv
        self._timer_stop = gate.timer_stop
        self._timer_ensure = gate.timer_ensure_started
        self._trading_day = gate._trading_day
        self._in_window = gate._in_window
        self._has_orders = gate._has_orders
        self.exec_calls: list[tuple] = []
        self.stop_calls: list[str] = []
        self.ensure_calls: list[str] = []

    def tearDown(self):
        gate.os.execv = self._execv
        gate.timer_stop = self._timer_stop
        gate.timer_ensure_started = self._timer_ensure
        gate._trading_day = self._trading_day
        gate._in_window = self._in_window
        gate._has_orders = self._has_orders

    def _patch(self, *, trading_day=True, in_window=True, has_orders=True):
        """注入 gate 的三个判定依赖 + mock timer/execv。"""
        def fake_stop():
            self.stop_calls.append("stop")

        def fake_ensure():
            self.ensure_calls.append("ensure")

        def fake_execv(python, args):
            self.exec_calls.append((python, args))
            raise SystemExit(0)

        gate.os.execv = fake_execv
        gate.timer_stop = fake_stop
        gate.timer_ensure_started = fake_ensure
        gate._trading_day = lambda: trading_day
        gate._in_window = lambda: in_window
        gate._has_orders = lambda: has_orders

    def test_gate_stops_on_non_trading_day(self):
        """非交易日 → 停定时器，不拉起主 matcher。"""
        self._patch(trading_day=False, in_window=True, has_orders=True)
        rc = gate._decide()
        self.assertEqual(rc, 0)
        self.assertEqual(self.stop_calls, ["stop"])
        self.assertEqual(self.exec_calls, [])

    def test_gate_stops_on_out_of_window(self):
        """非撮合窗口 → 停定时器。"""
        self._patch(trading_day=True, in_window=False, has_orders=True)
        rc = gate._decide()
        self.assertEqual(rc, 0)
        self.assertEqual(self.stop_calls, ["stop"])
        self.assertEqual(self.exec_calls, [])

    def test_gate_stops_when_no_orders(self):
        """无挂单 → 停定时器（核心：消除伪空转）。"""
        self._patch(trading_day=True, in_window=True, has_orders=False)
        rc = gate._decide()
        self.assertEqual(rc, 0)
        self.assertEqual(self.stop_calls, ["stop"])
        self.assertEqual(self.exec_calls, [])

    def test_gate_ensures_and_execs_when_ok(self):
        """交易时段 + 有挂单 → 确保定时器在跑 + 拉起主 matcher。"""
        self._patch(trading_day=True, in_window=True, has_orders=True)
        with self.assertRaises(SystemExit):
            gate._decide()
        self.assertEqual(self.ensure_calls, ["ensure"])
        self.assertEqual(len(self.exec_calls), 1)
        self.assertIn("--match-only", self.exec_calls[0][1])


if __name__ == "__main__":
    unittest.main()

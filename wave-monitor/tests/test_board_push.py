"""board_push 防抖单测（2026-12-08 matcher 成交后刷看板）。

测试用临时目录隔离 THROTTLE_MARK 时间戳文件，不碰真实 data/ 目录；
mock push_board() 避免真实调用 update_board.sh / 腾讯文档。
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.dashboard import board_push  # noqa: E402


class BoardPushThrottleTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._tmp_path = Path(self._tmp.name)
        # 把 THROTTLE_MARK 指到临时目录，避免污染真实 data/
        self._mark_patcher = mock.patch.object(
            board_push, "THROTTLE_MARK",
            self._tmp_path / ".board_push_throttle")
        self._mark_patcher.start()
        # 默认 mock push_board 成功
        self._push_mock = mock.patch.object(board_push, "push_board",
                                             return_value=True)
        self.push_board = self._push_mock.start()

    def tearDown(self):
        self._push_mock.stop()
        self._mark_patcher.stop()
        self._tmp.cleanup()

    def test_first_push_not_throttled(self):
        """THROTTLE_MARK 不存在（首次）→ 不被防抖，推送成功，写时间戳。"""
        mark = board_push.THROTTLE_MARK
        self.assertFalse(mark.exists())

        result = board_push.push_board_throttled(60)

        self.assertTrue(result)
        self.push_board.assert_called_once()
        self.assertTrue(mark.exists())   # 时间戳已写

    def test_throttled_within_interval(self):
        """距上次推送 < interval → 防抖跳过，push_board 不被调用。"""
        mark = board_push.THROTTLE_MARK
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()   # mtime = now

        result = board_push.push_board_throttled(60)

        self.assertFalse(result)
        self.push_board.assert_not_called()

    def test_not_throttled_after_interval(self):
        """距上次 >= interval → 允许推送，时间戳更新。"""
        mark = board_push.THROTTLE_MARK
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
        # 把 mtime 设为 61 秒前（超过 60s 冷却期）
        old = time.time() - 61
        import os
        os.utime(mark, (old, old))

        result = board_push.push_board_throttled(60)

        self.assertTrue(result)
        self.push_board.assert_called_once()
        # mtime 应更新为 now
        self.assertGreater(mark.stat().st_mtime, old + 30)

    def test_push_failure_does_not_mark_throttle(self):
        """push_board 失败 → 不更新时间戳，下次仍可重试。"""
        mark = board_push.THROTTLE_MARK
        self.push_board.return_value = False

        result = board_push.push_board_throttled(60)

        self.assertFalse(result)
        self.assertFalse(mark.exists())   # 时间戳未写，下次仍可推

    def test_custom_interval_seconds(self):
        """自定义间隔生效：30s 间隔下，31s 前的记录已过期。"""
        mark = board_push.THROTTLE_MARK
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.touch()
        import os
        old = time.time() - 31
        os.utime(mark, (old, old))

        result = board_push.push_board_throttled(30)

        self.assertTrue(result)

    def test_throttle_ok_missing_file(self):
        """_throttle_ok 在文件不存在时返回 True（首次放行）。"""
        self.assertTrue(board_push._throttle_ok(60))

    def test_throttle_ok_handles_oserror(self):
        """_throttle_ok 处理 OSError → 回退到 True（允许推，容错）。"""
        class _Boom:
            def exists(self):
                raise OSError("permission denied")
            def stat(self):
                raise OSError("permission denied")
        with mock.patch.object(board_push, "THROTTLE_MARK", _Boom()):
            self.assertTrue(board_push._throttle_ok(60))


if __name__ == "__main__":
    unittest.main()

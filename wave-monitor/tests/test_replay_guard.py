"""正式重放防污染保护单测（2026-12-10）。"""
from __future__ import annotations

import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.dashboard import scan_log  # noqa: E402
from domains.order_exec.api import OrderStore  # noqa: E402
from tools.replay_recent import guard_clean_state, replay  # noqa: E402


class ReplayGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="replay-guard-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = OrderStore(self.root)
        self.hist = self.root / "scan_history.jsonl"

    def test_guard_detects_dirty_files(self):
        self.store.orders_path.write_text('{"x":1}\n', encoding="utf-8")
        self.hist.write_text('{"ts":"x"}\n', encoding="utf-8")
        with patch.object(scan_log, "HISTORY", self.hist):
            dirty = guard_clean_state(self.store)
        self.assertEqual(len(dirty), 2)
        self.assertTrue(any("订单流水" in d for d in dirty))
        self.assertTrue(any("扫描历史" in d for d in dirty))

    def test_guard_clean_returns_empty(self):
        self.store.orders_path.write_text("", encoding="utf-8")
        self.hist.write_text("", encoding="utf-8")
        with patch.object(scan_log, "HISTORY", self.hist):
            self.assertEqual(guard_clean_state(self.store), [])

    def test_replay_non_dry_refuses_dirty(self):
        self.store.orders_path.write_text('{"x":1}\n', encoding="utf-8")
        self.hist.write_text("", encoding="utf-8")
        with patch.object(scan_log, "HISTORY", self.hist):
            with self.assertRaises(RuntimeError) as ctx:
                replay({}, [], {}, logging.getLogger("t"),
                       dry=False, store=self.store)
        self.assertIn("正式重放拒绝执行", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

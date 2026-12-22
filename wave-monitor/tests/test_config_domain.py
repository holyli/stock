"""config 域单测：定点写回保注释、symbols 仅 mode、buy_filter 重排、版本管理。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

import domains.config.store as st
from domains.config.schema import build_schema

PROJECT_DIR = Path(__file__).resolve().parents[1]


class ConfigDomainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_path = self.root / "config.yaml"
        shutil.copy(PROJECT_DIR / "config.yaml", self.cfg_path)
        # 隔离版本目录，绝不碰真实 data/config_versions
        self._orig_dir = st.VERSION_DIR
        self._orig_idx = st.INDEX_PATH
        st.VERSION_DIR = self.root / "versions"
        st.INDEX_PATH = st.VERSION_DIR / "index.json"

    def tearDown(self):
        st.VERSION_DIR = self._orig_dir
        st.INDEX_PATH = self._orig_idx
        self._tmp.cleanup()

    def _read(self):
        return yaml.safe_load(self.cfg_path.read_text(encoding="utf-8"))

    # ---------- 定点替换 ----------
    def test_scalar_replace_preserves_comment_and_format(self):
        before = self.cfg_path.read_text(encoding="utf-8")
        st.apply_changes([{"group": "general", "key": "log_level", "value": "WARNING"}],
                         self.cfg_path, "改日志级别")
        after = self.cfg_path.read_text(encoding="utf-8")
        self.assertEqual(self._read()["general"]["log_level"], "WARNING")
        self.assertEqual(after.count("log_level"), before.count("log_level"))
        self.assertIn("# 2026-11-25 已用 --live 验证", after)
        self.assertEqual([l for l in after.splitlines() if l.strip().startswith("#")],
                         [l for l in before.splitlines() if l.strip().startswith("#")])

    def test_readonly_key_rejected(self):
        with self.assertRaises(ValueError):
            st.apply_changes([{"group": "general", "key": "timezone", "value": "UTC"}],
                             self.cfg_path, "改只读键")

    def test_invalid_yaml_aborts(self):
        with self.assertRaises((ValueError, KeyError)):
            st.apply_changes([{"group": "general", "key": "not_exist", "value": 1}],
                             self.cfg_path)

    # ---------- symbols ----------
    def test_symbol_mode_by_code(self):
        st.apply_changes([{"group": "symbols", "key": "300750", "value": "observe"}],
                         self.cfg_path, "观察宁德")
        cfg = self._read()
        sym = next(s for s in cfg["symbols"] if s["code"] == "300750")
        self.assertEqual(sym["mode"], "observe")
        self.assertEqual(sym["name"], "宁德时代")
        self.assertEqual(sym["period"], "m60")
        self.assertEqual(len(cfg["symbols"]), 32)

    def test_symbol_other_fields_rejected(self):
        with self.assertRaises(ValueError):
            st.apply_changes([{"group": "symbols", "key": "300750", "value": "X", "col": "name"}],
                             self.cfg_path)

    def test_invalid_mode_rejected(self):
        with self.assertRaises(ValueError):
            st.apply_changes([{"group": "symbols", "key": "300750", "value": "bad"}],
                             self.cfg_path)

    # ---------- 重排 ----------
    def test_reorder_buy_filter_values_unchanged(self):
        cfg = self._read()
        ids = [f["id"] for f in build_schema(cfg)["groups"]["buy_filter"]["fields"]]
        self.assertEqual(len(ids), 17)
        st.apply_changes([{"action": "reorder", "group": "buy_filter",
                           "order": list(reversed(ids))}], self.cfg_path, "重排")
        after = self._read()
        self.assertEqual(list(after["buy_filter"].keys()),
                         list(reversed(list(cfg["buy_filter"].keys()))))
        self.assertEqual(after["buy_filter"], cfg["buy_filter"])

    def test_reorder_keeps_comments_with_keys(self):
        before = self.cfg_path.read_text(encoding="utf-8")
        ids = [f["id"] for f in build_schema(self._read())["groups"]["buy_filter"]["fields"]]
        st.apply_changes([{"action": "reorder", "group": "buy_filter",
                           "order": list(reversed(ids))}], self.cfg_path, "重排")
        after = self.cfg_path.read_text(encoding="utf-8")
        # 注释总量不变；关键调参注释仍在
        b_comments = sorted(l.strip() for l in before.splitlines() if l.strip().startswith("#"))
        a_comments = sorted(l.strip() for l in after.splitlines() if l.strip().startswith("#"))
        self.assertEqual(b_comments, a_comments)
        # 块外字节不动（general 段原样）
        b_gen = before[before.index("general:"):before.index("fetch:")]
        a_gen = after[after.index("general:"):after.index("fetch:")]
        self.assertEqual(b_gen, a_gen)

    def test_reorder_id_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            st.apply_changes([{"action": "reorder", "group": "buy_filter", "order": ["rho"]}],
                             self.cfg_path)

    # ---------- 版本 ----------
    def test_history_and_rollback(self):
        self.assertEqual(st.history(), [])
        st.apply_changes([{"group": "general", "key": "log_level", "value": "WARNING"}],
                         self.cfg_path, "v1改动")
        self.assertEqual(self._read()["general"]["log_level"], "WARNING")
        h = st.history()
        self.assertEqual(len(h), 1)
        self.assertEqual(h[0]["summary"], "v1改动")
        v1 = h[0]["id"]
        st.rollback_to(v1, self.cfg_path)
        self.assertEqual(self._read()["general"]["log_level"], "INFO")
        # 回滚追加新版本，不删历史
        self.assertEqual(len(st.history()), 2)

    def test_get_version_content(self):
        st.apply_changes([{"group": "general", "key": "log_level", "value": "ERROR"}],
                         self.cfg_path, "测试快照")
        v = st.get_version(1)
        self.assertIn("general:", v["content"])
        self.assertEqual(yaml.safe_load(v["content"])["general"]["log_level"], "INFO")
        with self.assertRaises(ValueError):
            st.get_version(999)

    def test_preview_diff(self):
        d = st.preview_diff([{"group": "general", "key": "log_level", "value": "DEBUG"}])
        self.assertEqual(d, [{"group": "general", "key": "log_level",
                              "old": "INFO", "new": "DEBUG"}])


if __name__ == "__main__":
    unittest.main()

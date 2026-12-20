"""腾讯文档 token 缓存单测：Keychain 优先、文件降级、陈旧检测、脱敏、清除。

全部用 mock 隔离 security 子进程，文件走临时目录，绝不读写真实 Keychain。
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

from tools import tdoc_token_cache as cache  # noqa: E402


class CodecTests(unittest.TestCase):
    def test_encode_decode_roundtrip(self):
        raw = cache._encode("my-token")
        self.assertEqual(cache._decode(raw), ("my-token", cache._decode(raw)[1]))
        self.assertAlmostEqual(cache._decode(raw)[1], time.time(), delta=5)

    def test_decode_plain_token_is_stale(self):
        self.assertEqual(cache._decode("legacy-token"), ("legacy-token", 0.0))

    def test_decode_empty_and_broken(self):
        self.assertIsNone(cache._decode(""))
        self.assertIsNone(cache._decode(None))
        self.assertIsNone(cache._decode("{bad json"))


class KeychainTests(unittest.TestCase):
    def test_write_uses_trusted_app_to_avoid_gui_prompt(self):
        with unittest.mock.patch.object(cache, "SECURITY_BIN", "/usr/bin/security"), \
             unittest.mock.patch.object(cache.Path, "exists", return_value=True), \
             unittest.mock.patch.object(cache.subprocess, "run") as run:
            run.return_value = unittest.mock.Mock(returncode=0)
            self.assertTrue(cache.keychain_write("tok"))
        args = run.call_args.args[0]
        self.assertEqual(args[1], "add-generic-password")
        self.assertIn("-T", args)  # 预置信任，launchd 无弹窗的关键
        self.assertIn("-U", args)  # 更新已有条目

    def test_write_failure_returns_false(self):
        with unittest.mock.patch.object(cache.Path, "exists", return_value=True), \
             unittest.mock.patch.object(cache.subprocess, "run") as run:
            run.return_value = unittest.mock.Mock(returncode=1)
            self.assertFalse(cache.keychain_write("tok"))

    def test_read_parses_security_output(self):
        with unittest.mock.patch.object(cache.Path, "exists", return_value=True), \
             unittest.mock.patch.object(cache.subprocess, "run") as run:
            run.return_value = unittest.mock.Mock(
                returncode=0, stdout=cache._encode("tok-from-keychain"))
            item = cache.keychain_read()
        self.assertEqual(item[0], "tok-from-keychain")

    def test_read_missing_returns_none(self):
        with unittest.mock.patch.object(cache.Path, "exists", return_value=True), \
             unittest.mock.patch.object(cache.subprocess, "run") as run:
            run.return_value = unittest.mock.Mock(returncode=1, stdout="")
            self.assertIsNone(cache.keychain_read())


class FileFallbackTests(unittest.TestCase):
    def test_write_is_0600_and_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cache" / ".tdoc_token_cache"
            self.assertTrue(cache.file_write("tok", path))
            self.assertTrue(path.exists())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())
            self.assertEqual(cache.file_read(path)[0], "tok")

    def test_read_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(cache.file_read(Path(td) / "missing"))

    def test_delete(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cache"
            cache.file_write("tok", path)
            self.assertTrue(cache.file_delete(path))
            self.assertFalse(path.exists())


class RefreshTests(unittest.TestCase):
    def test_refresh_keychain_first_clears_stale_file(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / ".tdoc_token_cache"
            cache.file_write("old", f)
            with unittest.mock.patch.object(cache, "keychain_write",
                                            return_value=True) as kw, \
                 unittest.mock.patch.object(cache, "fetch_session_token",
                                            return_value="fresh"):
                ok, src = cache.refresh_from_session(path=f)
            self.assertTrue(ok)
            self.assertEqual(src, "keychain")
            kw.assert_called_once_with("fresh")
            self.assertFalse(f.exists())  # 旧文件副本已清，避免两份不一致

    def test_refresh_falls_back_to_file_when_keychain_fails(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / ".tdoc_token_cache"
            with unittest.mock.patch.object(cache, "keychain_write", return_value=False), \
                 unittest.mock.patch.object(cache, "fetch_session_token",
                                            return_value="fresh"):
                ok, src = cache.refresh_from_session(path=f)
            self.assertTrue(ok)
            self.assertEqual(src, "file")
            self.assertEqual(cache.file_read(f)[0], "fresh")

    def test_refresh_no_session_token(self):
        with unittest.mock.patch.object(cache, "fetch_session_token", return_value=None):
            ok, src = cache.refresh_from_session(lambda: None)
        self.assertFalse(ok)
        self.assertEqual(src, "no_session_token")

    def test_custom_token_provider(self):
        with unittest.mock.patch.object(cache, "keychain_write", return_value=True) as kw:
            ok, _ = cache.refresh_from_session(lambda: "from-provider")
        self.assertTrue(ok)
        kw.assert_called_once_with("from-provider")


class LoadInjectTests(unittest.TestCase):
    def test_load_keychain_priority(self):
        with unittest.mock.patch.object(cache, "keychain_read",
                                        return_value=("kc-tok", 100.0)), \
             unittest.mock.patch.object(cache, "file_read",
                                        return_value=("file-tok", 200.0)):
            tok, ts, src = cache.load_cached()
        self.assertEqual((tok, src), ("kc-tok", "keychain"))

    def test_load_file_when_keychain_missing(self):
        with unittest.mock.patch.object(cache, "keychain_read", return_value=None), \
             unittest.mock.patch.object(cache, "file_read",
                                        return_value=("file-tok", 200.0)):
            tok, ts, src = cache.load_cached()
        self.assertEqual((tok, src), ("file-tok", "file"))

    def test_inject_sets_env_and_strips_host_vars(self):
        env = {"CODEBUDDY_MCP_CONFIG": "{}", "WORKBUDDY_CONFIG_DIR": "/x"}
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
             unittest.mock.patch.object(cache, "load_cached",
                                        return_value=("cached-tok", time.time(), "keychain")):
            info = cache.inject_cached_token()
            self.assertTrue(info["ok"])
            self.assertEqual(info["source"], "keychain")
            self.assertFalse(info["stale"])
            self.assertEqual(os.environ["TDOC_OAUTH_ACCESS_TOKEN"], "cached-tok")
            self.assertNotIn("CODEBUDDY_MCP_CONFIG", os.environ)
            self.assertNotIn("WORKBUDDY_CONFIG_DIR", os.environ)

    def test_inject_no_cache(self):
        with unittest.mock.patch.object(cache, "load_cached", return_value=None):
            info = cache.inject_cached_token()
        self.assertFalse(info["ok"])

    def test_stale_detection(self):
        self.assertTrue(cache.is_stale(0.0))
        self.assertTrue(cache.is_stale(time.time() - cache.MAX_AGE_SECONDS - 10))
        self.assertFalse(cache.is_stale(time.time()))


class SafetyTests(unittest.TestCase):
    def test_cache_info_never_leaks_token(self):
        with unittest.mock.patch.object(cache, "load_cached",
                                        return_value=("SECRET_TOKEN", time.time(), "keychain")):
            info = cache.cache_info()
        self.assertTrue(info["has_token"])
        self.assertNotIn("SECRET_TOKEN", str(info))

    def test_clear_removes_both(self):
        with unittest.mock.patch.object(cache, "keychain_delete", return_value=True) as kd, \
             unittest.mock.patch.object(cache, "file_delete", return_value=True) as fd:
            result = cache.clear()
        self.assertTrue(result["keychain"])
        self.assertTrue(result["file"])
        kd.assert_called_once_with()
        fd.assert_called_once_with(None)


if __name__ == "__main__":
    unittest.main()

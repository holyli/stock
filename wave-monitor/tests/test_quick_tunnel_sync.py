"""Quick Tunnel 常驻 plist 与 URL 自动同步脚本单测。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import unittest.mock
import xml.etree.ElementTree as ET
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

from tools import sync_quick_tunnel_url as sync  # noqa: E402


def _plist_dict(path: Path) -> dict:
    root = ET.parse(path).getroot()
    node = root.find("dict")
    out: dict = {}
    keys = [k.text for k in node.findall("key")]
    for key, value in zip(keys, [e for e in node if e.tag != "key"]):
        out[key] = value
    return out


class ExtractLatestUrlTests(unittest.TestCase):
    def test_picks_newest_url_by_mtime_then_offset(self):
        with tempfile.TemporaryDirectory() as td:
            err = Path(td) / "err.log"
            out = Path(td) / "out.log"
            err.write_text("old-one.trycloudflare.com\n"
                           "https://old-one.trycloudflare.com\n", encoding="utf-8")
            out.write_text("https://new-one.trycloudflare.com\n", encoding="utf-8")
            os.utime(err, (1_000, 1_000))
            os.utime(out, (2_000, 2_000))
            self.assertEqual(sync.extract_latest_url([err, out]),
                             "https://new-one.trycloudflare.com")

    def test_picks_last_occurrence_in_same_file(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "err.log"
            log.write_text("https://first.trycloudflare.com\n"
                           "https://second.trycloudflare.com\n", encoding="utf-8")
            self.assertEqual(sync.extract_latest_url([log]),
                             "https://second.trycloudflare.com")

    def test_no_url_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "missing.log"
            self.assertIsNone(sync.extract_latest_url([log]))


class UpdateSettingsUrlTests(unittest.TestCase):
    def test_updates_only_settings_url_constant(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "scan_log.py"
            target.write_text(
                "OTHER = 'https://keep.trycloudflare.com/'\n"
                "SETTINGS_URL = \"http://127.0.0.1:8765/\"\n"
                "# SETTINGS_URL 注释保持原样\n",
                encoding="utf-8",
            )
            changed = sync.update_settings_url("https://fresh.trycloudflare.com/", target)
            self.assertTrue(changed)
            text = target.read_text(encoding="utf-8")
            self.assertIn('SETTINGS_URL = "https://fresh.trycloudflare.com/"', text)
            self.assertIn("OTHER = 'https://keep.trycloudflare.com/'", text)
            self.assertIn("# SETTINGS_URL 注释保持原样", text)
            self.assertFalse(target.with_name("scan_log.py.tmp").exists())

    def test_same_url_is_noop(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "scan_log.py"
            target.write_text(
                'SETTINGS_URL = "https://stable.trycloudflare.com/"\n', encoding="utf-8")
            self.assertFalse(sync.update_settings_url(
                "https://stable.trycloudflare.com/", target))
            self.assertEqual(target.read_text(encoding="utf-8"),
                             'SETTINGS_URL = "https://stable.trycloudflare.com/"\n')

    def test_missing_constant_raises(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "scan_log.py"
            target.write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                sync.update_settings_url("https://x.trycloudflare.com/", target)


class CloudBoardSyncTests(unittest.TestCase):
    def setUp(self):
        # 云端推送测试必须模拟「会话里有票据」，不依赖运行时环境变量。
        self._token = unittest.mock.patch.object(sync, "has_tdoc_token", return_value=True)
        self._token.start()
        self.addCleanup(self._token.stop)
        # 隔离 token 缓存刷新：否则测试进程继承会话票据会真实写 Keychain。
        self._refresh = unittest.mock.patch.object(sync, "refresh_token_cache",
                                                   return_value="none")
        self._refresh.start()
        self.addCleanup(self._refresh.stop)
        # 这组用例测隧道健康时的正常同步：强制按「隧道健康」处理，避免真实日志
        # 状态影响断言（失效/降级路径由 TargetUrlTests 单独覆盖）。
        self._stale = unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False)
        self._stale.start()
        self.addCleanup(self._stale.stop)

    def test_local_change_triggers_one_push_and_marks_state(self):
        with unittest.mock.patch.object(sync, "extract_latest_url",
                                        return_value="https://new.trycloudflare.com"), \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=True), \
             unittest.mock.patch.object(sync, "read_cloud_url",
                                        return_value="https://old.trycloudflare.com"), \
             unittest.mock.patch.object(sync, "push_cloud_board", return_value=True) as pusher, \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        pusher.assert_called_once_with()
        mark.assert_called_once_with("https://new.trycloudflare.com")

    def test_already_synced_skips_push(self):
        url = "https://stable.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=url), \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=False), \
             unittest.mock.patch.object(sync, "push_cloud_board") as pusher:
            rc = sync.main()
        self.assertEqual(rc, 0)
        pusher.assert_not_called()

    def test_stale_cloud_state_retries_push(self):
        """本地无需变更但云端 URL 落后 → 仍触发上传（失败后的下轮重试）。"""
        url = "https://fresh.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_cloud_url",
                                        return_value="https://old.trycloudflare.com"), \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=False), \
             unittest.mock.patch.object(sync, "push_cloud_board", return_value=True) as pusher, \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        pusher.assert_called_once_with()
        mark.assert_called_once_with(url)

    def test_failed_push_does_not_mark_state(self):
        url = "https://fresh.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=True), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=None), \
             unittest.mock.patch.object(sync, "push_cloud_board", return_value=False), \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        mark.assert_not_called()

    def test_dry_run_does_not_push_or_write(self):
        with unittest.mock.patch.object(sync, "extract_latest_url",
                                        return_value="https://new.trycloudflare.com"), \
             unittest.mock.patch.object(sync.sys, "argv", ["prog", "--dry-run"]), \
             unittest.mock.patch.object(sync, "push_cloud_board") as pusher, \
             unittest.mock.patch.object(sync, "update_settings_url") as update, \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        pusher.assert_not_called()
        update.assert_not_called()
        mark.assert_not_called()

    def test_push_cloud_board_swallows_exception(self):
        def boom():
            raise RuntimeError("网络异常")
        self.assertFalse(sync.push_cloud_board(boom))


class NoTokenLaunchdTests(unittest.TestCase):
    """launchd 无会话票据：只回写本地，跳过云端推送（推送交给会话定时任务）。"""

    def setUp(self):
        self._stale = unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False)
        self._stale.start()
        self.addCleanup(self._stale.stop)
        self._refresh = unittest.mock.patch.object(sync, "refresh_token_cache",
                                                   return_value="none")
        self._refresh.start()
        self.addCleanup(self._refresh.stop)

    def test_no_token_skips_push_but_writes_local(self):
        url = "https://fresh.trycloudflare.com"
        with unittest.mock.patch.object(sync, "has_tdoc_token", return_value=False), \
             unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=True) as update, \
             unittest.mock.patch.object(sync, "read_cloud_url",
                                        return_value="https://old.trycloudflare.com"), \
             unittest.mock.patch.object(sync, "push_cloud_board") as pusher, \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        update.assert_called_once_with(url)
        pusher.assert_not_called()
        mark.assert_not_called()

    def test_has_session_credential_detects_env_vars(self):
        cases = [
            ({"TDOC_OAUTH_ACCESS_TOKEN": "x"}, True),
            ({"TDOC_ONEID_ACCESS_TOKEN": "x"}, True),
            ({"CODEBUDDY_MCP_CONFIG": "{}"}, True),
            ({}, False),
        ]
        for env, expected in cases:
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(sync.has_session_credential(), expected, env)

    def test_has_tdoc_token_true_when_cached_without_session(self):
        """无会话票据但有缓存 token → 仍可推送（launchd 场景）。"""
        with unittest.mock.patch.dict(os.environ, {}, clear=True), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "load_cached",
                                        return_value=("tok", 123.0, "keychain")):
            self.assertTrue(sync.has_tdoc_token())

    def test_has_tdoc_token_false_when_no_session_no_cache(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=True), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "load_cached",
                                        return_value=None):
            self.assertFalse(sync.has_tdoc_token())

    def test_credential_state_distinguishes_session_and_cache(self):
        with unittest.mock.patch.object(sync, "has_session_credential", return_value=True):
            self.assertEqual(sync.credential_state(), "session")
        with unittest.mock.patch.object(sync, "has_session_credential", return_value=False), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "cache_info",
                                        return_value={"has_token": True, "source": "keychain",
                                                      "stale": False}):
            self.assertEqual(sync.credential_state(), "cache:keychain")
        with unittest.mock.patch.object(sync, "has_session_credential", return_value=False), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "cache_info",
                                        return_value={"has_token": True, "source": "file",
                                                      "stale": True}):
            self.assertEqual(sync.credential_state(), "cache:file:stale")
        with unittest.mock.patch.object(sync, "has_session_credential", return_value=False), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "cache_info",
                                        return_value={"has_token": False}):
            self.assertEqual(sync.credential_state(), "none")


class TunnelSelfHealTests(unittest.TestCase):
    def setUp(self):
        # 这些测试用 mock 的 URL（含 https://dead.trycloudflare.com）调 sync.main()；
        # 若某个测试未 mock update_settings_url，会写到真实 scan_log.py。
        # 统一把 TARGET / CLOUD_STATE 指到临时文件，杜绝污染生产配置（2026-12-15）。
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        orig_target = sync.TARGET
        orig_cloud = sync.CLOUD_STATE
        sync.TARGET = self.root / "scan_log.py"
        sync.TARGET.write_text('SETTINGS_URL = "https://stable.trycloudflare.com"\n',
                               encoding="utf-8")
        sync.CLOUD_STATE = self.root / ".cloud_board_url"
        self.addCleanup(setattr, sync, "TARGET", orig_target)
        self.addCleanup(setattr, sync, "CLOUD_STATE", orig_cloud)
        self.addCleanup(self._tmp.cleanup)
        self._refresh = unittest.mock.patch.object(sync, "refresh_token_cache",
                                                   return_value="none")
        self._refresh.start()
        self.addCleanup(self._refresh.stop)

    def test_read_settings_url(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "scan_log.py"
            target.write_text('SETTINGS_URL = "https://alive.trycloudflare.com"\n',
                              encoding="utf-8")
            self.assertEqual(sync.read_settings_url(target),
                             "https://alive.trycloudflare.com")

    def test_dead_current_url_restarts_tunnel_and_degrades(self):
        """日志证明隧道已死 → 重启隧道，本轮降级本机地址（不再写失效旧 URL）。"""
        url = "https://dead.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_settings_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=True), \
             unittest.mock.patch.object(sync, "restart_in_cooldown", return_value=False), \
             unittest.mock.patch.object(sync, "restart_tunnel", return_value=True) as restart, \
             unittest.mock.patch.object(sync, "update_settings_url") as update, \
             unittest.mock.patch.object(sync, "has_tdoc_token", return_value=False), \
             unittest.mock.patch.object(sync, "push_cloud_board") as pusher:
            rc = sync.main()
        self.assertEqual(rc, 0)
        restart.assert_called_once_with()
        update.assert_called_once_with(sync.LOCAL_URL)
        pusher.assert_not_called()

    def test_alive_current_url_does_not_restart(self):
        url = "https://alive.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_settings_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False), \
             unittest.mock.patch.object(sync, "restart_tunnel") as restart, \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=False), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=url), \
             unittest.mock.patch.object(sync, "push_cloud_board"):
            rc = sync.main()
        self.assertEqual(rc, 0)
        restart.assert_not_called()

    def test_restart_cooldown_prevents_kill_loop(self):
        url = "https://dead.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_settings_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=True), \
             unittest.mock.patch.object(sync, "restart_in_cooldown", return_value=True), \
             unittest.mock.patch.object(sync, "restart_tunnel") as restart, \
             unittest.mock.patch.object(sync, "update_settings_url") as update, \
             unittest.mock.patch.object(sync, "has_tdoc_token", return_value=False), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=url), \
             unittest.mock.patch.object(sync, "push_cloud_board"):
            rc = sync.main()
        self.assertEqual(rc, 0)
        restart.assert_not_called()
        update.assert_called_once_with(sync.LOCAL_URL)

    def test_tunnel_log_stale_uses_registration_marker(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "tunnel.log"
            log.write_text(
                "ERR Unauthorized: Tunnel not found\n"
                "INF Registered tunnel connection connIndex=0\n"
                "INF healthy\n", encoding="utf-8")
            self.assertFalse(sync.tunnel_log_stale([log]))
            log.write_text(
                "INF Registered tunnel connection connIndex=0\n"
                "ERR Unauthorized: Tunnel not found\n", encoding="utf-8")
            self.assertTrue(sync.tunnel_log_stale([log]))

    def test_script_adds_project_root_and_uses_log_evidence(self):
        src = (PROJECT_DIR / "tools" / "sync_quick_tunnel_url.py").read_text(encoding="utf-8")
        self.assertIn("sys.path.insert(0, str(PROJECT_DIR))", src)
        self.assertIn("def tunnel_log_stale", src)
        self.assertIn("restart_in_cooldown", src)
        self.assertNotIn("ProxyHandler", src)


class PlistTests(unittest.TestCase):
    def test_tunnel_plist_uses_quick_tunnel_without_email_auth(self):
        plist = _plist_dict(PROJECT_DIR / "com.wave-monitor.config-tunnel.plist.template")
        args = [e.text for e in plist["ProgramArguments"]]
        self.assertIn("--url", args)
        self.assertIn("http://127.0.0.1:8765", args)
        self.assertNotIn("--allowed-mail", args)
        self.assertNotIn("wave-config", args)
        self.assertNotIn("run", args)
        self.assertEqual(plist["ThrottleInterval"].text, "30")
        self.assertIn("StandardErrorPath", plist)

    def test_sync_plist_runs_every_minute(self):
        plist = _plist_dict(PROJECT_DIR / "com.wave-monitor.config-url-sync.plist.template")
        self.assertEqual(plist["StartInterval"].text, "60")
        self.assertTrue(any(str(e.text).endswith("sync_quick_tunnel_url.py")
                            for e in plist["ProgramArguments"]))
        self.assertNotIn("KeepAlive", plist)

    def test_install_script_registers_sync_plist(self):
        text = (PROJECT_DIR / "install.sh").read_text(encoding="utf-8")
        self.assertIn("com.wave-monitor.config-url-sync.plist", text)
        self.assertIn("ensure_label com.wave-monitor.config-url-sync", text)


class TargetUrlTests(unittest.TestCase):
    """地址选择：优先健康 Quick Tunnel，不可用降级本机；降级是临时态可自动切回。"""

    def setUp(self):
        self._refresh = unittest.mock.patch.object(sync, "refresh_token_cache",
                                                   return_value="none")
        self._refresh.start()
        self.addCleanup(self._refresh.stop)

    def test_healthy_tunnel_is_preferred(self):
        url = "https://healthy.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False):
            target, _ = sync.choose_target_url()
        self.assertEqual(target, url)

    def test_no_url_degrades_to_local(self):
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=None):
            target, _ = sync.choose_target_url()
        self.assertEqual(target, sync.LOCAL_URL)

    def test_stale_tunnel_degrades_to_local(self):
        with unittest.mock.patch.object(sync, "extract_latest_url",
                                        return_value="https://dead.trycloudflare.com"), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=True):
            target, _ = sync.choose_target_url()
        self.assertEqual(target, sync.LOCAL_URL)

    def test_is_local_url(self):
        for url in ("http://127.0.0.1:8765", "http://localhost:8765",
                    "https://127.0.0.1:8765", "https://localhost:8765"):
            self.assertTrue(sync.is_local_url(url), url)
        self.assertFalse(sync.is_local_url("https://x.trycloudflare.com"))
        self.assertFalse(sync.is_local_url(None))

    def test_recovers_to_tunnel_after_degrade(self):
        """本轮降级本机后，下一轮隧道恢复健康会自动切回隧道地址。"""
        url = "https://recovered.trycloudflare.com"
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=True):
            degraded, _ = sync.choose_target_url()
        with unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False):
            recovered, _ = sync.choose_target_url()
        self.assertEqual(degraded, sync.LOCAL_URL)
        self.assertEqual(recovered, url)

    def test_tunnel_push_failure_degrades_and_retries_local(self):
        """隧道地址推送云端失败 → 降级本机重试，且本机推送成功才 mark。"""
        url = "https://healthy.trycloudflare.com"
        pushes = [False, True]  # 第一次（隧道）失败，第二次（本机）成功
        with unittest.mock.patch.object(sync, "has_tdoc_token", return_value=True), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False), \
             unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_settings_url", return_value=None), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=None), \
             unittest.mock.patch.object(sync, "update_settings_url") as update, \
             unittest.mock.patch.object(sync, "push_cloud_board",
                                        side_effect=lambda: pushes.pop(0)), \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        self.assertEqual(update.call_count, 2)  # 隧道 + 本机各写一次
        update.assert_any_call(sync.LOCAL_URL)
        mark.assert_called_once_with(sync.LOCAL_URL)

    def test_local_push_failure_has_no_second_fallback(self):
        """本机地址推送失败 → 无更低一级兜底，不重复写、不 mark。"""
        with unittest.mock.patch.object(sync, "has_tdoc_token", return_value=True), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=True), \
             unittest.mock.patch.object(sync, "extract_latest_url",
                                        return_value="https://dead.trycloudflare.com"), \
             unittest.mock.patch.object(sync, "read_settings_url", return_value=None), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=None), \
             unittest.mock.patch.object(sync, "restart_in_cooldown", return_value=True), \
             unittest.mock.patch.object(sync, "update_settings_url") as update, \
             unittest.mock.patch.object(sync, "push_cloud_board", return_value=False), \
             unittest.mock.patch.object(sync, "mark_cloud_url") as mark:
            rc = sync.main()
        self.assertEqual(rc, 0)
        update.assert_called_once_with(sync.LOCAL_URL)
        mark.assert_not_called()


class TokenNeedsRefreshTests(unittest.TestCase):
    """token 续期判定：仅缓存缺失/陈旧/轮换才续，避免每小时覆盖同一枚稳定 token。"""

    def test_no_session_credential_never_refreshes(self):
        """launchd 无会话票据 → 恒不刷新（它只读缓存推送）。"""
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(sync.token_needs_refresh())

    def test_session_without_cache_needs_refresh(self):
        with unittest.mock.patch.dict(os.environ, {"CODEBUDDY_MCP_CONFIG": "{}"},
                                      clear=True), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "load_cached",
                                        return_value=None):
            self.assertTrue(sync.token_needs_refresh())

    def test_session_with_stale_cache_needs_refresh(self):
        with unittest.mock.patch.dict(os.environ, {"CODEBUDDY_MCP_CONFIG": "{}"},
                                      clear=True), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "load_cached",
                                        return_value=("tok", 0.0, "keychain")), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "is_stale",
                                        return_value=True):
            self.assertTrue(sync.token_needs_refresh())

    def test_rotated_token_needs_refresh(self):
        """会话 token 与缓存不同（重新登录/轮换）→ 必须续期。"""
        with unittest.mock.patch.dict(os.environ, {"CODEBUDDY_MCP_CONFIG": "{}"},
                                      clear=True), \
             unittest.mock.patch.object(
                 sync.tdoc_token_cache, "load_cached",
                 return_value=("old-token", 1_700_000_000.0, "keychain")), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "is_stale",
                                        return_value=False), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "fetch_session_token",
                                        return_value="new-token"):
            self.assertTrue(sync.token_needs_refresh())

    def test_same_fresh_token_skips_refresh(self):
        """同一枚新鲜 token → 不续期（消除每小时无脑覆盖写的空跑）。"""
        with unittest.mock.patch.dict(os.environ, {"CODEBUDDY_MCP_CONFIG": "{}"},
                                      clear=True), \
             unittest.mock.patch.object(
                 sync.tdoc_token_cache, "load_cached",
                 return_value=("same-token", 1_700_000_000.0, "keychain")), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "is_stale",
                                        return_value=False), \
             unittest.mock.patch.object(sync.tdoc_token_cache, "fetch_session_token",
                                        return_value="same-token"):
            self.assertFalse(sync.token_needs_refresh())


class EarlyExitTests(unittest.TestCase):
    """精准空跑消除：URL/云端/token/隧道四项均无变化 → 零写入零推送。"""

    def test_all_unchanged_skips_everything(self):
        url = "https://stable.trycloudflare.com"
        with unittest.mock.patch.object(sync, "read_settings_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False), \
             unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=url), \
             unittest.mock.patch.object(sync, "token_needs_refresh", return_value=False), \
             unittest.mock.patch.object(sync, "refresh_token_cache") as refresh, \
             unittest.mock.patch.object(sync, "update_settings_url") as update, \
             unittest.mock.patch.object(sync, "push_cloud_board") as push:
            rc = sync.main()
        self.assertEqual(rc, 0)
        refresh.assert_not_called()
        update.assert_not_called()
        push.assert_not_called()

    def test_stale_tunnel_not_skipped_even_if_others_unchanged(self):
        """隧道失效是硬条件：即便 URL/云端/token 都没变，也要自愈+降级。"""
        url = "https://dead.trycloudflare.com"
        with unittest.mock.patch.object(sync, "read_settings_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=True), \
             unittest.mock.patch.object(sync, "restart_in_cooldown", return_value=False), \
             unittest.mock.patch.object(sync, "restart_tunnel", return_value=True) as restart, \
             unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=url), \
             unittest.mock.patch.object(sync, "token_needs_refresh", return_value=False), \
             unittest.mock.patch.object(sync, "update_settings_url",
                                        return_value=True) as update, \
             unittest.mock.patch.object(sync, "has_tdoc_token", return_value=False), \
             unittest.mock.patch.object(sync, "push_cloud_board"):
            rc = sync.main()
        self.assertEqual(rc, 0)
        restart.assert_called_once()
        update.assert_called_once_with(sync.LOCAL_URL)

    def test_token_refresh_needed_not_skipped(self):
        """token 需要续期时即便 URL/云端/隧道无变化也要执行刷新。"""
        url = "https://stable.trycloudflare.com"
        with unittest.mock.patch.object(sync, "read_settings_url", return_value=url), \
             unittest.mock.patch.object(sync, "tunnel_log_stale", return_value=False), \
             unittest.mock.patch.object(sync, "extract_latest_url", return_value=url), \
             unittest.mock.patch.object(sync, "read_cloud_url", return_value=url), \
             unittest.mock.patch.object(sync, "token_needs_refresh", return_value=True), \
             unittest.mock.patch.object(sync, "refresh_token_cache",
                                        return_value="refreshed:keychain") as refresh, \
             unittest.mock.patch.object(sync, "update_settings_url", return_value=False), \
             unittest.mock.patch.object(sync, "has_tdoc_token", return_value=True), \
             unittest.mock.patch.object(sync, "push_cloud_board"):
            rc = sync.main()
        self.assertEqual(rc, 0)
        refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()

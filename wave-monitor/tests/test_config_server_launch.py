"""配置服务自启与看板设置入口单测：plist 模板、install.sh、看板按钮、服务端鉴权。"""

from __future__ import annotations

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_DIR = Path(__file__).resolve().parents[1]


class PlistTemplateTests(unittest.TestCase):
    def _parse(self, name: str) -> dict:
        path = PROJECT_DIR / name
        root = ET.parse(path).getroot()
        d = root.find("dict")
        out = {}
        keys = [k.text for k in d.findall("key")]
        vals = list(d)
        # key/value 交替
        for k, v in zip(keys, [x for x in d if x.tag != "key"]):
            out[k] = v
        return out

    def test_config_plist_keys(self):
        d = self._parse("com.wave-monitor.config.plist.template")
        self.assertEqual(d["Label"].text, "com.wave-monitor.config")
        self.assertEqual(d["RunAtLoad"].tag, "true")
        self.assertEqual(d["KeepAlive"].tag, "true")
        # ProgramArguments 末项是模块名
        strings = [s.text for s in d["ProgramArguments"].findall("string")]
        self.assertEqual(strings[-1], "domains.config.server")
        self.assertIn("-m", strings)

    def test_tunnel_plist_keys(self):
        d = self._parse("com.wave-monitor.config-tunnel.plist.template")
        self.assertEqual(d["Label"].text, "com.wave-monitor.config-tunnel")
        self.assertEqual(d["RunAtLoad"].tag, "true")
        self.assertEqual(d["KeepAlive"].tag, "true")
        strings = [s.text for s in d["ProgramArguments"].findall("string")]
        self.assertEqual(strings[0], "__CLOUDFLARED__")
        self.assertIn("tunnel", strings)

    def test_install_script_has_gen_lines(self):
        s = (PROJECT_DIR / "install.sh").read_text(encoding="utf-8")
        self.assertIn("com.wave-monitor.config.plist.template", s)
        self.assertIn("com.wave-monitor.config-tunnel.plist.template", s)
        self.assertIn("__CLOUDFLARED__", s)
        # 依赖满足时自动注册配置服务 / 隧道 / URL 同步（幂等 bootout 后 bootstrap）
        self.assertIn("ensure_label com.wave-monitor.config", s)
        self.assertIn("ensure_label com.wave-monitor.config-tunnel", s)
        self.assertIn("ensure_label com.wave-monitor.config-url-sync", s)


class BoardButtonTests(unittest.TestCase):
    def test_settings_button_in_rendered_board(self):
        import domains.dashboard.scan_log as sl
        with tempfile.TemporaryDirectory() as d:
            orig = sl.BOARD
            sl.BOARD = Path(d) / "看板.html"
            try:
                sl.render_board()
                html = sl.BOARD.read_text(encoding="utf-8")
                self.assertIn("setting-btn", html)
                self.assertIn(">设置</a>", html)
                self.assertIn(f'href="{sl.SETTINGS_URL}"', html)
                self.assertIn("headline", html)
            finally:
                sl.BOARD = orig


class ServerAuthRouteTests(unittest.TestCase):
    """服务端路由鉴权：未登录 API 401，登录后可访问，写操作需 CSRF。"""

    def setUp(self):
        from domains.config import server
        self.server = server
        self.handler = server.Handler
        self.fake = MagicMock()
        self.fake.headers = {}
        self.fake.client_address = ("127.0.0.1", 12345)
        self.fake.path = "/api/config"
        self.fake.wfile = MagicMock()

    def test_unauthed_api_returns_401(self):
        h = self.handler.__new__(self.handler)
        h.path = "/api/config"
        h.headers = {}
        h.client_address = ("127.0.0.1", 1)
        h.wfile = MagicMock()
        h._err = MagicMock()
        h.do_GET()
        h._err.assert_called_once()
        self.assertEqual(h._err.call_args[0][1], 401)

    def test_is_https_forwarded_proto(self):
        h = self.handler.__new__(self.handler)
        h.headers = {"X-Forwarded-Proto": "https"}
        self.assertTrue(h._is_https())
        h.headers = {}
        self.assertFalse(h._is_https())


if __name__ == "__main__":
    unittest.main()

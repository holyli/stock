"""URL token 会话兜底：浏览器不保存/回传 Cookie 时仍能登录并读取配置。

背景：部分浏览器环境（内置浏览器/隐私策略）会拦截 XHR/fetch 且不回传 Secure Cookie，
只有导航请求可用。此时登录走原生 form POST -> 302 到 /?t=<token>，服务端从 URL
读取 token 识别登录态并内联配置数据，前端无需 fetch 即可渲染。
"""

from __future__ import annotations

import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

PROJECT_DIR = Path(__file__).resolve().parents[1]


class UrlTokenSessionTests(unittest.TestCase):
    """端到端：用独立 server 实例 + 已知口令，验证无 Cookie 时 URL token 可用。"""

    def setUp(self):
        import sys
        sys.path.insert(0, str(PROJECT_DIR))
        from domains.config import auth, server

        self.auth = auth
        self.server_mod = server
        # 临时 auth 数据目录：口令哈希写独立 .env，不碰用户 ~/.env
        self.tmp = tempfile.TemporaryDirectory()
        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text(
            f"{auth.PASSWORD_ENV}={auth.hash_password('urltoken-test')}\n",
            encoding="utf-8",
        )
        self.env_patcher = patch.object(
            auth, "load_secret",
            side_effect=lambda name: env_file.read_text().split("=", 1)[1].strip()
            if name == auth.PASSWORD_ENV else None,
        )
        # server 模块里 load_secret 是 auth.load_secret，patch auth 即可
        self.env_patcher.start()

        class NoCookieOpener(urllib.request.HTTPCookieProcessor):
            """显式不保存任何 Cookie，模拟用户浏览器的 Cookie 被拦截环境。"""

            def __init__(self):
                super().__init__(CookieJar())

            def http_response(self, request, response):
                return response  # 不提取 Set-Cookie

            https_response = http_response

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None  # 手动检查 302，不自动跟随

        self.opener = urllib.request.build_opener(NoCookieOpener(), NoRedirect())
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.env_patcher.stop()
        self.tmp.cleanup()

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def _post_form(self, path, data):
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(self._url(path), data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            return self.opener.open(req, timeout=5)
        except urllib.error.HTTPError as e:
            return e

    def test_form_login_returns_token_in_location(self):
        """表单登录成功后 302 到 /?t=<token>，即使带 Set-Cookie 也有 URL token 兜底。"""
        r = self._post_form("/login-form", {"password": "urltoken-test"})
        self.assertEqual(r.status, 302)
        loc = r.headers.get("Location", "")
        self.assertTrue(loc.startswith("/?t="), f"期望 /?t=<token>，实际 {loc!r}")
        token = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["t"][0]
        self.assertTrue(self.auth.verify_session(token), "URL 中的 token 应可校验通过")
        self.assertIn("Set-Cookie", r.headers)  # 兼容正常浏览器

    def test_get_root_with_url_token_inlines_config_without_cookie(self):
        """无 Cookie、仅带 URL token 的 GET / 应内联 boot-data（含 schema/csrf）。"""
        r = self._post_form("/login-form", {"password": "urltoken-test"})
        loc = r.headers["Location"]
        token = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["t"][0]

        # 关键：请求不带任何 Cookie 头
        resp = self.opener.open(self._url("/?t=" + token), timeout=5)
        html = resp.read().decode("utf-8")
        self.assertIn('id="boot-data"', html, "已登录页面应内联 boot-data")
        self.assertIn('"schema"', html, "内联数据应含 schema")
        self.assertIn('"csrf_token"', html, "内联数据应含 csrf_token")

    def test_get_root_without_token_shows_no_inline_data(self):
        """未登录（无 token 无 Cookie）不应内联配置数据，安全边界不破。"""
        resp = self.opener.open(self._url("/"), timeout=5)
        html = resp.read().decode("utf-8")
        self.assertNotIn('id="boot-data"', html, "未登录页面不得内联配置")

    def test_api_config_with_url_token_without_cookie(self):
        """无 Cookie、仅带 URL token 时 /api/config 应返回 200（兜底通道）。"""
        r = self._post_form("/login-form", {"password": "urltoken-test"})
        token = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["Location"]).query)["t"][0]
        resp = self.opener.open(self._url("/api/config?t=" + token), timeout=5)
        self.assertEqual(resp.status, 200)
        self.assertIn('"schema"', resp.read().decode("utf-8"))

    def test_json_login_returns_session_token_for_cookie_blocked_browser(self):
        """fetch 登录成功也要回传 token：否则 Cookie 被拦时下一步读配置立刻 401。"""
        import json
        body = json.dumps({"password": "urltoken-test"}).encode()
        req = urllib.request.Request(
            self._url("/api/login"), data=body,
            headers={"Content-Type": "application/json"})
        resp = self.opener.open(req, timeout=5)  # opener 不保存 Set-Cookie
        data = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(data.get("ok"))
        token = data.get("session_token")
        self.assertTrue(token and self.auth.verify_session(token))
        self.assertTrue(data.get("csrf_token"))
        # 无 Cookie，仅用返回的 token 访问配置接口应成功
        r = self.opener.open(self._url("/api/config?t=" + urllib.parse.quote(token, safe=".")),
                             timeout=5)
        self.assertEqual(r.status, 200)
        self.assertIn('"schema"', r.read().decode("utf-8"))

    def test_page_consumes_json_login_token(self):
        """前端必须把 /api/login 返回的 token 同步到 URL/后续 API。"""
        page = (PROJECT_DIR / "domains" / "config" / "page.html").read_text(encoding="utf-8")
        self.assertIn("j.session_token", page)
        self.assertIn("function syncUrlToken", page)


if __name__ == "__main__":
    unittest.main()

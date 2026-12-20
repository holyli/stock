"""config 域：本地 HTTP 服务（标准库，绑 127.0.0.1:8765，可经 cloudflared 隧道外网访问）。

提供配置查看/编辑的 web 页面与 API。**所有 API 需登录鉴权**：
- 口令 PBKDF2 哈希在 ~/.env（CONFIG_WEB_PASSWORD_HASH），启动前校验存在；
- 登录后下发 HMAC 签名 Cookie（2h），写操作额外校验 X-CSRF-Token；
- 未登录访问 API 返回 401，页面前端据此跳登录框。

手动启动：`python -m domains.config.server`；生产由 launchd com.wave-monitor.config 常驻。
设口令：`python -m domains.config.server --set-password`。
"""

from __future__ import annotations

import json
import sys
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from domains.config import auth, store
from domains.config.schema import build_schema

HOST = "127.0.0.1"
PORT = 8765
PAGE_PATH = Path(__file__).with_name("page.html")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 精简日志，不写每条静态请求

    def _diag(self) -> None:
        """排障用访问日志：记录每个请求的路径/Cookie/转发头/鉴权结果。"""
        try:
            from domains.common.utils import PROJECT_DIR
            path = (PROJECT_DIR / "logs" / "config_access.log")
            path.parent.mkdir(parents=True, exist_ok=True)
            cookie_present = bool(self._session())
            xfp = self.headers.get("X-Forwarded-Proto", "-")
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{self.command} {self.path} "
                         f"cookie={cookie_present} xfp={xfp} "
                         f"authed={self._authed()}\n")
        except Exception:  # noqa: BLE001 - 日志绝不干扰请求
            pass

    # ---------- 响应工具 ----------
    def _cors_headers(self):
        """允许同源/隧道场景下的 fetch POST（application/json + 自定义头会触发预检）。

        同源请求本不需要 CORS，但部分浏览器/嵌入环境会把 trycloudflare 域视为跨源，
        缺少预检响应会导致 POST 在发出前就 Failed to fetch。
        """
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-CSRF-Token, Cookie")
        self.send_header("Access-Control-Max-Age", "600")

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200, headers: dict | None = None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   headers=headers)

    def _redirect(self, location: str, headers: dict | None = None):
        """302 导航跳转：用于表单登录回退通道（不依赖前端 fetch）。"""
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def do_OPTIONS(self):
        """CORS 预检：浏览器对 JSON/自定义头 POST 先发 OPTIONS，必须 204 响应。"""
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors_headers()
        self.end_headers()

    def _err(self, msg: str, code: int = 400):
        self._json({"ok": False, "error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        ctype = self.headers.get("Content-Type", "")
        # 表单登录回退通道：application/x-www-form-urlencoded
        if "x-www-form-urlencoded" in ctype:
            try:
                parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                return {k: v[0] for k, v in parsed.items()}
            except UnicodeDecodeError:
                return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _session(self) -> str | None:
        # 优先从 Cookie 读；浏览器环境若拦截/不回传 Cookie，则回退到 URL 参数 ?t=
        # （表单登录成功后 302 到 /?t=<token>，仅依赖导航请求）。
        raw = self.headers.get("Cookie", "")
        try:
            cookie = SimpleCookie()
            cookie.load(raw)
            morsel = cookie.get(auth.SESSION_COOKIE)
            if morsel and morsel.value:
                return morsel.value
        except Exception:  # noqa: BLE001
            pass
        try:
            qs = parse_qs(urlparse(self.path).query)
            token = (qs.get("t") or [None])[0]
            return token if token else None
        except Exception:  # noqa: BLE001
            return None

    def _authed(self) -> bool:
        return auth.verify_session(self._session())

    def _is_https(self) -> bool:
        """cloudflared 隧道带 X-Forwarded-Proto: https；本地直连则不带。"""
        return str(self.headers.get("X-Forwarded-Proto", "")).lower() == "https"

    # ---------- GET ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        self._diag()
        # 页面本身不过滤（前端负责显示登录框）；所有 API 必须登录
        if path in ("/", "/index.html"):
            if not PAGE_PATH.exists():
                return self._err("页面文件缺失", 500)
            html = PAGE_PATH.read_text(encoding="utf-8")
            # 已登录时把 schema/csrf 内联进页面：前端无需 fetch /api/config 即可渲染，
            # 规避部分浏览器环境对 XHR/fetch 的拦截（导航请求不受影响）。
            if self._authed():
                session = self._session()
                inline = {
                    "ok": True,
                    "schema": build_schema(store.read_config()),
                    "csrf_token": auth.csrf_token(session),
                }
                payload = json.dumps(inline, ensure_ascii=False).replace("<", "\\u003c")
                tag = f'<script id="boot-data" type="application/json">{payload}</script>'
                html = html.replace("</body>", tag + "</body>")
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if not self._authed():
            return self._err("未登录", 401)
        if path == "/api/config":
            return self._json({"ok": True, "schema": build_schema(store.read_config())})
        if path == "/api/history":
            return self._json({"ok": True, "versions": store.history()})
        if path.startswith("/api/version/"):
            try:
                vid = int(path.rsplit("/", 1)[-1])
                return self._json({"ok": True, "version": store.get_version(vid)})
            except ValueError as exc:
                return self._err(str(exc))
        return self._err("未找到", 404)

    # ---------- POST ----------
    def do_POST(self):
        path = self.path.split("?", 1)[0]
        self._diag()
        body = self._body()

        # 登录：唯一免鉴权接口
        if path == "/api/login":
            ip = self._client_ip()
            if auth.is_locked(ip):
                return self._err("尝试过多，请稍后再试", 429)
            encoded = auth.require_password_configured()
            if not auth.verify_password(str(body.get("password", "")), encoded):
                auth.login_failed(ip)
                return self._err("口令错误", 401)
            auth.login_success(ip)
            session = auth.issue_session()
            secure = "; Secure" if self._is_https() else ""
            cookie = (f"{auth.SESSION_COOKIE}={session}; HttpOnly; SameSite=Strict"
                      f"{secure}; Path=/; Max-Age={auth.SESSION_TTL}")
            # 同时返回会话 token：部分浏览器环境不保存/不回传 Cookie，
            # 前端可把它作为 URL token 附加到后续 API（与表单登录兜底通道一致）。
            return self._json({"ok": True, "csrf_token": auth.csrf_token(session),
                               "session_token": session},
                              headers={"Set-Cookie": cookie})

        # 表单登录回退通道：浏览器若能加载页面却拦截 XHR/fetch 时，
        # 用原生 form 提交走导航请求完成登录，302 回首页后由内联 boot-data 渲染。
        if path == "/login-form":
            ip = self._client_ip()
            if auth.is_locked(ip):
                return self._redirect("/?e=" + quote("尝试过多，请稍后再试"))
            encoded = auth.require_password_configured()
            if not auth.verify_password(str(body.get("password", "")), encoded):
                auth.login_failed(ip)
                return self._redirect("/?e=" + quote("口令错误"))
            auth.login_success(ip)
            session = auth.issue_session()
            secure = "; Secure" if self._is_https() else ""
            cookie = (f"{auth.SESSION_COOKIE}={session}; HttpOnly; SameSite=Strict"
                      f"{secure}; Path=/; Max-Age={auth.SESSION_TTL}")
            # URL 带 token 兜底：即使浏览器不保存/不回传 Cookie，导航回首页也能识别登录态；
            # 同时正常下发 Cookie 供 fetch 通道使用。
            return self._redirect("/?t=" + quote(session, safe="."),
                                  headers={"Set-Cookie": cookie})

        # 其余接口必须已登录
        if not self._authed():
            return self._err("未登录", 401)
        session = self._session()

        if path == "/api/logout":
            secure = "; Secure" if self._is_https() else ""
            cookie = (f"{auth.SESSION_COOKIE}=; HttpOnly; SameSite=Strict"
                      f"{secure}; Path=/; Max-Age=0")
            return self._json({"ok": True}, headers={"Set-Cookie": cookie})

        # 写操作：CSRF 校验
        if path in ("/api/preview", "/api/save", "/api/rollback"):
            if not auth.verify_csrf(session, self.headers.get(auth.CSRF_HEADER)):
                return self._err("CSRF 校验失败", 403)

        try:
            if path == "/api/preview":
                return self._json({"ok": True,
                                   "diff": store.preview_diff(body.get("changes", []))})
            if path == "/api/save":
                res = store.apply_changes(body.get("changes", []),
                                          summary=body.get("summary", ""))
                return self._json({"ok": True, **res})
            if path == "/api/rollback":
                vid = int(body.get("version"))
                return self._json({"ok": True, **store.rollback_to(vid)})
        except (ValueError, KeyError) as exc:
            return self._err(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._err(f"服务器错误: {exc}", 500)
        return self._err("未找到", 404)


def serve(host: str = HOST, port: int = PORT) -> None:
    # 启动前强制检查口令已配置：无口令绝不允许启动（防止公网裸奔）
    auth.require_password_configured()
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"配置中心已启动：http://{host}:{port}（需口令登录）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("已停止")
    finally:
        srv.server_close()


def main() -> None:
    """CLI 入口：--set-password 设口令，否则启动服务。"""
    if "--set-password" in sys.argv:
        try:
            p = auth.set_password()
            print(f"口令已写入 {p}（权限 600）。请妥善保管。")
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            sys.exit(1)
        return
    serve()


if __name__ == "__main__":
    main()

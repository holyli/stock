"""config 域：本地 HTTP 服务（标准库，仅绑 127.0.0.1）。

提供配置查看/编辑的 web 页面与 API。无常驻需求，用 `python -m domains.config.server`
启动，浏览器打开 http://127.0.0.1:8765 。所有写操作经 store 的原子写与版本管理。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from domains.config import store
from domains.config.schema import build_schema

HOST = "127.0.0.1"
PORT = 8765
PAGE_PATH = Path(__file__).with_name("page.html")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 精简日志：只写业务行，不写每条静态请求
        pass

    # ---------- 响应工具 ----------
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _err(self, msg: str, code: int = 400):
        self._json({"ok": False, "error": msg}, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # ---------- 路由 ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        try:
            if path in ("/", "/index.html"):
                if not PAGE_PATH.exists():
                    return self._err("页面文件缺失", 500)
                return self._send(200, PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/config":
                cfg = store.read_config()
                return self._json({"ok": True, "schema": build_schema(cfg)})
            if path == "/api/history":
                return self._json({"ok": True, "versions": store.history()})
            if path.startswith("/api/version/"):
                vid = int(path.rsplit("/", 1)[-1])
                return self._json({"ok": True, "version": store.get_version(vid)})
        except (ValueError, FileNotFoundError) as exc:
            return self._err(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._err(f"服务器错误: {exc}", 500)
        return self._err("未找到", 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        body = self._body()
        try:
            if path == "/api/preview":
                return self._json({"ok": True, "diff": store.preview_diff(body.get("changes", []))})
            if path == "/api/save":
                res = store.apply_changes(body.get("changes", []), summary=body.get("summary", ""))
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
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"配置中心已启动：http://{host}:{port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    serve()

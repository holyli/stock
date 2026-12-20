#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""腾讯文档 token 缓存：macOS Keychain 主存储 + 600 权限文件降级。

背景（2026-12-15）：
  腾讯文档上传凭证由 WorkBuddy 会话注入的 CODEBUDDY_MCP_CONFIG 网关换取，
  launchd 定时任务没有这段环境变量，过去只能靠每小时的会话任务推送。
  实测网关换出的 personal.token 是稳定长期 token（连续调用 sha256 一致、
  provider 无过期字段），且在清掉所有会话变量的 env -i 环境下仍可鉴权，
  所以把它缓存下来供 launchd 复用是成立的。

安全设计：
  1. 主存储放 login.keychain（系统加密，磁盘无明文）；写入时 -T /usr/bin/security
     预置信任，实测 launchd 精简环境读取无 GUI 弹窗，不会卡死无人值守。
  2. 降级才写文件，权限 600，且目录已在 .gitignore（data/）。
  3. 缓存值含 written_at 时间戳；超过 MAX_AGE_SECONDS 视为陈旧，提示会话任务续期。
  4. 所有对外状态接口均脱敏，token 绝不写进日志或 stdout（除 -w 显式取值）。
  5. token 被撤销时运行 `python tools/tdoc_token_cache.py --clear` 一键清除。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

CACHE_FILE = PROJECT_DIR / "data" / ".tdoc_token_cache"
KEYCHAIN_SERVICE = "wave-monitor-tdoc"
KEYCHAIN_ACCOUNT = "personal"
MAX_AGE_SECONDS = 7 * 24 * 3600  # 7 天未刷新视为陈旧
SECURITY_BIN = "/usr/bin/security"


def _now() -> float:
    return time.time()


def _encode(token: str) -> str:
    """缓存值带写入时间戳，兼容 Keychain 与文件两种载体。"""
    return json.dumps({"token": token, "written_at": _now()})


def _decode(raw: str | None) -> tuple[str, float] | None:
    """解析缓存值，兼容早期纯 token 格式（无时间戳视为陈旧）。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            token = obj.get("token")
            if token:
                return str(token), float(obj.get("written_at") or 0)
        except (ValueError, TypeError):
            return None
    return raw, 0.0


# ── Keychain（主存储） ──────────────────────────────────────────────────
def keychain_read() -> tuple[str, float] | None:
    """从 login.keychain 读取 (token, written_at)；无条目或出错返回 None。"""
    if not Path(SECURITY_BIN).exists():
        return None
    try:
        r = subprocess.run(
            [SECURITY_BIN, "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return _decode(r.stdout)


def keychain_write(token: str) -> bool:
    """写入/更新 Keychain 条目。-T 预置信任，避免 launchd 下 GUI 弹窗卡死。"""
    if not Path(SECURITY_BIN).exists() or not token:
        return False
    try:
        r = subprocess.run(
            [SECURITY_BIN, "add-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w", _encode(token),
             "-T", SECURITY_BIN, "-U"],
            capture_output=True, text=True, timeout=10, check=False)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def keychain_delete() -> bool:
    if not Path(SECURITY_BIN).exists():
        return False
    try:
        r = subprocess.run(
            [SECURITY_BIN, "delete-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT],
            capture_output=True, text=True, timeout=10, check=False)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ── 文件（降级存储） ────────────────────────────────────────────────────
def file_read(path: Path | None = None) -> tuple[str, float] | None:
    path = CACHE_FILE if path is None else path
    try:
        return _decode(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return None


def file_write(token: str, path: Path | None = None) -> bool:
    """原子写文件并强制 600 权限（失败视为写入失败，不留半截缓存）。"""
    path = Path(CACHE_FILE if path is None else path)
    if not token:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_encode(token), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def file_delete(path: Path | None = None) -> bool:
    path = Path(CACHE_FILE if path is None else path)
    try:
        path.unlink()
        return True
    except OSError:
        return False


# ── 会话侧：抓取并写入缓存 ──────────────────────────────────────────────
def fetch_session_token() -> str | None:
    """从当前 WorkBuddy 会话的网关换稳定 personal.token；失败返回 None。

    与 skill 的 _load_tokens() 走同一端点，但不 import skill（插件版本路径带 hash，
    硬编码不稳）。非宿主管理环境下退化为直接读 TDOC_* 环境变量。
    """
    raw = os.environ.get("CODEBUDDY_MCP_CONFIG")
    if raw:
        try:
            cfg = json.loads(raw) if raw.lstrip().startswith("{") \
                else json.loads(Path(raw).read_text(encoding="utf-8-sig"))
            servers = cfg.get("mcpServers") or {}
            server = servers.get("connector-proxy") or servers.get("workbuddy") or {}
            url = (server.get("url") or "").rstrip("/")
            headers = {k: v for k, v in (server.get("headers") or {}).items()
                       if isinstance(k, str) and isinstance(v, str) and v}
            if url.endswith("/mcp") and any(k.lower() == "authorization" for k in headers):
                req = urllib.request.Request(
                    url + "/internal/tencent-docs/tokens", headers=headers)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                personal = data.get("personal") or {}
                if personal.get("available") and personal.get("token"):
                    return str(personal["token"])
        except (OSError, ValueError, TypeError, KeyError, urllib.error.URLError):
            pass
    return os.environ.get("TDOC_OAUTH_ACCESS_TOKEN") or None


def refresh_from_session(token_provider=None, *, path: Path | None = None) -> tuple[bool, str]:
    """会话任务调用：拿最新 token 写缓存。Keychain 优先，失败降级文件。

    返回 (是否成功, 来源标记)：source ∈ keychain/file/no_session_token/write_failed。
    """
    token = token_provider() if token_provider is not None else fetch_session_token()
    if not token:
        return False, "no_session_token"
    if keychain_write(token):
        file_delete(path)  # 清掉旧文件副本，避免两份不一致
        return True, "keychain"
    if file_write(token, path):
        return True, "file"
    return False, "write_failed"


# ── launchd 侧：读取并注入环境 ─────────────────────────────────────────
def load_cached(path: Path | None = None) -> tuple[str, float, str] | None:
    """读缓存：Keychain 优先、文件降级。返回 (token, written_at, source)。"""
    item = keychain_read()
    if item:
        return item[0], item[1], "keychain"
    item = file_read(path)
    if item:
        return item[0], item[1], "file"
    return None


def is_stale(written_at: float) -> bool:
    return not written_at or (_now() - written_at) > MAX_AGE_SECONDS


def inject_cached_token(path: Path | None = None) -> dict:
    """无会话票据时把缓存 token 注入环境，供 update_board.sh 子进程继承。

    返回脱敏状态字典（不含 token）：ok / source / stale / age_days。
    """
    cached = load_cached(path)
    if not cached or not cached[0]:
        return {"ok": False, "source": None, "stale": False, "age_days": None}
    token, written_at, source = cached
    os.environ["TDOC_OAUTH_ACCESS_TOKEN"] = token
    # 确保 skill 走「直接 token」分支，不被可能残留的宿主变量带回网关路径
    os.environ.pop("CODEBUDDY_MCP_CONFIG", None)
    os.environ.pop("WORKBUDDY_CONFIG_DIR", None)
    age = max(0.0, _now() - written_at) if written_at else None
    return {"ok": True, "source": source,
            "stale": is_stale(written_at),
            "age_days": round(age / 86400, 1) if age is not None else None}


def cache_info(path: Path | None = None) -> dict:
    """脱敏缓存状态，供日志/CLI 使用（绝不含 token 原文）。"""
    cached = load_cached(path)
    if not cached:
        return {"has_token": False}
    _, written_at, source = cached
    return {"has_token": True, "source": source,
            "stale": is_stale(written_at),
            "age_days": round(max(0.0, _now() - written_at) / 86400, 1)
            if written_at else None}


def clear(path: Path | None = None) -> dict:
    """一键清除两处缓存：token 被撤销时调用。"""
    return {"keychain": keychain_delete(), "file": file_delete(path)}


if __name__ == "__main__":
    if "--clear" in sys.argv:
        result = clear()
        print(f"缓存已清除: {result}")
    elif "--info" in sys.argv:
        print(json.dumps(cache_info(), ensure_ascii=False))
    else:
        print("用法: python tools/tdoc_token_cache.py [--clear|--info]")

"""撮合定时器动态启停控制器（2026-12-10 用户口径）。

launchd `com.wave-monitor.matcher`（StartInterval=300）是撮合心跳的定时器。
用户要求定时器**有未完成挂单且处于交易时间才运行**，否则停掉，避免空转；
下单域产生新挂单时若定时器未启动则启动。

本模块封装 launchctl 三个操作，全部幂等：
- `is_running()`      服务是否已装载（launchctl print 返回 0）
- `ensure_started()`  未装载则 bootstrap；已装载则 no-op
- `stop()`            已装载则 bootout；未装载则 no-op

所有 launchctl 失败只记日志、不抛异常——定时器启停是增强项，
不能因 launchd 不可用（如沙箱 EIO、无 plist）拖垮下单/撮合主流程。
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger("wave-monitor")

# launchd 服务标识与 plist 路径（与 com.wave-monitor.matcher.plist.template 同源）
LABEL = "com.wave-monitor.matcher"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _domain() -> str:
    """launchd 用户域，如 gui/501。"""
    import getpass
    try:
        import os
        return f"gui/{os.getuid()}"
    except Exception:  # noqa: BLE001 - 取不到 uid 就用当前用户名兜底
        return f"gui/{getpass.getuser()}"


def _run(cmd: list[str], timeout: int = 10) -> subprocess.CompletedProcess:
    """执行 launchctl 命令，返回 CompletedProcess；异常包装为空结果。"""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("launchctl 执行失败 %s：%s", " ".join(cmd), exc)
        return subprocess.CompletedProcess(cmd, -1, "", "")


def is_running() -> bool:
    """服务是否已装载（定时器是否在调度）。

    用 `launchctl print` 判断：返回 0 即服务存在（无论当前 state 是否 running，
    只要注册了 StartInterval 就是"定时器已启动"）。
    """
    proc = _run(["launchctl", "print", f"{_domain()}/{LABEL}"])
    return proc.returncode == 0


def ensure_started() -> bool:
    """未装载则 bootstrap 启动定时器；已装载则 no-op。

    返回 True 表示启动成功（或本就已启动）。plist 缺失时无法启动，记日志返回 False。
    """
    if is_running():
        return True
    if not PLIST_PATH.exists():
        logger.warning("撮合定时器 plist 不存在（%s），无法启动", PLIST_PATH)
        return False
    proc = _run(["launchctl", "bootstrap", _domain(), str(PLIST_PATH)])
    ok = proc.returncode == 0
    if ok:
        logger.info("撮合定时器已启动：launchctl bootstrap %s", LABEL)
    else:
        logger.warning("撮合定时器启动失败（rc=%s）：%s",
                       proc.returncode, proc.stderr.strip() or proc.stdout.strip())
    return ok


def stop() -> bool:
    """已装载则 bootout 停止定时器；未装载则 no-op。

    返回 True 表示已停止（或本就未运行）。
    """
    if not is_running():
        return True
    proc = _run(["launchctl", "bootout", f"{_domain()}/{LABEL}"])
    ok = proc.returncode == 0
    if ok:
        logger.info("撮合定时器已停止：launchctl bootout %s", LABEL)
    else:
        logger.warning("撮合定时器停止失败（rc=%s）：%s",
                       proc.returncode, proc.stderr.strip() or proc.stdout.strip())
    return ok

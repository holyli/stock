#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""board_push.py —— 扫描结束后自动把看板刷上腾讯文档云端。

设计要点：
- 同步执行 update_board.sh（带超时），确保上传结果可被捕获。
  上传约需 5-15 秒，在扫描完成之后执行，可接受；失败只写日志，
  绝不影响扫描结果（推送/下单已先行完成）。
- 由 scan_log.record_run() 在 render_board() 之后调用；因此无论 WorkBuddy
  自动化还是 launchd 兜底任务触发 main.py，扫描完成后看板都会自动刷新到云端。
- 也可独立运行：`python3 board_push.py` 手动刷一次。

行为约束：
- 不重试（上传失败就失败，下一轮扫描会再试）；避免多轮扫描叠加造成重复上传风暴。
- 若 update_board.sh 不存在或不可执行，直接返回，不报错。
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]  # 项目根（utils 在 domains/common/ 下）
UPDATE_SCRIPT = PROJECT_DIR / "update_board.sh"
TIMEOUT = 300  # 秒
# 防抖时间戳：记录上次节流推送的时刻（mtime 即时间戳，无需读内容）
THROTTLE_MARK = PROJECT_DIR / "data" / ".board_push_throttle"


def _throttle_ok(min_interval_seconds: int) -> bool:
    """距上次节流推送是否已过冷却期。

    THROTTLE_MARK 不存在（首次）或 mtime 距今 >= min_interval_seconds → True。
    """
    try:
        if not THROTTLE_MARK.exists():
            return True
        age = time.time() - THROTTLE_MARK.stat().st_mtime
        return age >= min_interval_seconds
    except OSError:
        return True


def _mark_throttle() -> None:
    """更新节流时间戳（mtime = now）。失败只记日志，不影响主流程。"""
    try:
        THROTTLE_MARK.parent.mkdir(parents=True, exist_ok=True)
        THROTTLE_MARK.touch()
    except OSError as exc:  # noqa: BLE001
        log_path = PROJECT_DIR / "logs" / "board_push.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as logf:
                logf.write(f"[board_push] 写节流时间戳失败: {exc}\n")
        except OSError:
            pass


def push_board_throttled(min_interval_seconds: int = 60) -> bool:
    """带防抖的看板推送：距上次 < min_interval_seconds 则跳过，否则推送并记时间戳。

    仅 matcher 成交后调用（扫描轮走 push_board()，不受防抖）。
    返回 True 表示已推送，False 表示被防抖跳过或推送失败。
    """
    if not _throttle_ok(min_interval_seconds):
        log_path = PROJECT_DIR / "logs" / "board_push.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as logf:
                age = time.time() - THROTTLE_MARK.stat().st_mtime
                logf.write(
                    f"[board_push] 防抖跳过：距上次 {age:.0f}s < "
                    f"{min_interval_seconds}s\n")
        except OSError:
            pass
        return False
    if push_board():
        _mark_throttle()
        return True
    return False


def push_board(timeout: int = TIMEOUT) -> bool:
    """同步执行看板上传。返回 True 表示上传成功。

    上传失败时写日志并返回 False，不抛出异常，保证主流程不受影响。
    """
    if not UPDATE_SCRIPT.exists():
        return False
    log_path = PROJECT_DIR / "logs" / "board_push.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as logf:
            proc = subprocess.run(
                ["/bin/bash", str(UPDATE_SCRIPT)],
                cwd=str(PROJECT_DIR),
                stdout=logf,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        return proc.returncode == 0
    except subprocess.TimeoutExpired:
        with open(log_path, "a", encoding="utf-8") as logf:
            logf.write(f"[board_push] 上传超时（>{timeout}s），本轮跳过\n")
        return False
    except Exception as exc:  # noqa: BLE001 - 上传失败不应影响主流程
        try:
            with open(log_path, "a", encoding="utf-8") as logf:
                logf.write(f"[board_push] 上传异常: {exc}\n")
        except OSError:
            pass
        return False


if __name__ == "__main__":
    ok = push_board()
    print("看板上传成功" if ok else "看板上传失败（见 logs/board_push.log）")

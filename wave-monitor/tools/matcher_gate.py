#!/usr/bin/env python3
"""matcher 门卫（2026-12-09 用户定，消除 launchd 空转；2026-12-10 改真正停定时器）。

launchd 每 5 分钟无条件拉起本脚本（StartInterval=300）。本脚本作为门卫：
- 非交易日（A股与港股均休市）→ **停掉定时器**（bootout）后退出
- 当前时间不在撮合窗口（config trade.match.window，默认 09:31-16:01）→ **停掉定时器**后退出
- 无挂单（open_orders 为空）→ **停掉定时器**后退出（等有新的待撮合交易再起来）
- 三者都满足 → **确保定时器在跑** + exec 主 matcher（main.py --match-only）

**2026-12-10 用户口径关键变更**：原来「无挂单/非窗口/非交易日」只是进程内
return 0（进程秒退），但 launchd 服务仍在调度、每 5 分钟仍拉起一次，属"伪空转"。
现在改为**真正停掉定时器**（`timer.stop()` → launchctl bootout），
由下单域产生新挂单时（`timer.ensure_started()` → bootstrap）再拉起。
这样闭环：无挂单/非交易时间停 → 新挂单启动 → 撮合到无挂单再停。

用法（由 launchd com.wave-monitor.matcher 调用）：
    python3 tools/matcher_gate.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 项目根：tools/ 的上一级
PROJECT_DIR = Path(__file__).resolve().parent.parent


def _now_hhmm() -> str:
    from datetime import datetime
    return datetime.now().strftime("%H:%M")


# 定时器控制器与判定依赖（函数级可注入，便于单测）
timer_stop = None              # 停掉定时器
timer_ensure_started = None    # 确保定时器在跑
_trading_day = None            # 交易日判定（可注入）
_in_window = None              # 撮合窗口判定（可注入）
_has_orders = None             # 是否有挂单判定（可注入）


def _load_timer() -> None:
    """加载定时器控制器；失败则退化为进程内秒退（timer_* 保持 None）。"""
    global timer_stop, timer_ensure_started
    try:
        from domains.matching.timer import stop, ensure_started
        timer_stop = stop
        timer_ensure_started = ensure_started
    except Exception as exc:  # noqa: BLE001
        print(f"[matcher_gate] 加载定时器控制器失败({exc})，退化为进程内秒退")


def _is_trading_day() -> bool:
    """A股/港股任一开市即 True。判定失败放行（由 run_matcher 内部再判）。"""
    if _trading_day is not None:
        return _trading_day()
    try:
        from domains.common.api import trading_day_status
        st = trading_day_status()
        return bool(st.get("any"))
    except Exception as exc:  # noqa: BLE001
        print(f"[matcher_gate] 交易日判断失败({exc})，放行让主 matcher 自己判")
        return True


def _in_match_window() -> bool:
    """当前时间是否在撮合窗口内。判定失败放行。"""
    if _in_window is not None:
        return _in_window()
    try:
        from domains.common.api import load_config
        cfg = load_config(str(PROJECT_DIR / "config.yaml"))
        mwin = ((cfg.get("trade") or {}).get("match") or {}).get("window") or ["09:31", "16:01"]
        return mwin[0] <= _now_hhmm() <= mwin[1]
    except Exception as exc:  # noqa: BLE001
        print(f"[matcher_gate] 窗口判断失败({exc})，放行")
        return True


def _has_open_orders() -> bool:
    """是否有未完成挂单。判定失败放行。"""
    if _has_orders is not None:
        return _has_orders()
    try:
        from domains.order_exec.api import OrderStore
        store = OrderStore()
        return bool(store.open_orders())
    except Exception as exc:  # noqa: BLE001
        print(f"[matcher_gate] 挂单判断失败({exc})，放行")
        return True


def _stop_timer(reason: str) -> int:
    """停掉定时器并退出。timer_stop 为 None 时退化为进程内 return 0。"""
    if timer_stop is not None:
        timer_stop()
        print(f"[matcher_gate] {reason}，已停掉定时器")
    else:
        print(f"[matcher_gate] {reason}，跳过（无法控制定时器）")
    return 0


def _decide() -> int:
    """门卫判定：三种跳过场景真正停掉定时器；满足条件则拉起主 matcher。"""
    # 1) 交易日
    if not _is_trading_day():
        return _stop_timer("A股与港股均休市，跳过撮合")

    # 2) 撮合窗口
    if not _in_match_window():
        return _stop_timer(f"当前 {_now_hhmm()} 不在撮合窗口，跳过")

    # 3) 挂单
    if not _has_open_orders():
        return _stop_timer("无挂单，跳过撮合（等有新的待撮合交易再起来）")

    # 4) 三者都满足 → 确保定时器在跑（防御：被意外停掉但有挂单则拉起）
    if timer_ensure_started is not None:
        timer_ensure_started()

    # 5) exec 主 matcher（同进程替代）
    main_py = PROJECT_DIR / "main.py"
    venv_python = PROJECT_DIR / ".venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    print(f"[matcher_gate] 交易时段且有挂单，拉起主 matcher")
    try:
        os.execv(python, [python, str(main_py), "--match-only"])
    except FileNotFoundError:
        os.execv(sys.executable, [sys.executable, str(main_py), "--match-only"])
    return 0


def main() -> int:
    sys.path.insert(0, str(PROJECT_DIR))
    _load_timer()
    return _decide()


if __name__ == "__main__":
    sys.exit(main())

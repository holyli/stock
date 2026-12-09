#!/usr/bin/env python3
"""matcher 门卫（2026-12-09 用户定，消除 launchd 空转）。

launchd 每 5 分钟无条件拉起 main.py --match-only（StartInterval=300），
即使凌晨、非交易日、无挂单也在空转。本脚本作为门卫：
- 非交易日（A股与港股均休市）→ 直接退出，不拉起主 matcher
- 当前时间不在撮合窗口（config trade.match.window，默认 09:31-16:01）→ 直接退出
- 无挂单（open_orders 为空）→ 直接退出（等有新的待撮合交易再起来）
- 三者都满足 → exec 主 matcher（main.py --match-only），用同一进程替代，避免多一层进程

用法（由 launchd com.wave-monitor.matcher 调用，替换原 ProgramArguments 的 main.py --match-only）：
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


def main() -> int:
    sys.path.insert(0, str(PROJECT_DIR))

    # 1) 交易日判断
    try:
        from utils import trading_day_status
        st = trading_day_status()
        if not st.get("any"):
            print(f"[matcher_gate] {st.get('date')}：A股与港股均休市，跳过撮合")
            return 0
    except Exception as exc:  # noqa: BLE001 - 判断失败不挡主流程
        print(f"[matcher_gate] 交易日判断失败({exc})，放行让主 matcher 自己判")
        # 放行：由 run_matcher 内部再判（有 status 判断兜底）

    # 2) 撮合窗口判断（config trade.match.window，默认 09:31-16:01）
    try:
        from utils import load_config
        cfg = load_config(str(PROJECT_DIR / "config.yaml"))
        mwin = ((cfg.get("trade") or {}).get("match") or {}).get("window") or ["09:31", "16:01"]
        hhmm = _now_hhmm()
        if not (mwin[0] <= hhmm <= mwin[1]):
            print(f"[matcher_gate] 当前 {hhmm} 不在撮合窗口 {mwin[0]}-{mwin[1]}，跳过")
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[matcher_gate] 窗口判断失败({exc})，放行")
        hhmm = ""

    # 3) 无挂单判断（等有新的待撮合交易再起来）
    try:
        from order_store import OrderStore
        store = OrderStore()
        open_orders = store.open_orders()
        if not open_orders:
            print(f"[matcher_gate] 无挂单，跳过撮合（等有新的待撮合交易再起来）")
            return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[matcher_gate] 挂单判断失败({exc})，放行")

    # 4) 三者都满足 → exec 主 matcher（同进程替代）
    main_py = PROJECT_DIR / "main.py"
    venv_python = PROJECT_DIR / ".venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    print(f"[matcher_gate] 交易时段且有挂单，拉起主 matcher")
    try:
        os.execv(python, [python, str(main_py), "--match-only"])
    except FileNotFoundError:
        # 回退：用当前解释器
        os.execv(sys.executable, [sys.executable, str(main_py), "--match-only"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

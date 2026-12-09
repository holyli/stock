#!/bin/bash
# launchd_fallback.sh —— 本项目 launchd 兜底入口
#
# 作用：launchd 定时触发时，先判断 WorkBuddy 主任务是否刚跑过（近期扫描记录），
#       已跑过则跳过（避免双跑），未跑过则兜底执行 main.py 扫描。
#
# 用法（plist 里 ProgramArguments）：
#   /bin/bash /Users/holyli/stock/wave-monitor/launchd_fallback.sh m60
#   /bin/bash /Users/holyli/stock/wave-monitor/launchd_fallback.sh daily
#   /bin/bash /Users/holyli/stock/wave-monitor/launchd_fallback.sh m60-trade
#   /bin/bash /Users/holyli/stock/wave-monitor/launchd_fallback.sh daily-trade
#   /bin/bash /Users/holyli/stock/wave-monitor/launchd_fallback.sh backfill
#   （-trade 后缀表示补单模式：只把信号交给模拟盘，不推送、不推进去重水位）
#   backfill = 读补单文件逐条执行交易时段外买卖点（2026-12-09 新增）
#
# 兜底窗口：FRESH_WINDOW 秒内若有扫描记录则视为 WorkBuddy 已处理，跳过。
#   配合 launchd 时点 = WorkBuddy 主任务 + 3 分钟，正常时主任务跑完记录在窗口内，
#   launchd 触发即跳过；主任务未跑时记录超出窗口，launchd 兜底执行。
# 2026-12-07 增强（用户要求）：**只要 WorkBuddy 对应任务已启动（进程在跑），无论是否完成，都跳过**，
#   避免 WorkBuddy 还在跑时 launchd 又起一个。判定顺序：先查进程，再查历史记录。

set -uo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$PROJ/.venv/bin/python"
[ -x "$PY" ] || PY="python3"
FRESH_WINDOW=240   # 4 分钟内已有扫描记录 → 视为 WorkBuddy 已处理

MODE="${1:-m60}"
case "$MODE" in
  m60|daily) PERIOD="$MODE"; TRADE_ONLY="" ;;
  m60-trade|daily-trade) PERIOD="${MODE%-trade}"; TRADE_ONLY="--trade-only" ;;
  backfill) PERIOD=""; TRADE_ONLY="" ;;
  *) echo "未知模式: $MODE（仅支持 m60 / daily / m60-trade / daily-trade / backfill）" >&2; exit 2 ;;
esac

stamp() { date "+%Y-%m-%d %H:%M:%S"; }

# ① 检查 WorkBuddy 对应任务是否**已启动**（main.py 进程在跑）。
#    注意：此处兜底自己还是 bash 进程（尚未 exec 到 main.py），
#    pgrep 匹配到的 main.py 必然是 WorkBuddy 任务（或其它扫描）的进程。
#    一旦 WorkBuddy 任务已启动，无论完成与否，launchd 都不再启动，避免重复。
if pgrep -f "$PROJ/main.py" >/dev/null 2>&1 || pgrep -f "main.py" >/dev/null 2>&1; then
  echo "[$(stamp)] WorkBuddy 任务已启动（main.py 进程在跑），launchd 兜底跳过（period=${PERIOD}）"
  exit 0
fi

# ② 检查 WorkBuddy 是否刚完成过（近期 scan_history 有记录）
FRESH=$("$PY" - "$PROJ" "$FRESH_WINDOW" <<'PYEOF'
import sys, json, datetime
from pathlib import Path
proj = Path(sys.argv[1])
window = int(sys.argv[2])
hist = proj / "logs" / "scan_history.jsonl"
if not hist.exists():
    print("no"); sys.exit(0)
try:
    lines = hist.read_text(encoding="utf-8").strip().splitlines()
    if not lines:
        print("no"); sys.exit(0)
    last = json.loads(lines[-1])
    ts = last.get("ts", "")
    t = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    age = (datetime.datetime.now() - t).total_seconds()
    print("yes" if 0 <= age <= window else "no")
except Exception:
    print("no")
PYEOF
)

if [ "$FRESH" = "yes" ]; then
  echo "[$(stamp)] WorkBuddy 已在近期处理过，launchd 兜底跳过（period=${PERIOD}）"
  exit 0
fi

echo "[$(stamp)] WorkBuddy 未处理，launchd 兜底执行（mode=${MODE}${TRADE_ONLY:+ $TRADE_ONLY}）"
if [ "$MODE" = "backfill" ]; then
  exec "$PY" "$PROJ/main.py" --backfill
fi
exec "$PY" "$PROJ/main.py" --once --period "$PERIOD" $TRADE_ONLY

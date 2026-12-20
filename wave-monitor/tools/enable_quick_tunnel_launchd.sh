#!/bin/bash
# 在本机终端执行一次：停止手动进程，清理 plist 扩展属性，装载三个常驻任务。
# 由用户本机终端运行（WorkBuddy 执行环境无法 bootstrap launchd）。
set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LA="$HOME/Library/LaunchAgents"
UID_NUM="$(id -u)"
LABELS=(com.wave-monitor.config com.wave-monitor.config-tunnel com.wave-monitor.config-url-sync)

# --sync-only：只重装「URL 同步」job，不动正在运行的 config server / 隧道。
# 用于已常驻、仅需恢复分钟级自愈的场景（避免重启隧道导致域名变化）。
if [[ "${1:-}" == "--sync-only" ]]; then
  LABELS=(com.wave-monitor.config-url-sync)
  echo "== 仅重装 URL 同步任务（不动 config server / 隧道）=="
else
  echo "== 1/3 停止手动进程 =="
fi

if [ "${1:-}" != "--sync-only" ]; then
if command -v lsof >/dev/null 2>&1; then
  web_pids="$(lsof -nP -iTCP:8765 -sTCP:LISTEN -t 2>/dev/null || true)"
  for pid in $web_pids; do
    kill -TERM "$pid" 2>/dev/null || true
    echo "   已停止 8765 监听进程 $pid"
  done
fi
tunnel_pids="$(pgrep -f 'cloudflared tunnel --url http://127.0.0.1:8765' 2>/dev/null || true)"
for pid in $tunnel_pids; do
  kill -TERM "$pid" 2>/dev/null || true
  echo "   已停止手动 cloudflared $pid"
done
fi

echo "== 2/3 清理 plist 扩展属性 =="
for label in "${LABELS[@]}"; do
  xattr -d com.apple.provenance "$LA/$label.plist" 2>/dev/null || true
  printf '   %-42s %s\n' "$label" "$(xattr "$LA/$label.plist" 2>/dev/null | tr '\n' ' ' || echo clean)"
done

echo "== 3/3 装载 launchd =="
for label in "${LABELS[@]}"; do
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  if launchctl bootstrap "gui/$UID_NUM" "$LA/$label.plist" 2>&1; then
    echo "   ✓ $label"
  else
    echo "   ✗ $label 装载失败，检查 plist 与 ~/Library/Logs 中的 launchd 日志"
  fi
done

echo "== 验证 =="
launchctl list | grep wave || echo "   （暂无 wave 任务）"
curl -s -o /dev/null -w '   本地配置页 / -> HTTP %{http_code}\n' http://127.0.0.1:8765/ || true
echo "   最新隧道 URL："
grep -Eho 'https://[a-z0-9-]+\.trycloudflare\.com' \
  "$PROJ/logs/launchd.config-tunnel.err.log" "$PROJ/logs/launchd.config-tunnel.out.log" 2>/dev/null | tail -1 || true

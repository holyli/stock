#!/bin/bash
# install_backfill.sh —— 注册「9:35 读文件补单」launchd 任务（2026-12-09）
#
# 背景：trade plist 内容已更新为 9:35 + --backfill，但带 com.apple.provenance
#       标记，launchd 拒绝注册（报 5: Input/output error）。在你自己的终端
#       执行本脚本即可清除标记并注册。
#
# 用法：bash /Users/holyli/stock/wave-monitor/install_backfill.sh

set -uo pipefail

PROJ="/Users/holyli/stock/wave-monitor"
LA="$HOME/Library/LaunchAgents"
PLIST="$LA/com.wave-monitor.trade.plist"
LABEL="com.wave-monitor.trade"
UID_NUM="$(id -u)"

echo "== 1/5 从模板重新生成 plist =="
sed "s#__PROJECT_DIR__#$PROJ#g" "$PROJ/com.wave-monitor.trade.plist.template" > "$PLIST"
echo "   已生成：$PLIST"

echo "== 2/5 清除 com.apple.provenance（launchd 拒绝注册的元凶）=="
for i in 1 2 3 4 5; do
  xattr -d com.apple.provenance "$PLIST" 2>/dev/null || true
  if ! xattr "$PLIST" 2>/dev/null | grep -q provenance; then
    echo "   ✓ provenance 已清除（第 $i 次）"
    break
  fi
  sleep 1
done
# 兜底：清所有扩展属性
xattr -c "$PLIST" 2>/dev/null || true
if xattr "$PLIST" 2>/dev/null | grep -q provenance; then
  echo "   ⚠ provenance 仍在，尝试 sudo 清除（会要求输入密码）："
  sudo xattr -d com.apple.provenance "$PLIST" 2>/dev/null || true
fi
echo "   当前扩展属性：$(xattr "$PLIST" 2>/dev/null || echo '无')"

echo "== 3/5 校验 plist =="
plutil -lint "$PLIST" || exit 1

echo "== 4/5 重启任务 =="
launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
if launchctl bootstrap "gui/$UID_NUM" "$PLIST"; then
  echo "   ✓ bootstrap 成功"
else
  echo "   ✗ bootstrap 失败。若仍报 Input/output error，手动执行："
  echo "     sudo xattr -c \"$PLIST\""
  echo "     launchctl bootstrap gui/$UID_NUM \"$PLIST\""
  exit 1
fi

echo "== 5/5 验证 =="
sleep 2
launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null | grep -E "state =|runs =|schedule|interval" | head -10 || {
  echo "   ✗ 服务未找到"; exit 1;
}
echo
echo "✓ 完成。补单任务已注册：每个交易日 09:35 执行 main.py --backfill"
echo "  （读 data/pending_signals.jsonl 逐笔补单 + 重挂昨日撤单卖单）"
echo "  日志：tail -f $PROJ/logs/launchd.trade.err.log"

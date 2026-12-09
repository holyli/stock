#!/bin/bash
# 装载 matcher launchd(每 5 分钟撮合心跳)
# 用法: bash /Users/holyli/stock/wave-monitor/load_matcher.sh
# 完成后: launchctl print gui/501/com.wave-monitor.matcher 应能看到服务
# 卸载: launchctl bootout gui/501/com.wave-monitor.matcher

set -e
LA=/Users/holyli/Library/LaunchAgents
PLIST=$LA/com.wave-monitor.matcher.plist

echo "=== 1. 校验 plist ==="
plutil -lint "$PLIST"

echo
echo "=== 2. 清除 provenance 标记(可能顽固,多重试几次) ==="
for i in 1 2 3; do
  xattr -d com.apple.provenance "$PLIST" 2>/dev/null || true
  if ! xattr "$PLIST" 2>/dev/null | grep -q provenance; then
    echo "   ✓ provenance 已清除(第 $i 次尝试)"
    break
  fi
done

echo
echo "=== 3. Bootstrap launchd ==="
launchctl bootout "gui/$(id -u)/com.wave-monitor.matcher" 2>/dev/null || true
if launchctl bootstrap "gui/$(id -u)" "$PLIST"; then
  echo "   ✓ 已注册"
else
  echo "   ✗ Bootstrap 失败"
  echo
  echo "   可能原因:"
  echo "   - plist 带 com.apple.provenance 且 xattr 清不掉 → 尝试:"
  echo "     sudo xattr -d com.apple.provenance $PLIST"
  echo "   - 权限问题 → 尝试:"
  echo "     sudo chown $(whoami) $PLIST && sudo chmod 644 $PLIST"
  exit 1
fi

echo
echo "=== 4. 验证 ==="
sleep 2
if launchctl print "gui/$(id -u)/com.wave-monitor.matcher" >/dev/null 2>&1; then
  launchctl print "gui/$(id -u)/com.wave-monitor.matcher" | grep -E "label|program|interval|state|runs" | head -8
  echo
  echo "✓ 装载成功,下一次撮合会在 5 分钟内执行"
  echo "  日志: tail -f /Users/holyli/stock/wave-monitor/logs/launchd.matcher.out.log"
else
  echo "✗ 服务未找到,装载失败"
  exit 1
fi

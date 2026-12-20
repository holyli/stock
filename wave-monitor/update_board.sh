#!/bin/bash
# update_board.sh —— 统一「扫描看板」更新脚本
#
# 功能：把本地 output/扫描看板.html 重新打包成 .aipage，上传到腾讯文档，
#       用 aicanvas.reimport_page 整份覆盖已有的 page（file_id=MloDuXilGLSd，
#       在线链接 https://docs.qq.com/page/DTWxvRHVYaWxHTFNk 保持不变）。
#
# 供两类调用方使用：
#   - WorkBuddy 自动化任务（prompt 里执行本脚本）
#   - launchd 兜底任务（plist 里 ProgramArguments 指向本脚本）
# 无论哪个定时任务跑完，都调用本脚本把最新扫描结果刷上云端看板。
#
# 用法：
#   bash update_board.sh            # 重新生成本地看板并上传刷新云端
#   bash update_board.sh --dry      # 只重新生成本地看板，不上传（调试）
#
# 依赖：
#   - node（aipage_pack.js 用，系统 node 即可）
#   - 腾讯文档 skill 目录下的 tencentdocs.py / import_file.py / aipage_pack.js
#   - 腾讯文档连接器已授权（鉴权失败会如实报错，不静默）

set -uo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="/Users/holyli/.workbuddy/plugins/cache/workbuddy-builtin/tencent-docs-plugin/5.12.3-wb.45538627.gecf7b820.h58c886056453/skills/tencent-docs"
BOARD="$PROJ/output/扫描看板.html"
PAGE_FILE_ID="MloDuXilGLSd"          # 已有 page 的真实 file_id（搜索「波段扫描看板」所得）
PAGE_TITLE="波段扫描看板"
DRY=0

for arg in "$@"; do
  case "$arg" in
    --dry) DRY=1 ;;
    *) echo "未知参数: $arg" >&2; exit 2 ;;
  esac
done

stamp() { date "+%Y-%m-%d %H:%M:%S"; }

# launchd 定时任务环境里 PATH 为空（launchctl getenv PATH 无输出），直接调
# `node` 会报 command not found，导致云端看板自动刷新静默失败（2026-12-15 实测）。
# 按候选顺序挑一个绝对路径的 node，找不到就明确报错，不再静默失败。
NODE_BIN="${NODE_BIN:-}"
if [ -z "$NODE_BIN" ]; then
  for _cand in \
    "/usr/local/bin/node" \
    "/opt/homebrew/bin/node" \
    "/Users/holyli/.workbuddy/binaries/node/versions/22.23.4-6/bin/node" \
    "$(command -v node 2>/dev/null)"; do
    if [ -n "$_cand" ] && [ -x "$_cand" ]; then
      NODE_BIN="$_cand"
      break
    fi
  done
fi
if [ -z "$NODE_BIN" ]; then
  echo "[$(stamp)] ERROR: 找不到 node 可执行文件，无法打包看板" >&2
  exit 1
fi

# ---------- 1. 重新生成本地看板 ----------
echo "[$(stamp)] 重新生成看板: $BOARD"
PY="$PROJ/.venv/bin/python"
if [ ! -x "$PY" ]; then
  PY="python3"
fi
# 2026-12-09 业务域重构：scan_log 已收进 domains/dashboard，路径须同步。
if ! "$PY" -c "import sys; sys.path.insert(0, '$PROJ'); from domains.dashboard import scan_log; print(scan_log.render_board())"; then
  echo "[$(stamp)] ERROR: 本地看板渲染失败" >&2
  exit 1
fi
if [ ! -f "$BOARD" ]; then
  echo "[$(stamp)] ERROR: 看板文件不存在: $BOARD" >&2
  exit 1
fi
echo "[$(stamp)] 本地看板已生成 ($(wc -c < "$BOARD") bytes)"

if [ "$DRY" = "1" ]; then
  echo "[$(stamp)] --dry 模式，跳过上传。"
  exit 0
fi

# ---------- 2. 打包 .aipage ----------
echo "[$(stamp)] 打包 .aipage ..."
PACK_OUT=$("$NODE_BIN" "$SKILL_DIR/aipage_pack.js" --html "$BOARD" --title "$PAGE_TITLE" 2>&1)
PACK_RC=$?
if [ $PACK_RC -ne 0 ]; then
  echo "[$(stamp)] ERROR: aipage_pack 失败 (rc=$PACK_RC): $PACK_OUT" >&2
  exit 1
fi
AIPAGE_PATH=$(echo "$PACK_OUT" | awk -F= '/^AIPAGE_PATH=/{print $2}')
AIPAGE_SIZE=$(echo "$PACK_OUT" | awk -F= '/^AIPAGE_SIZE=/{print $2}')
AIPAGE_MD5=$(echo "$PACK_OUT" | awk -F= '/^AIPAGE_MD5=/{print $2}')
if [ -z "$AIPAGE_PATH" ] || [ -z "$AIPAGE_SIZE" ] || [ -z "$AIPAGE_MD5" ]; then
  echo "[$(stamp)] ERROR: 解析 aipage_pack 输出失败: $PACK_OUT" >&2
  exit 1
fi
echo "[$(stamp)] 打包完成: $AIPAGE_PATH ($AIPAGE_SIZE bytes)"

# ---------- 3. pre_import + PUT 上传 COS ----------
echo "[$(stamp)] 上传 COS ..."
IMPORT_OUT=$("$PY" "$SKILL_DIR/import_file.py" "$AIPAGE_PATH" 2>&1)
IMPORT_RC=$?
if [ $IMPORT_RC -ne 0 ]; then
  echo "[$(stamp)] ERROR: 上传失败 (rc=$IMPORT_RC): $IMPORT_OUT" >&2
  exit 1
fi
FILE_KEY=$(echo "$IMPORT_OUT" | awk -F: '/^FILE_KEY:/{print $2}')
FILE_NAME=$(echo "$IMPORT_OUT" | awk -F: '/^FILE_NAME:/{print $2}')
TASK_ID=$(echo "$IMPORT_OUT" | awk -F: '/^TASK_ID:/{print $2}')
echo "[$(stamp)] 上传完成: file_key=$FILE_KEY task_id=$TASK_ID"

# ---------- 4. 触发导入并轮询（先异步导入拿到 file_id，再 reimport 覆盖） ----------
# 说明：reimport_page 要求「已有 Page + 新制品已上传」。pre_import/import_file
# 已把新制品 PUT 到 COS，file_key 即新制品的唯一标识。这里直接调 reimport_page
# 覆盖已有 page，file_id 与在线链接保持不变。
echo "[$(stamp)] 覆盖已有 page: $PAGE_FILE_ID ..."
REIMPORT_ARGS=$(python3 -c "import json,sys; print(json.dumps({'file_id':'$PAGE_FILE_ID','file_key':'$FILE_KEY','file_name':'$FILE_NAME'}, ensure_ascii=False))")
REIMPORT_OUT=$("$PY" "$SKILL_DIR/tencentdocs.py" tdoc_call tencent-docs aicanvas.reimport_page "$REIMPORT_ARGS" 2>&1)
REIMPORT_RC=$?
if [ $REIMPORT_RC -ne 0 ] || echo "$REIMPORT_OUT" | grep -q '"error"'; then
  echo "[$(stamp)] ERROR: reimport_page 失败 (rc=$REIMPORT_RC): $REIMPORT_OUT" >&2
  exit 1
fi
echo "[$(stamp)] ✅ 看板已刷新到云端: https://docs.qq.com/page/DTWxvRHVYaWxHTFNk"
echo "[$(stamp)] reimport 响应: $(echo "$REIMPORT_OUT" | head -c 300)"
exit 0

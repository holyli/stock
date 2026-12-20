#!/usr/bin/env python3
"""从 cloudflared Quick Tunnel 日志提取最新 URL，回写 SETTINGS_URL 并同步云端看板。

由 launchd com.wave-monitor.config-url-sync 每分钟调用一次；本地 URL 与云端
看板都已同步时不做任何写操作/上传。日志位置和回写目标跟随项目目录，
不依赖调用时的工作目录。

地址选择策略（2026-12-15 用户定）：优先 Quick Tunnel 地址（外网可访问）；
隧道不可用/推送失败时才降级 http://127.0.0.1:8765。降级是临时态——下一轮
隧道恢复后自动切回隧道地址，不是永久锁定本机。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
# launchd 直接跑本脚本时 sys.path[0] 是 tools/，不是项目根；push_cloud_board()
# 里 import domains 会 ModuleNotFoundError。这里显式补上项目根（2026-12-14）。
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
TARGET = PROJECT_DIR / "domains" / "dashboard" / "scan_log.py"
LOG_FILES = (
    PROJECT_DIR / "logs" / "launchd.config-tunnel.err.log",
    PROJECT_DIR / "logs" / "launchd.config-tunnel.out.log",
)

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
LOCAL_URL = "http://127.0.0.1:8765"  # 隧道不可用时的降级地址（仅本机可访问）
SETTINGS_RE = re.compile(r"^(SETTINGS_URL\s*=\s*)(['\"])(.*?)\2", re.MULTILINE)
# 记录上次成功推送到腾讯文档看板的 URL；缺失视为从未推送，需要补推一次。
CLOUD_STATE = PROJECT_DIR / "data" / ".cloud_board_url"
TUNNEL_RESTART_MARK = PROJECT_DIR / "data" / ".tunnel_restart_at"
TUNNEL_LABEL = "com.wave-monitor.config-tunnel"

# token 缓存（2026-12-15）：会话取票据后写缓存，launchd 无票据时读缓存注入环境。
from tools import tdoc_token_cache  # noqa: E402  (需 sys.path 补项目根之后再导入)


def read_settings_url(target: Path | None = None) -> str | None:
    """读取 scan_log.py 当前 SETTINGS_URL；读不到返回 None。"""
    target = TARGET if target is None else target
    try:
        m = SETTINGS_RE.search(Path(target).read_text(encoding="utf-8"))
    except OSError:
        return None
    return m.group(3) if m else None


def tunnel_log_stale(log_files=None) -> bool:
    """最后一次成功注册之后又出现致命错误 → Quick Tunnel 已失效。

    不用 DNS/HTTP 探测：沙箱环境的解析器对正常 trycloudflare 域名也可能解析失败，
    会把健康隧道误判为死亡并反复重启（2026-12-14 实测）。cloudflared 日志里的
    `Unauthorized: Tunnel not found` / `no more connections active and exiting`
    才是可靠证据。
    """
    log_files = LOG_FILES if log_files is None else log_files
    fatal = ("Unauthorized: Tunnel not found",
             "no more connections active and exiting")
    for path in log_files:
        path = Path(path)
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        last_registered = -1
        stale = False
        for i, line in enumerate(lines):
            if "Registered tunnel connection" in line:
                last_registered, stale = i, False
            elif any(f in line for f in fatal) and i > last_registered:
                stale = True
        if stale:
            return True
    return False


def restart_in_cooldown(seconds: int = 180) -> bool:
    """刚重启过就不再重启：给 cloudflared 足够时间打印新 URL。"""
    try:
        ts = float(TUNNEL_RESTART_MARK.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return time.time() - ts < seconds


def restart_tunnel() -> bool:
    """重启 config-tunnel launchd 任务，让 cloudflared 重新申请 Quick Tunnel 域名。

    Quick Tunnel 过期后 cloudflared 进程仍在（KeepAlive 不会重启），日志会反复
    报 `Unauthorized: Tunnel not found` 且不再打印新 URL；只能 kickstart 重建。
    """
    try:
        r = subprocess.run(
            ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{TUNNEL_LABEL}"],
            capture_output=True, text=True, timeout=20, check=False)
        if r.returncode != 0:
            print(f"重启隧道失败（rc={r.returncode}）：{r.stderr.strip()}")
            return False
        TUNNEL_RESTART_MARK.parent.mkdir(parents=True, exist_ok=True)
        TUNNEL_RESTART_MARK.write_text(str(time.time()), encoding="utf-8")
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"重启隧道异常：{exc}")
        return False


def has_session_credential() -> bool:
    """当前环境是否带 WorkBuddy 会话注入的腾讯文档票据（网关/环境变量）。"""
    return bool(os.environ.get("TDOC_OAUTH_ACCESS_TOKEN")
                or os.environ.get("TDOC_ONEID_ACCESS_TOKEN")
                or os.environ.get("CODEBUDDY_MCP_CONFIG"))


def has_tdoc_token() -> bool:
    """是否有可用上传凭证：会话票据，或 Keychain/文件缓存里的稳定 token。

    2026-12-15 起 launchd 也能推送：会话任务把 token 缓存进 Keychain，launchd
    读取后注入 TDOC_OAUTH_ACCESS_TOKEN，push_cloud_board() 的子进程即可鉴权。
    """
    return has_session_credential() or tdoc_token_cache.load_cached() is not None


def token_needs_refresh() -> bool:
    """会话缓存 token 是否真的需要续期（2026-12-15 减少空跑）。

    personal.token 是稳定长期 token（provider 无过期字段、连续调用一致），
    每小时把同一枚 token 覆盖写进 Keychain 毫无意义。只在三种情况续期：
      1. 缓存里没有 token（首次 / 被 --clear 清除）；
      2. 缓存陈旧（超过 tdoc_token_cache.MAX_AGE_SECONDS，默认 7 天）；
      3. 会话当前 token 与缓存 token 不一致（重新登录 / token 轮换）。
    launchd 无会话票据 → 恒 False（它本来就不写缓存，只读缓存推送）。
    """
    if not has_session_credential():
        return False
    cached = tdoc_token_cache.load_cached()
    if not cached:
        return True
    token, written_at, _source = cached
    if tdoc_token_cache.is_stale(written_at):
        return True
    session_token = tdoc_token_cache.fetch_session_token()
    return bool(session_token) and session_token != token


def refresh_token_cache() -> str:
    """会话环境刷新 token 缓存（Keychain 优先）；无会话票据则跳过。

    返回脱敏状态标记：session/ refreshed:<src>/ failed:<src>/ none。
    只在有会话网关时写缓存——避免 launchd 每 60 秒读缓存又原地写回。
    """
    if not has_session_credential():
        return "none"
    ok, source = tdoc_token_cache.refresh_from_session()
    return f"refreshed:{source}" if ok else f"failed:{source}"


def credential_state() -> str:
    """当前实际可用的凭证来源（脱敏），用于日志区分会话票据/缓存票据。"""
    if has_session_credential():
        return "session"
    info = tdoc_token_cache.cache_info()
    if info.get("has_token"):
        return f"cache:{info['source']}{':stale' if info.get('stale') else ''}"
    return "none"


def read_cloud_url(state: Path | None = None) -> str | None:
    """读取上次成功推送到云端的 URL；无状态文件返回 None。"""
    state = CLOUD_STATE if state is None else state
    try:
        return Path(state).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def mark_cloud_url(url: str, state: Path | None = None) -> None:
    """原子写云端同步状态，避免半截内容被下一次定时读到。"""
    state = Path(CLOUD_STATE if state is None else state)
    state.parent.mkdir(parents=True, exist_ok=True)
    tmp = state.with_name(state.name + ".tmp")
    tmp.write_text(url, encoding="utf-8")
    os.replace(tmp, state)


def extract_latest_url(log_files=None) -> str | None:
    """返回日志中最后出现的 trycloudflare URL；找不到返回 None。

    排序键为（文件修改时间，文件内偏移），因此隧道重启后的新 URL 会成为最新值。
    """
    log_files = LOG_FILES if log_files is None else log_files
    found: list[tuple[int, int, str]] = []
    for path in log_files:
        path = Path(path)
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
            mtime = path.stat().st_mtime_ns
        except OSError:
            continue
        for match in URL_RE.finditer(text):
            found.append((mtime, match.start(), match.group(0)))
    return max(found)[2] if found else None


def update_settings_url(url: str, target: Path | None = None) -> bool:
    """把 scan_log.py 的 SETTINGS_URL 改为 url；有变更返回 True，否则 False。

    target 用 None 动态解析 TARGET，避免默认参数早绑定导致测试隔离失效
    （改 sync.TARGET 后函数仍写真实文件，2026-12-15 实测污染生产配置）。
    """
    target = TARGET if target is None else target
    text = Path(target).read_text(encoding="utf-8")
    match = SETTINGS_RE.search(text)
    if not match:
        raise ValueError(f"{target} 中未找到 SETTINGS_URL 赋值")
    if match.group(3) == url:
        return False
    target = Path(target)
    new_text = text[:match.start(3)] + url + text[match.end(3):]
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.replace(tmp, target)
    return True


def push_cloud_board(pusher=None) -> bool:
    """把看板整份重传到腾讯文档；pusher 可注入以便测试。

    复用扫描轮的 push_board()（内部执行 update_board.sh），失败只返回 False，
    不抛异常到主流程——上传失败由下一分钟的定时自动重试。

    launchd 无会话票据时，先从缓存把 token 注入当前进程环境；update_board.sh
    子进程继承后，腾讯文档 skill 在非宿主管理分支会直接用该 token 鉴权。
    """
    if not has_session_credential():
        tdoc_token_cache.inject_cached_token()
    if pusher is None:
        from domains.dashboard.api import push_board as pusher  # noqa: PLC0415
    try:
        return bool(pusher())
    except Exception:  # noqa: BLE001 - 云端上传失败不应中断同步任务
        return False


def is_local_url(url: str | None) -> bool:
    """url 是否为本机降级地址（localhost / 127.0.0.1）。"""
    if not url:
        return False
    return url.startswith(("http://127.0.0.1", "http://localhost",
                           "https://127.0.0.1", "https://localhost"))


def choose_target_url(log_files=None) -> tuple[str, str]:
    """决定本次 SETTINGS_URL 目标：优先健康 Quick Tunnel，不可用则降级本机。

    返回 (url, 原因)。判定顺序：
      1. 日志无隧道 URL → 降级本机（隧道尚未分配域名）；
      2. 日志证明隧道已失效 → 降级本机（同时由调用方尝试重启）；
      3. 否则用最新 Quick Tunnel URL（外网可访问，正常态）。
    降级是临时态：下一轮隧道恢复健康，这里会重新返回隧道 URL，自动切回。
    """
    url = extract_latest_url(log_files)
    if not url:
        return LOCAL_URL, "未找到 trycloudflare URL，降级本机"
    if tunnel_log_stale(log_files):
        return LOCAL_URL, "Quick Tunnel 已失效，降级本机"
    return url, "Quick Tunnel 健康"


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    current = read_settings_url()

    # Quick Tunnel 失效判定：这是"不能跳过"的硬条件——隧道死了必须自愈+降级，
    # 即便 URL/云端/token 都没变也不能 early-exit，否则外网按钮会卡在失效地址。
    stale = tunnel_log_stale()
    healing = stale and not restart_in_cooldown()
    if healing:
        print("当前 Quick Tunnel 已失效（日志证据），重启隧道申请新域名…")
        if restart_tunnel():
            print("隧道已重启；本轮降级本机地址，下一轮切回新域名")

    target, reason = choose_target_url()

    # token 续期判定：仅缓存缺失/陈旧/轮换时才真正写 Keychain。
    # 会话任务不再每小时覆盖同一枚稳定 token（2026-12-15 减少空跑）；
    # launchd 无会话票据 → False，不写缓存。
    need_token = token_needs_refresh()
    cloud_need_push = read_cloud_url() != target
    url_changed = target != current

    # ── 精准空跑消除 ──────────────────────────────────────────────────
    # 四项全"无需动作"才跳过：隧道健康、URL 未变、云端已同步、token 无需续期。
    # 任一有变化走下方完整流程。dry-run 永远走完整流程以便看到模拟结果。
    # 这样会话任务（每小时）与 launchd（每分钟）在稳定态都是一次轻量判定即退出，
    # 不再无脑覆盖 Keychain、不再重复提取 URL。
    if (not dry_run and not stale and not url_changed
            and not cloud_need_push and not need_token):
        print(f"SETTINGS_URL = {target}（{reason}；"
              f"URL/云端/token/隧道均无变化，跳过本轮；"
              f"票据={credential_state()}）")
        return 0

    if dry_run:
        print(f"[dry-run] 将设置 SETTINGS_URL = {target}（{reason}）")
        print(f"[dry-run] 云端已同步 URL = {read_cloud_url()}")
        return 0

    # 只有判定需要时才刷新缓存，输出才有 refreshed:<src> 标记。
    token_state = refresh_token_cache() if need_token else "none"

    local_changed = update_settings_url(target)
    # 本地刚变更，或云端状态落后于目标 URL（含上传失败后的下轮重试）→ 重传看板。
    cloud_stale = cloud_need_push

    # 云端推送分流：会话票据 或 Keychain/文件缓存 token 任一存在即可推送。
    # 两者都没有才跳过，只做本地回写+隧道自愈（理论上缓存由会话任务维持，很少触发）。
    if not has_tdoc_token():
        print(f"SETTINGS_URL = {target}（{reason}；本地{'已更新' if local_changed else '无需变更'}；"
              f"无票据且无缓存，跳过云端推送；待推送={'是' if cloud_stale else '否'}）")
        return 0

    pushed = False
    if local_changed or cloud_stale:
        pushed = push_cloud_board()
        if pushed:
            mark_cloud_url(target)
        # 隧道地址推送到云端失败 → 降级本机重试一次，保证看板按钮至少能用。
        # 本机地址推送失败则保持原样，下轮由定时任务重试。
        elif not is_local_url(target):
            fallback = LOCAL_URL
            print(f"{reason}，但云端推送失败；降级 {fallback} 重试")
            if update_settings_url(fallback) or read_cloud_url() != fallback:
                if push_cloud_board():
                    mark_cloud_url(fallback)
                    pushed, target = True, fallback

    print(f"SETTINGS_URL = {target}（{reason}；本地{'已更新' if local_changed else '无需变更'}；"
          f"云端{'已刷新' if pushed else ('无需刷新' if not cloud_stale else '刷新失败，下轮重试')}；"
          f"票据={credential_state()}；刷新={token_state}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

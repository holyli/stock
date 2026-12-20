"""收盘市场总结看板块：读最新快照，渲染成「每指数一行」的 HTML 展示块。

纯展示、无判定；读不到快照返回空串，看板不崩。
"""
from __future__ import annotations

from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]
SNAPSHOT_DIR = PROJECT_DIR / "data" / "market_trend"
LATEST = SNAPSHOT_DIR / "latest.json"


def _load() -> dict | None:
    import json
    try:
        return json.loads(LATEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_day(day: str) -> dict | None:
    """读指定交易日的快照（YYYY-MM-DD.json）；不存在或无效返回 None。"""
    import json
    if not day:
        return None
    try:
        return json.loads((SNAPSHOT_DIR / f"{day}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def day_line(day: str) -> str:
    """某交易日详情块内嵌的「收盘市场总结」精简行。

    读当天快照（非 latest，历史每天各自保留不被覆盖）。
    无快照 / 全「计算失败」降级 → 返回空串，该日不显示。
    """
    data = load_day(day)
    if not data or not data.get("indices"):
        return ""
    idx = data["indices"]
    # 全计算失败/数据不足（如周日降级快照）不显示
    if all((not r.get("close") or r.get("mid") in ("计算失败", "数据不足"))
           for r in idx):
        return ""
    env = _esc(data.get("environment", "NA"))
    consistency = _esc(data.get("consistency", "NA"))
    as_of = _esc(data.get("as_of", day))
    parts = []
    for r in idx:
        mid = r.get("mid", "NA")
        if mid in ("计算失败", "数据不足") or not r.get("close"):
            continue
        parts.append(f'{_esc(r.get("name", r.get("code")))} '
                     f'{_dir_tag(mid, r.get("phase", ""))} '
                     f'{_short_dir_tag(r.get("short_env", "NA"))}')
    if not parts:
        return ""
    return ('<div class="mt-line"><span class="mt-cap">收盘市场总结</span>'
            f'<span class="mt-env">环境 <b>{env}</b> · {consistency}</span>'
            '<span class="mt-idx">' + ' ｜ '.join(parts) + '</span>'
            f'<span class="mt-date">截止 {as_of}</span></div>')


DAY_STYLE = """
.mt-line{padding:8px 16px;background:#fbfcfe;border-bottom:1px solid #f2f3f5;
  font-size:12.5px;line-height:1.9;display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline}
.mt-line .mt-cap{font-weight:600;color:#374151}
.mt-line .mt-env b{color:#1a1d21}
.mt-line .mt-idx{color:#4b5563}
.mt-line .mt-idx .tag{margin-right:2px;font-size:11.5px;padding:0 7px}
.mt-line .mt-date{margin-left:auto;color:#a3a9b3;font-size:11.5px}
"""


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _zone(z: dict | None) -> str:
    if not z:
        return '<span class="dim">—</span>'
    return f'{z["lower"]:.0f}~{z["upper"]:.0f}'


def _dir_tag(mid: str, phase: str) -> str:
    cls = {"中期多头": "up", "中期空头": "down"}.get(mid, "flat")
    return f'<span class="tag {cls}">{_esc(mid)}</span> <span class="dim">{_esc(phase)}</span>'


def _short_dir_tag(env: str) -> str:
    """短线方向（方案 14.1 独立列）：强势/偏强=红，弱势=绿，震荡/NA=灰（A股习惯）。"""
    env = env or "NA"
    if "强势" in env or "偏强" in env:
        cls = "up"
    elif "弱势" in env:
        cls = "down"
    else:
        cls = "flat"
    return f'<span class="tag {cls}">{_esc(env)}</span>'


def board_block() -> str:
    """返回看板「收盘市场总结」HTML 块；无数据返回空串。"""
    data = _load()
    if not data or not data.get("indices"):
        return ""

    rows = []
    for r in data["indices"]:
        pct = r.get("pct_chg")
        if pct is None:
            pct_txt = '<span class="dim">—</span>'
        else:
            cls = "up" if pct > 0 else ("down" if pct < 0 else "flat")
            pct_txt = f'<b class="{cls}">{pct:+.2f}%</b>'
        close = r.get("close")
        close_txt = f'{close:,.2f}' if close is not None else '<span class="dim">—</span>'
        score = r.get("short_score")
        score_txt = f'{score}/10' if score is not None else '<span class="dim">NA</span>'
        note = r.get("short_note") or ""
        note_html = (f'<span class="ptag">宽度N/A</span>' if r.get("breadth_flag") == "N/A"
                     else "")
        rows.append(
            '<tr>'
            f'<td class="nm">{_esc(r.get("name", r.get("code")))}</td>'
            f'<td class="num">{close_txt}</td>'
            f'<td class="num">{pct_txt}</td>'
            f'<td>{_dir_tag(r.get("mid", "NA"), r.get("phase", ""))}</td>'
            f'<td>{_short_dir_tag(r.get("short_env", "NA"))}</td>'
            f'<td class="num">{score_txt}{note_html}</td>'
            f'<td class="num">{_zone(r.get("pressure"))}</td>'
            f'<td class="num">{_zone(r.get("support"))}</td>'
            f'</tr>')

    env = _esc(data.get("environment", "NA"))
    consistency = _esc(data.get("consistency", "NA"))
    a_style = _esc(data.get("a_style", "NA"))
    hk_style = _esc(data.get("hk_style", "NA"))
    as_of = _esc(data.get("as_of", ""))
    breadth = data.get("breadth") or {}
    up_ratio = breadth.get("up_ratio")
    breadth_txt = (f'上涨占比 {up_ratio*100:.0f}%' if up_ratio is not None
                   else '宽度 N/A')
    foot = (f'综合环境 <b>{env}</b> · 一致性 {consistency} · '
            f'A股风格 {a_style} · 港股风格 {hk_style} · {breadth_txt} · 数据截止 {as_of}')

    return (
        '<div class="card trend">'
        '<h2>收盘市场总结 · 四大指数纯技术观察（收盘确认 / 不复权）</h2>'
        '<div style="overflow-x:auto">'
        '<table class="trend-tbl"><thead><tr>'
        '<th>指数</th><th class="num">收盘</th><th class="num">涨跌</th>'
        '<th>中线方向 · 阶段</th><th>短线方向</th><th class="num">短线数</th>'
        '<th class="num">核心压力区</th><th class="num">核心支撑区</th>'
        '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>'
        f'<div class="trend-foot">{foot}</div>'
        '</div>')


STYLE = """
.trend-tbl td.num,.trend-tbl th.num{text-align:right;font-variant-numeric:tabular-nums}
.trend-foot{padding:9px 16px;border-top:1px solid #f2f3f5;font-size:12.5px;color:#6b7280}
.trend-foot b{color:#1a1d21}
"""

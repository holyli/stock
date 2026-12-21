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


# 每指数一行的表头（方案 14.1：中线方向 + 短线方向并列；短线数与其分档重复，已去除）
_THEAD = (
    '<tr><th>指数</th><th class="num">收盘</th><th class="num">涨跌</th>'
    '<th>中线方向 · 阶段</th><th>短线方向</th>'
    '<th class="num">核心压力</th><th class="num">核心支撑</th></tr>')


def day_line(day: str) -> str:
    """某交易日详情块内嵌的「收盘市场总结」表：四指数各一行（中线+短线方向）。

    读当天快照（非 latest，历史每天各自保留不被覆盖）；渲染与 board_block 同构。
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
    rows = _rows_html(data)
    if not rows:
        return ""
    env = _esc(data.get("environment", "NA"))
    consistency = _esc(data.get("consistency", "NA"))
    as_of = _esc(data.get("as_of", day))
    cap = (f'收盘市场总结 · 环境 <b>{env}</b> · {consistency} · 截止 {as_of}')
    return ('<div class="mt-block">'
            f'<div class="mt-cap">{cap}</div>'
            '<div style="overflow-x:auto">'
            f'<table class="trend-tbl"><thead>{_THEAD}</thead>'
            f'<tbody>{rows}</tbody></table></div></div>')


DAY_STYLE = """
.mt-block{margin:10px 16px;padding:8px 10px;background:#fbfcfe;border:1px solid #eef1f5;border-radius:8px}
.mt-block .mt-cap{font-size:12.5px;color:#4b5563;font-weight:600;margin-bottom:5px}
.mt-block .mt-cap b{color:#1a1d21}
/* 每格一行：紧凑内边距 + 不折行；列宽按内容自适应，窄屏由外层 overflow-x:auto 横向滚动兜底 */
.mt-block .trend-tbl{font-size:12px;background:transparent;width:max-content;min-width:100%;table-layout:auto}
.mt-block .trend-tbl th,.mt-block .trend-tbl td{padding:5px 8px;background:transparent;white-space:nowrap}
"""


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _zone(z: dict | None) -> str:
    """显示一个代表点位（共振价/区间中值）+ 现价到该点的距离百分比。

    新快照：point 由引擎算好、distance_pct 由 runner 算好；旧快照缺字段时
    用区间中值与 close 现场兜底，保证历史快照也能正常渲染。
    """
    if not z:
        return '<span class="dim">—</span>'
    point = z.get("point")
    if point is None:
        lo, up = z.get("lower"), z.get("upper")
        if lo is None or up is None:
            return '<span class="dim">—</span>'
        point = (lo + up) / 2
    head = f'{point:,.0f}'
    strength = z.get("strength") or "一般"   # 旧快照缺强度字段兜底
    dist = z.get("distance_pct")
    if dist is None:
        close = z.get("_close")
        if close:
            try:
                dist = round(abs(point - float(close)) / float(close) * 100, 2)
            except (TypeError, ValueError, ZeroDivisionError):
                dist = None
    if dist is None:
        return f'{head} （{strength}）'
    return f'{head} （{strength}， 距离: {dist:.2f}%）'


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


def _rows_html(data: dict) -> str:
    """每指数一行（7 列：指数/收盘/涨跌/中线方向·阶段/短线方向/压力/支撑）。

    短线数（S1~S10 条件计数）与短线方向是同一数值的两种呈现，按用户要求去除，
    只保留更易读的短线方向分档；港股宽度不可得时在短线方向列加「宽度N/A」标注。
    """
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
        short_html = _short_dir_tag(r.get("short_env", "NA"))
        if r.get("breadth_flag") == "N/A":
            short_html += '<span class="ptag">宽度N/A</span>'

        def _z(z):
            # 旧快照无 distance_pct 时把 close 带进去现场兜底
            if z and z.get("distance_pct") is None and close:
                z = {**z, "_close": close}
            return _zone(z)

        rows.append(
            '<tr>'
            f'<td class="nm">{_esc(r.get("name", r.get("code")))}</td>'
            f'<td class="num">{close_txt}</td>'
            f'<td class="num">{pct_txt}</td>'
            f'<td>{_dir_tag(r.get("mid", "NA"), r.get("phase", ""))}</td>'
            f'<td>{short_html}</td>'
            f'<td class="num">{_z(r.get("pressure"))}</td>'
            f'<td class="num">{_z(r.get("support"))}</td>'
            f'</tr>')
    return "".join(rows)


def board_block() -> str:
    """返回看板「收盘市场总结」HTML 块；无数据返回空串。"""
    data = _load()
    if not data or not data.get("indices"):
        return ""

    rows = _rows_html(data)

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
        f'<table class="trend-tbl"><thead>{_THEAD}</thead>'
        f'<tbody>{rows}</tbody></table></div>'
        f'<div class="trend-foot">{foot}</div>'
        '</div>')


STYLE = """
.trend-tbl td,.trend-tbl th{padding:5px 8px;white-space:nowrap}
.trend-tbl td.num,.trend-tbl th.num{text-align:right;font-variant-numeric:tabular-nums}
.trend-foot{padding:9px 16px;border-top:1px solid #f2f3f5;font-size:12.5px;color:#6b7280}
.trend-foot b{color:#1a1d21}
"""

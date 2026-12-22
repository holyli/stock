"""收盘市场总结三个 Tab 的渲染（纯 CSS 切换，静态 HTML / 腾讯文档均可用）。

Tab1 大盘指数：直接复用 market_trend.tab1_html，内容逐字不变；
Tab2 六大主题 / Tab3 最强行业 Top6：读 industry_trend 当日快照，按方案维度展示。
"""
from __future__ import annotations

import json
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]
SNAPSHOT_DIR = PROJECT_DIR / "data" / "industry_trend"
LATEST = SNAPSHOT_DIR / "latest.json"


def load_day(day: str) -> dict | None:
    if not day:
        return None
    try:
        return json.loads((SNAPSHOT_DIR / f"{day}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _pct(v, signed: bool = True) -> str:
    if v is None:
        return '<span class="dim">—</span>'
    cls = "up" if v > 0 else ("down" if v < 0 else "flat")
    return f'<b class="{cls}">{v:+.2f}%</b>' if signed else f'<b class="{cls}">{v:.2f}%</b>'


def _num(v, digits: int = 2) -> str:
    if v is None:
        return '<span class="dim">—</span>'
    return f'{v:,.{digits}f}'


def _status_tag(s: str) -> str:
    cls = {"强势确认": "up", "转强观察": "up", "震荡": "flat",
           "弱势反弹": "down", "走弱确认": "down"}.get(s, "flat")
    return f'<span class="tag {cls}">{_esc(s or "数据不足")}</span>'


def _score(v) -> str:
    if v is None:
        return '<span class="dim">—</span>'
    return f'<b>{v:.0f}</b>'


def _money_sign(v) -> str:
    if v is None:
        return '<span class="dim">—</span>'
    if v > 0:
        return '<span class="up">净流入</span>'
    if v < 0:
        return '<span class="down">净流出</span>'
    return '<span class="dim">持平</span>'


_THEAD_THEMES = (
    '<tr><th>主题</th><th class="num">收盘</th><th class="num">当日涨跌</th>'
    '<th class="num">5/20日超额</th><th>RS状态</th><th>MA20/60</th>'
    '<th class="num">成交额比</th><th class="num">上涨占比</th>'
    '<th>5日资金</th><th class="num">强弱分</th><th>状态</th></tr>')

_THEAD_TOP = (
    '<tr><th class="num">#</th><th>行业</th><th class="num">当日涨跌</th>'
    '<th class="num">强弱分</th><th class="num">相对</th><th class="num">趋势</th>'
    '<th class="num">量能</th><th class="num">广度</th><th class="num">资金</th>'
    '<th>状态</th><th class="num">20日超额</th><th class="num">上涨占比</th></tr>')


def _theme_rows(data: dict) -> str:
    out = []
    for r in data.get("themes") or []:
        ex5, ex20 = r.get("excess_5d"), r.get("excess_20d")
        ex_txt = (f'{ex5:+.1f}% / {ex20:+.1f}%' if ex5 is not None and ex20 is not None
                  else '<span class="dim">—</span>')
        adv = r.get("advance_ratio")
        adv_txt = f'{adv*100:.0f}%' if adv is not None else '<span class="dim">—</span>'
        out.append(
            '<tr>'
            f'<td class="nm">{_esc(r.get("name", r.get("code")))}</td>'
            f'<td class="num">{_num(r.get("close"))}</td>'
            f'<td class="num">{_pct(r.get("pct_chg"))}</td>'
            f'<td class="num">{ex_txt}</td>'
            f'<td>{_esc(r.get("rs_status", "—"))}</td>'
            f'<td>{_esc(r.get("ma_status", "—"))}</td>'
            f'<td class="num">{_num(r.get("amount_ratio_5d"))}</td>'
            f'<td class="num">{adv_txt}</td>'
            f'<td>{_money_sign(r.get("main_net_5d"))}</td>'
            f'<td class="num">{_score(r.get("strength_score"))}</td>'
            f'<td>{_status_tag(r.get("status", ""))}</td>'
            '</tr>')
    return "".join(out)


def _top_rows(data: dict) -> str:
    out = []
    for r in data.get("top_industries") or []:
        adv = r.get("advance_ratio")
        adv_txt = f'{adv*100:.0f}%' if adv is not None else '<span class="dim">—</span>'
        out.append(
            '<tr>'
            f'<td class="num">{r.get("rank", "")}</td>'
            f'<td class="nm">{_esc(r.get("name", r.get("code")))}</td>'
            f'<td class="num">{_pct(r.get("pct_chg"))}</td>'
            f'<td class="num">{_score(r.get("strength_score"))}</td>'
            f'<td class="num">{_score(r.get("relative_score"))}</td>'
            f'<td class="num">{_score(r.get("trend_score"))}</td>'
            f'<td class="num">{_score(r.get("volume_score"))}</td>'
            f'<td class="num">{_score(r.get("breadth_score"))}</td>'
            f'<td class="num">{_score(r.get("capital_score"))}</td>'
            f'<td>{_status_tag(r.get("status", ""))}</td>'
            f'<td class="num">{_pct(r.get("excess_20d"))}</td>'
            f'<td class="num">{adv_txt}</td>'
            '</tr>')
    return "".join(out)


def tabs_html(day: str, tab1: str = "") -> str:
    """某交易日的「收盘市场总结」三 Tab 容器；tab1 内容由调用方传入。"""
    data = load_day(day) or {}
    t2 = _theme_rows(data)
    t3 = _top_rows(data)
    as_of = _esc(data.get("as_of", day))
    if not tab1 and not t2 and not t3:
        return ""
    # 历史日期尚无行业快照时，只显示大盘 tab，避免出现两个空 tab
    if not t2 and not t3:
        return tab1
    uid = _esc(day)
    return (
        f'<div class="mt-tabs" data-day="{uid}">'
        f'<input class="mt-radio" type="radio" name="mttab_{uid}" id="mtt1_{uid}" checked>'
        f'<input class="mt-radio" type="radio" name="mttab_{uid}" id="mtt2_{uid}">'
        f'<input class="mt-radio" type="radio" name="mttab_{uid}" id="mtt3_{uid}">'
        '<div class="mt-nav">'
        f'<label for="mtt1_{uid}">大盘指数</label>'
        f'<label for="mtt2_{uid}">六大主题</label>'
        f'<label for="mtt3_{uid}">最强行业 Top6</label>'
        f'<span class="mt-asof">截止 {as_of}</span>'
        '</div>'
        '<div class="mt-body">'
        f'<div class="mt-pane">{tab1 or ""}</div>'
        f'<div class="mt-pane"><div style="overflow-x:auto">'
        f'<table class="trend-tbl"><thead>{_THEAD_THEMES}</thead>'
        f'<tbody>{t2}</tbody></table></div></div>'
        f'<div class="mt-pane"><div style="overflow-x:auto">'
        f'<table class="trend-tbl"><thead>{_THEAD_TOP}</thead>'
        f'<tbody>{t3}</tbody></table></div></div>'
        '</div></div>')


DAY_STYLE = """
.mt-tabs{margin:10px 16px;padding:8px 10px;background:#fbfcfe;border:1px solid #eef1f5;border-radius:8px}
.mt-tabs .mt-radio{display:none}
.mt-tabs .mt-nav{display:flex;align-items:center;gap:6px;border-bottom:1px solid #e5e7eb;padding-bottom:6px;margin-bottom:6px;flex-wrap:wrap}
.mt-tabs .mt-nav label{font-size:12.5px;font-weight:600;color:#6b7280;padding:3px 10px;border-radius:6px;cursor:pointer;user-select:none;background:transparent}
.mt-tabs .mt-nav label:hover{color:#1a1d21;background:#eef2f7}
.mt-tabs .mt-asof{margin-left:auto;font-size:11.5px;color:#9ca3af}
.mt-tabs .mt-pane{display:none}
.mt-tabs .mt-body .mt-cap{font-size:12.5px;color:#4b5563;font-weight:600;margin-bottom:5px}
.mt-tabs .mt-body .mt-cap b{color:#1a1d21}
.mt-tabs .mt-radio:nth-of-type(1):checked~.mt-nav label:nth-child(1),
.mt-tabs .mt-radio:nth-of-type(2):checked~.mt-nav label:nth-child(2),
.mt-tabs .mt-radio:nth-of-type(3):checked~.mt-nav label:nth-child(3){color:#1a1d21;background:#e5edfb;box-shadow:inset 0 -2px 0 #3b6fd4}
.mt-tabs .mt-radio:nth-of-type(1):checked~.mt-body .mt-pane:nth-child(1),
.mt-tabs .mt-radio:nth-of-type(2):checked~.mt-body .mt-pane:nth-child(2),
.mt-tabs .mt-radio:nth-of-type(3):checked~.mt-body .mt-pane:nth-child(3){display:block}
.mt-tabs .trend-tbl{font-size:12px;background:transparent;width:max-content;min-width:100%;table-layout:auto}
.mt-tabs .trend-tbl th,.mt-tabs .trend-tbl td{padding:5px 8px;background:transparent;white-space:nowrap}
.mt-tabs .mt-block{margin:0;padding:0;background:transparent;border:0}
"""

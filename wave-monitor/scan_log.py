"""扫描留档与汇总看板。

每次 main.py 扫描结束追加一条 JSONL 到 logs/scan_history.jsonl，并重新渲染
output/扫描看板.html。看板按日期分组、**逐轮记录**：每轮一行，显示该轮的
买卖点与「无信号 / 数据滞后 / 限频跳过」的数量分布。日期与日内轮次均按时间倒序，
最新一轮排在最上面。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from utils import sh_now, trading_day_status

PROJECT_DIR = Path(__file__).resolve().parent
HISTORY = PROJECT_DIR / "logs" / "scan_history.jsonl"
BOARD = PROJECT_DIR / "output" / "扫描看板.html"
KEEP_DAYS = 7          # 看板只展示最近 7 天有数据的记录
MAX_LINES = 800        # JSONL 超过这个行数时截断重写，避免无限增长

WEEKDAY = ["一", "二", "三", "四", "五", "六", "日"]


def record_run(items: list[dict], pushed: int, failures: list[str],
               period_filter: str | None = None, started: datetime | None = None,
               fills: list[dict] | None = None) -> None:
    """追加一条运行记录并刷新看板。任何异常都不应影响主流程。"""
    try:
        now = sh_now()
        st = trading_day_status(now)
        rec = {
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": st["date"],
            "time": now.strftime("%H:%M"),
            "cn": st["cn"],
            "hk": st["hk"],
            "scope": period_filter or "全部周期",
            "pushed": pushed,
            "failed": len(failures),
            "failures": failures[:10],
            "items": items,
            "fills": fills or [],   # 本轮模拟盘成交（买入/卖出）
        }
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _trim()
        render_board()
    except Exception:  # noqa: BLE001 - 留档失败不影响推送
        pass


def _trim() -> None:
    try:
        lines = HISTORY.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_LINES:
            HISTORY.write_text("\n".join(lines[-MAX_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def _load() -> list[dict]:
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _weekday(date_str: str) -> str:
    try:
        return "周" + WEEKDAY[datetime.strptime(date_str, "%Y-%m-%d").weekday()]
    except (ValueError, IndexError):
        return ""


def _counts(items: list[dict]) -> dict:
    """单轮的状态计数：命中的不参与统计，四类之和等于标的数。"""
    lim = stale = flat = fail = 0
    for i in items:
        if i.get("signal"):
            continue
        st = str(i.get("status", ""))
        if st == "限频跳过":
            lim += 1
        elif st.startswith("失败"):
            fail += 1
        elif st.startswith("跳过"):
            stale += 1
        elif st == "无信号":
            flat += 1
    return {"lim": lim, "stale": stale, "flat": flat, "fail": fail, "total": len(items)}


def _run_row(r: dict) -> str:
    items = r.get("items") or []
    c = _counts(items)
    hits = [i for i in items if i.get("signal")]

    if hits:
        tags = []
        for h in hits:
            cls = "buy" if h["signal"] == "BUY" else "sell"
            txt = "B 买" if h["signal"] == "BUY" else "S 卖"
            name = h.get("name") or h.get("code", "")
            period = "·日线" if h.get("period") == "daily" else ""
            close = h.get("close")
            price = f" {float(close):.2f}" if isinstance(close, (int, float)) else ""
            tags.append(f'<span class="tag {cls}">{_esc(name)}{period} {txt}{price}</span>')
        sig_html = "".join(tags)
    else:
        sig_html = '<span class="dash">—</span>'

    parts = []
    if c["flat"]:
        parts.append(f'{c["flat"]} 无信号')
    if c["stale"]:
        parts.append(f'<span class="dim">{c["stale"]} 数据滞后</span>')
    if c["fail"]:
        parts.append(f'<b class="fail">{c["fail"]} 取数失败</b>')
    if c["lim"]:
        parts.append(f'<b class="lim">{c["lim"]} 限频跳过</b>')
    summary = (f'{c["total"]} 只 · ' + " · ".join(parts)) if parts else f'{c["total"]} 只'

    clock = str(r.get("ts", ""))[11:19] or r.get("time", "")
    fills = r.get("fills") or []
    if fills:
        ftags = []
        for f in fills:
            is_buy = str(f.get("side")) == "BUY"
            cls = "buy" if is_buy else "sell"
            act = "买" if is_buy else "卖"
            name = f.get("name") or f.get("symbol", "")
            qty = f.get("qty") or 0
            price = float(f.get("price") or 0)
            pos_qty = int(f.get("pos_qty") or 0)
            cost = float(f.get("cost") or 0)
            # 只展示：成交价 / 数量 / 成交后持仓 / 平均持仓成本
            tail = ("已清仓" if pos_qty <= 0
                    else f'持 {pos_qty} 成本 {cost:.2f}')
            ftags.append(
                f'<span class="fill {cls}">{_esc(name)} {act} '
                f'{qty}股 @{price:.2f}｜{tail}</span>')
        fill_html = "".join(ftags)
    else:
        fill_html = '<span class="dash">—</span>'

    return (f'<tr><td class="t">{_esc(clock)}</td>'
            f'<td class="sig">{sig_html}</td>'
            f'<td class="fillcell">{fill_html}</td>'
            f'<td class="sm">{summary}</td></tr>')


def _trade_data():
    """取模拟盘摘要；未启用或失败返回 None。"""
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        if not (cfg.get("trade") or {}).get("enabled"):
            return None
        from paper_report import summary
        return summary()
    except Exception:  # noqa: BLE001 - 看板不能因为模拟盘数据缺失而崩
        return None


def _positions_block(d) -> str:
    """持仓盈亏明细表。"""
    if not d:
        return ""
    rows = d.get("positions") or []
    if not rows:
        return ('<div class="card"><h2>当前持仓</h2>'
                '<p class="empty">空仓中</p></div>')
    body = []
    for p in rows:
        pnl_cls = "up" if p["pnl"] > 0 else ("down" if p["pnl"] < 0 else "flat")
        body.append(
            f'<tr><td class="nm">{_esc(p["name"])}<span class="code">{_esc(p["symbol"])}</span></td>'
            f'<td class="num">{p["qty"]}</td>'
            f'<td class="num">{p["cost"]:.2f}</td>'
            f'<td class="num">{p["price"]:.2f}</td>'
            f'<td class="num">{p["value"]:,.2f}</td>'
            f'<td class="num {pnl_cls}">{p["pnl"]:+,.2f}</td>'
            f'<td class="num {pnl_cls}">{p["pnl_pct"]:+.2f}%</td></tr>')
    return ('<div class="card"><h2>持仓盈亏明细（' + str(len(rows)) + ' 只）</h2>'
            '<table><thead><tr><th>标的</th><th style="text-align:right">数量</th>'
            '<th style="text-align:right">成本价</th><th style="text-align:right">现价</th>'
            '<th style="text-align:right">市值</th><th style="text-align:right">盈亏额</th>'
            '<th style="text-align:right">盈亏%</th></tr></thead><tbody>'
            + "".join(body) + '</tbody></table></div>')


def _trade_bar(d) -> str:
    """顶部模拟盘概览条：投入/市值/盈亏/仓位/区间收益。"""
    if not d:
        return ""

    def cls(v):
        return "up" if v > 0 else ("down" if v < 0 else "flat")

    pnl_cls = cls(d["pnl"])
    pct = d.get("pnl_pct")
    pnl_txt = f'{d["pnl"]:+,.2f}（{pct:+.2f}%）' if pct is not None else f'{d["pnl"]:+,.2f}' 
    items = [
        ("总投入", f'{d["invested"]:,.2f}', ""),
        ("持仓市值", f'{d["market_value"]:,.2f}', ""),
        ("总盈亏", pnl_txt, pnl_cls),
        ("仓位", f'{d["position_ratio"]:.2f}%', ""),
    ]
    for p in d["periods"]:
        v = p["value"]
        if v is None:
            items.append((p["label"], "数据不足", "dim"))
        else:
            items.append((p["label"], f"{v:+.2f}%", cls(v)))

    cells = "".join(
        f'<div><span>{_esc(k)}</span><b class="{c}">{_esc(v)}</b></div>'
        for k, v, c in items)
    return f'<div class="trade-bar">{cells}</div>'


def render_board() -> Path:
    recs = _load()
    dates = sorted({r.get("date", "") for r in recs})[-KEEP_DAYS:]
    recs = [r for r in recs if r.get("date") in dates]

    by_date: dict[str, list[dict]] = {}
    for r in recs:
        by_date.setdefault(r.get("date", ""), []).append(r)

    total_hits = sum(1 for r in recs for i in (r.get("items") or []) if i.get("signal"))
    trade_data = _trade_data()
    trade_bar = _trade_bar(trade_data)
    positions_block = _positions_block(trade_data)

    blocks = []
    for d in sorted(by_date, reverse=True):
        # 跳过没有扫描项的轮次（手工 --symbol 调试会产生 items 为空的记录）
        runs = sorted([r for r in by_date[d] if r.get("items")],
                      key=lambda x: x.get("ts", ""), reverse=True)
        if not runs:
            continue
        hits_day = sum(1 for r in runs for i in (r.get("items") or []) if i.get("signal"))
        lim_runs = sum(1 for r in runs if _counts(r.get("items") or [])["lim"] > 0)

        meta = []
        if hits_day:
            meta.append(f"命中 {hits_day} 条")
        if lim_runs:
            meta.append(f'<span class="warn">{lim_runs} 轮受限频影响</span>')
        head = (f'<div class="day-head"><b>{_esc(d[5:])}</b>'
                f'<span>{_esc(_weekday(d))}</span>'
                f'<span class="runs">{len(runs)} 轮</span>'
                f'<span class="meta">{" · ".join(meta)}</span></div>')

        table = ('<table><thead><tr><th>时间</th><th>买卖点</th><th>模拟成交</th>'
                 '<th>本轮情况</th></tr></thead>'
                 '<tbody>' + "".join(_run_row(r) for r in runs) + '</tbody></table>')
        blocks.append(f'<section class="day">{head}{table}</section>')

    if not blocks:
        blocks = ['<p class="none" style="margin-top:20px">还没有扫描记录。'
                  '跑一次 <code>python main.py</code> 就会出现在这里。</p>']

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="120">
<title>波段扫描看板</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--ink:#1a1d21;--dim:#8a9099;--line:#e8eaee;--red:#d92b2b;--grn:#12855a}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:880px;margin:0 auto;padding:30px 20px 60px}}
h1{{font-size:22px;margin:0 0 4px}}
.sub{{color:var(--dim);font-size:12.5px;margin-bottom:20px}}
.day{{background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:14px;overflow:hidden}}
.day-head{{display:flex;align-items:baseline;gap:8px;padding:12px 16px;border-bottom:1px solid #f2f3f5;flex-wrap:wrap}}
.day-head b{{font-size:16px;letter-spacing:.5px}}
.day-head span{{font-size:12px;color:var(--dim)}}
.day-head .runs{{background:#f2f4f7;border-radius:20px;padding:1px 8px}}
.day-head .meta{{margin-left:auto;font-size:12px;color:#6b7280}}
.day-head .warn{{color:#c2410c}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
th{{text-align:left;padding:7px 16px;font-size:11.5px;color:var(--dim);font-weight:500;background:#fbfbfc;white-space:nowrap}}
th:nth-child(3){{text-align:right}}
td{{padding:9px 16px;border-top:1px solid #f4f5f7;vertical-align:top}}
td.t{{color:#6b7280;font-variant-numeric:tabular-nums;width:62px;white-space:nowrap}}
td.sig{{line-height:1.9}}
td.sm{{text-align:right;color:#6b7280;font-size:12.5px;white-space:nowrap}}
.tag{{display:inline-block;padding:1px 9px;border-radius:20px;font-size:12.5px;font-weight:600;margin-right:6px}}
.tag.buy{{background:#fdecec;color:var(--red)}}
.tag.sell{{background:#e9f6f0;color:var(--grn)}}
.dash{{color:#c7ccd3}}
.lim{{color:#c2410c}}
.fail{{color:#b91c1c}}
.dim{{color:#a3a9b3}}
.trade-bar{{display:flex;flex-wrap:wrap;gap:6px 22px;background:var(--card);border:1px solid var(--line);
  border-radius:12px;padding:12px 16px;margin-bottom:14px}}
.trade-bar div{{min-width:74px}}
.trade-bar span{{display:block;font-size:11px;color:var(--dim)}}
.trade-bar b{{font-size:15px;font-variant-numeric:tabular-nums;font-weight:600}}
.trade-bar .up{{color:var(--red)}} .trade-bar .down{{color:var(--grn)}}
.trade-bar .flat{{color:#4b5563}} .trade-bar .dim{{color:#a3a9b3;font-size:13px}}
td.fillcell{{white-space:nowrap}}
.fill{{display:inline-block;padding:1px 8px;border-radius:6px;font-size:12.5px;
  font-variant-numeric:tabular-nums;margin-right:6px}}
.fill.buy{{background:#fdecec;color:var(--red)}}
.fill.sell{{background:#e9f6f0;color:var(--grn)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;
  margin-bottom:14px;overflow:hidden}}
.card h2{{font-size:13px;margin:0;padding:11px 16px;border-bottom:1px solid #f2f3f5;
  color:#4b5563;font-weight:600}}
td.nm{{font-weight:500}}
td.nm .code{{color:var(--dim);font-size:11.5px;margin-left:6px;font-weight:400}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
.up{{color:var(--red)}} .down{{color:var(--grn)}} .flat{{color:#4b5563}}
.empty{{margin:0;padding:18px 16px;color:var(--dim);font-size:13.5px}}
.none{{margin:0;padding:14px 16px;color:var(--dim);font-size:13.5px}}
code{{background:#f2f4f7;padding:1px 6px;border-radius:4px;font-size:12.5px}}
</style></head><body><div class="wrap">
<h1>波段扫描看板</h1>
<div class="sub">逐轮记录 · 最近 7 天共命中 {total_hits} 条 · 更新于 {sh_now().strftime("%m-%d %H:%M")}</div>
{trade_bar}
{positions_block}
{''.join(blocks)}
</div></body></html>"""

    BOARD.parent.mkdir(parents=True, exist_ok=True)
    BOARD.write_text(html, encoding="utf-8")
    return BOARD


if __name__ == "__main__":
    path = render_board()
    print(f"已生成 {path}")

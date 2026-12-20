#!/usr/bin/env python3
"""买卖点 × SAR 交叉表：把最近一个月的 m60 买卖点按「行=股票、列=信号时间」铺开。

每个信号单元格写：信号那根 m60 的收盘价、同根 KDJ 的 K/D/J、以及**严格前一个
交易日**的日线 SAR 值与红绿文字。买点绿底、卖点红底，空单元格灰底。

口径（与实盘一致）：
  - 买卖点直接复用 `main.calculate(df, cfg, 'm60', code)`，不改判定、不联网；
  - --no-buy-filter 只松绑买点（取 cross_up 原始 MA7 上穿，去掉全部买点过滤），
    卖点口径不变；用于在 SAR 红绿下观察「不过滤」的原始买点分布；
  - 只读本地 K 线缓存，只写 output/ 下新的 HTML，不碰账本/看板/持仓；
  - 日线 SAR 用 `domains.sar` 计算，按该标的自身日线日历定位「严格前一交易日」；
  - SAR 红绿以文字写入单元格（红=上升/绿=下降），底色只区分买/卖。

用法：
    python tools/sar_signal_table.py                          # 默认近30天、截止今天
    python tools/sar_signal_table.py --end 2026-12-18 --days 30
    python tools/sar_signal_table.py --no-buy-filter          # 买点不过滤
    python tools/sar_signal_table.py --out output/xxx.html
"""

from __future__ import annotations

import argparse
import html
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from main import calculate  # noqa: E402
from domains.common.api import PROJECT_DIR, load_config  # noqa: E402
from domains.data_feed.api import KlineCache  # noqa: E402
from domains.sar.api import load_sar_config, sar_series  # noqa: E402
from domains.signals.api import kdj_series  # noqa: E402

OUTPUT_DIR = PROJECT_DIR / "output"


def _collect(cfg: dict, end: pd.Timestamp, days: int, no_buy_filter: bool = False):
    """返回 (cells, start, end, data_cutoff, skipped)。

    cells: {(code, name): {Timestamp: dict(kind, price, k, d, j, sar, sar_color, sar_date)}}
    no_buy_filter=True 时买点取 cross_up（MA7 上穿原始信号，不叠加收阳/换手/KDJ/
    收盘位置/skip_buy_after_sell 过滤），sell 列原样不动。
    """
    start = end - timedelta(days=days)
    sar_cfg = load_sar_config()
    cache = KlineCache()
    symbols = [s for s in (cfg.get("symbols") or [])
               if isinstance(s, dict) and s.get("code")
               and str(s.get("period", "m60")) == "m60"
               and str(s.get("mode") or "trade") != "observe"]

    cells: dict[tuple[str, str], dict] = {}
    skipped: list[str] = []
    cutoffs: list[pd.Timestamp] = []

    for s in symbols:
        code, name = str(s["code"]), str(s.get("name") or s["code"])
        df = cache.load(code, "m60")
        if df is None or df.empty:
            skipped.append(f"{name}({code}):无 m60 缓存")
            continue
        cutoffs.append(pd.Timestamp(df["time"].max()))

        ind = calculate(df, cfg, "m60", code=code)
        if no_buy_filter:
            # 只松绑买点：保留 ma7 口径的 cross_up（收盘上穿 MA7），
            # 去掉收阳/换手(绝对+相对)/KDJ D36/收盘位置/skip_buy_after_sell 全部过滤。
            # 卖点列 sell 完全不动，仍由 signal_sell_mask 产出。
            ind = ind.copy()
            ind["buy"] = ind["cross_up"].fillna(False).astype(bool)
        k, d, j = kdj_series(ind)

        # 日线 SAR：按该标的自身日线日历定位严格前一交易日
        daily = cache.load(code, "daily")
        sar_by_date: dict = {}
        if daily is not None and not daily.empty:
            cutoffs.append(pd.Timestamp(daily["time"].max()))
            ss = sar_series(daily, period="daily", cfg=sar_cfg)
            for t, sar_v, color in zip(ss["time"], ss["sar"], ss["color"]):
                sar_by_date[t.date()] = (float(sar_v), str(color))
        dates_sorted = sorted(sar_by_date)

        win = ind[(ind["time"] >= start) & (ind["time"] <= end)]
        for idx in win.index:
            is_buy = bool(ind.at[idx, "buy"])
            is_sell = bool(ind.at[idx, "sell"])
            if not (is_buy or is_sell):
                continue
            kind = "buy" if is_buy else "sell"   # 买点优先（与 latest_signal 一致）
            t = pd.Timestamp(ind.at[idx, "time"])

            prev = [x for x in dates_sorted if x < t.date()]
            if prev:
                sar_v, color = sar_by_date[prev[-1]]
                sar_txt, sar_date = f"{sar_v:.2f}", prev[-1]
            else:
                sar_txt, sar_date, color = "—", None, "—"

            cells.setdefault((code, name), {})[t] = {
                "kind": kind,
                "price": float(ind.at[idx, "close"]),
                "k": float(k.at[idx]) if pd.notna(k.at[idx]) else None,
                "d": float(d.at[idx]) if pd.notna(d.at[idx]) else None,
                "j": float(j.at[idx]) if pd.notna(j.at[idx]) else None,
                "sar": sar_txt,
                "color": color,
                "sar_date": sar_date,
            }

    cutoff = max(cutoffs) if cutoffs else end
    return cells, start, end, cutoff, skipped


def _fmt_time(t: pd.Timestamp) -> str:
    return t.strftime("%m-%d %H:%M")


def _fmt_num(v, nd=2) -> str:
    return "—" if v is None else f"{v:.{nd}f}"


def render_html(cells: dict, start: pd.Timestamp, end: pd.Timestamp,
                cutoff: pd.Timestamp, skipped: list[str],
                buy_filter_label: str = "实盘口径（已过滤）") -> str:
    times = sorted({t for per in cells.values() for t in per})
    rows = sorted(cells.items(), key=lambda kv: kv[0][1])
    n_buy = sum(1 for per in cells.values() for c in per.values()
                if c["kind"] == "buy")
    n_sell = sum(1 for per in cells.values() for c in per.values()
                 if c["kind"] == "sell")

    parts = ["""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>买卖点 × 日线SAR 交叉表</title>
<style>
 body{margin:0;font-family:-apple-system,PingFang SC,Arial,sans-serif;color:#222;background:#fff}
 .wrap{padding:18px 22px}
 h1{font-size:20px;margin:0 0 6px}
 .meta{font-size:12px;color:#666;line-height:1.7;margin-bottom:12px}
 .legend{display:inline-block;width:12px;height:12px;vertical-align:-1px;margin:0 4px 0 10px;border:1px solid #bbb}
 .tb{border-collapse:separate;border-spacing:0;font-size:11px;white-space:nowrap}
 .tb th,.tb td{border:1px solid #d8d8d8;padding:0}
 .tb thead th{position:sticky;top:0;z-index:3;background:#f2f2f2;padding:5px 6px;font-weight:600}
 .tb tbody th{position:sticky;left:0;z-index:2;background:#fafafa;padding:5px 9px;text-align:left;font-weight:600}
 .tb thead th:first-child{left:0;z-index:4}
 .tb td{width:132px;height:52px;text-align:left;vertical-align:middle;padding:3px 6px;line-height:1.45}
 .tb td.empty{background:#f7f7f7}
 .tb td.buy{background:#e3f4e3}
 .tb td.sell{background:#fde3e3}
 .hd{font-weight:700}
 .buy .hd{color:#146b2e}
 .sell .hd{color:#a51d1d}
 .sub{color:#555}
 .sar{color:#333}
 .red{color:#c0392b;font-weight:700}
 .green{color:#1e8449;font-weight:700}
 .scroll{overflow:auto;max-height:78vh;border:1px solid #ccc}
</style></head><body><div class="wrap">"""]

    parts.append("<h1>买卖点 × 上一交易日日线 SAR 交叉表</h1>")
    parts.append(
        f'<div class="meta">窗口：{start.date()} ~ {end.date()}　|　'
        f'数据截止：{cutoff:%Y-%m-%d %H:%M}　|　'
        f'股票：{len(rows)} 只　|　买点 {n_buy} · 卖点 {n_sell} · 信号列 {len(times)}<br>'
        f'买点口径：<b>{html.escape(buy_filter_label)}</b>　|　卖点口径：<b>实盘（signal_sell_mask，未改动）</b><br>'
        '单元格三行：<b>买/卖 + m60 收盘价</b> / <b>m60 的 K·D·J</b> / '
        '<b>上一交易日日线 SAR 值 + 红绿文字</b>　|　'
        '<span class="legend" style="background:#e3f4e3"></span>买点（绿底）'
        '<span class="legend" style="background:#fde3e3"></span>卖点（红底）'
        '<span class="legend" style="background:#f7f7f7"></span>无信号<br>'
        'SAR 红=上升趋势（SAR 在价下方）、绿=下降趋势（SAR 在价上方）；'
        '红绿仅作文字，底色只区分买/卖。'
        + (f"<br>跳过：{html.escape('；'.join(skipped))}" if skipped else "")
        + "</div>"
    )

    parts.append('<div class="scroll"><table class="tb"><thead><tr><th>股票（代码）</th>')
    for t in times:
        parts.append(f"<th>{_fmt_time(t)}</th>")
    parts.append("</tr></thead><tbody>")

    for (code, name), per in rows:
        parts.append(f"<tr><th>{html.escape(name)}<br><span style='font-weight:400;color:#888'>{code}</span></th>")
        for t in times:
            c = per.get(t)
            if c is None:
                parts.append('<td class="empty"></td>')
                continue
            cls = c["kind"]
            mark = "买" if cls == "buy" else "卖"
            color_cls = "red" if c["color"] == "红" else "green"
            parts.append(
                f'<td class="{cls}">'
                f'<div class="hd">{mark} {_fmt_num(c["price"])}</div>'
                f'<div class="sub">K {_fmt_num(c["k"],1)} D {_fmt_num(c["d"],1)} J {_fmt_num(c["j"],1)}</div>'
                f'<div class="sar">SAR {c["sar"]} <span class="{color_cls}">{c["color"]}</span></div>'
                f"</td>"
            )
        parts.append("</tr>")
    parts.append("</tbody></table></div></div></body></html>")
    return "\n".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description="买卖点 × 上一交易日日线 SAR 交叉表（只读缓存）")
    ap.add_argument("--end", default=None, help="窗口截止日 YYYY-MM-DD（默认今天）")
    ap.add_argument("--days", type=int, default=30, help="滚动窗口天数（默认 30）")
    ap.add_argument("--out", default=None, help="输出 HTML 路径（默认 output/买卖点SAR交叉表_<end>.html）")
    ap.add_argument("--no-buy-filter", action="store_true",
                    help="买点取 cross_up 原始 MA7 上穿（不过滤），卖点口径不变")
    args = ap.parse_args()

    end = pd.Timestamp(args.end) if args.end else pd.Timestamp.today().normalize()
    if pd.isna(end):
        print("--end 不是有效日期", file=sys.stderr)
        return 2
    suffix = "_买点未过滤" if args.no_buy_filter else ""
    out = Path(args.out) if args.out else OUTPUT_DIR / f"买卖点SAR交叉表_{end.date()}{suffix}.html"
    out.parent.mkdir(parents=True, exist_ok=True)

    cfg = load_config()
    cells, start, end, cutoff, skipped = _collect(cfg, end, args.days, args.no_buy_filter)
    label = ("买点未过滤（cross_up 原始 MA7 上穿；收阳/换手/KDJ/收盘位置/横跳抑制全关）"
             if args.no_buy_filter else "实盘口径（已过滤）")
    out.write_text(render_html(cells, start, end, cutoff, skipped, label), encoding="utf-8")

    n_buy = sum(1 for per in cells.values() for c in per.values() if c["kind"] == "buy")
    n_sell = sum(1 for per in cells.values() for c in per.values() if c["kind"] == "sell")
    print(f"已写出 {out}　股票 {len(cells)} 只 · 买 {n_buy} · 卖 {n_sell} · 数据截止 {cutoff:%Y-%m-%d}")
    if skipped:
        print("跳过：" + "；".join(skipped))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

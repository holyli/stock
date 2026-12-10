#!/usr/bin/env python3
"""快速测算同一时间窗口内、不同策略配置的盈亏差异（只读旁路工具）。

设计目标
--------
- **不碰正式重放**：始终 `dry=True` + 临时账本，不写 data/、不写 scan_history、
  不渲染看板、不推送腾讯文档；`tools/replay_recent.py` 与重置/重放技能本身不改。
- **信号只算一次**：`collect_signals()` 只跑一遍，多个场景复用同一份 signals/frames。
- **差异只在配置**：每个场景深拷贝 config，覆盖若干 `a.b.c=值` 后调用同一个
  `replay()`，所以成交/风控/费用口径与实盘、正式重放完全同源。
- **净值口径**：`cash + market_value`，用的是重放缓存价（非 12-10 真实收盘刷新价），
  场景之间同口径可比；要最终落盘净值仍走正式重放。

用法
----
单场景快速对比（默认「基线」+「变体」）：
    .venv/bin/python tools/replay_compare.py --start 2026-11-10 --end 2026-12-10 \
      --set trade.risk.r2_enabled=false --name R2关闭 --detail

多场景（用 JSON plan 文件）：
    .venv/bin/python tools/replay_compare.py --start ... --end ... \
      --plan /tmp/plan.json --md /tmp/compare.md

plan.json 示例：
    [
      {"name": "R2关闭", "set": {"trade.risk.r2_enabled": false}},
      {"name": "风控全关", "set": {
        "trade.risk.r2_enabled": false,
        "trade.risk.preclose_stop_pct": 999,
        "trade.risk.trail_drawdown_pct": 999,
        "trade.risk.time_exit_days": 0
      }}
    ]
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from domains.common.api import load_config  # noqa: E402
from domains.order_exec.api import OrderStore  # noqa: E402
from tools.replay_recent import collect_signals, replay  # noqa: E402


def _coerce(value):
    """CLI 字符串转 bool/int/float，失败则按 JSON，再失败当字符串。"""
    if isinstance(value, (bool, int, float)):
        return value
    s = str(value).strip()
    low = s.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return s


def _apply_sets(cfg: dict, sets: dict) -> None:
    """把 {'trade.risk.r2_enabled': False} 这类覆盖写进配置深拷贝。"""
    for dotted, raw in (sets or {}).items():
        cur = cfg
        parts = str(dotted).split(".")
        for key in parts[:-1]:
            nxt = cur.get(key)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[key] = nxt
            cur = nxt
        cur[parts[-1]] = _coerce(raw)


def _parse_pairs(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        if "=" not in item:
            raise SystemExit(f"--set 格式应为 KEY=VALUE，收到：{item!r}")
        key, val = item.split("=", 1)
        key = key.strip()
        if not key:
            raise SystemExit("--set 的 KEY 不能为空")
        out[key] = val
    return out


def _load_plan(path: str) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise SystemExit("--plan 文件内容必须是数组")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise SystemExit(f"--plan 第 {i + 1} 项必须是对象")
        out.append({
            "name": str(item.get("name") or f"场景{i + 1}"),
            "set": item.get("set") or {},
        })
    return out


def _fmt_money(value: float) -> str:
    return f"{value:,.2f}"


def _fmt_diff(value: float) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:,.2f}"


def main() -> int:
    ap = argparse.ArgumentParser(description="同窗口多策略盈亏快速对比（只读 dry-run）")
    ap.add_argument("--start", default="2026-11-10")
    ap.add_argument("--end", default="2026-12-10")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "config.yaml"))
    ap.add_argument("--set", action="append", metavar="KEY=VALUE",
                    help="覆盖配置，可重复；追加为最后一个场景的变体")
    ap.add_argument("--name", default="变体", help="--set 对应场景名（默认：变体）")
    ap.add_argument("--plan", help="多场景 JSON 文件（数组：[{name,set},...]）")
    ap.add_argument("--no-baseline", action="store_true", help="不自动加当前配置作为基线")
    ap.add_argument("--detail", action="store_true", help="打印每笔风控成交")
    ap.add_argument("--md", help="把对比表写入本地 Markdown 文件")
    args = ap.parse_args()

    logger = logging.getLogger("replay_compare")
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    logger.setLevel(logging.ERROR)   # 静音 collect_signals / replay 的 INFO/WARNING

    cfg0 = load_config(args.config)

    # 场景顺序：基线 → plan → --set 变体
    scenarios: list[dict] = []
    if not args.no_baseline:
        scenarios.append({"name": "基线(当前配置)", "set": {}})
    if args.plan:
        scenarios.extend(_load_plan(args.plan))
    if args.set:
        scenarios.append({"name": args.name, "set": _parse_pairs(args.set)})
    if not scenarios:
        raise SystemExit("没有可运行的场景：至少保留基线，或给 --set / --plan")

    print(f"计算信号 {args.start} ~ {args.end} …")
    signals, frames = collect_signals(cfg0, args.start, args.end, logger)

    rows: list[dict] = []
    for sc in scenarios:
        cfg = copy.deepcopy(cfg0)
        _apply_sets(cfg, sc["set"])
        with tempfile.TemporaryDirectory(prefix="wave-cmp-") as tmp:
            store = OrderStore(data_dir=Path(tmp))
            res = replay(cfg, signals, frames, logger, dry=True, store=store,
                         start=args.start, end=args.end)
        acc = res["account"]
        risk_fills = [f for f in res["fills"] if f.get("risk")]
        rows.append({
            "name": sc["name"],
            "net": round(acc["cash"] + acc["market_value"], 2),
            "cash": round(acc["cash"], 2),
            "mv": round(acc["market_value"], 2),
            "buys": res["buys"],
            "sells": res["sells"],
            "risk": len(risk_fills),
            "sources": Counter(f.get("source", "?") for f in risk_fills),
            "risk_fills": risk_fills,
            "positions": ", ".join(
                f"{k}×{v['qty']}" for k, v in acc["positions"].items()) or "空仓",
            "sets": sc["set"],
        })

    base = rows[0]["net"]
    print("\n=== 盈亏对比（dry-run / 临时账本 / 缓存价，同口径可比）===")
    print(f"{'场景':<18} {'净值':>14} {'差额':>14} {'现金':>14} {'市值':>14} "
          f"{'买/卖':>9} {'风控':>5} {'持仓':>5}")
    print("-" * 104)
    for r in rows:
        bs = f"{r['buys']}/{r['sells']}"
        pos_n = len(r["positions"].split(", ")) if r["positions"] != "空仓" else 0
        print(f"{r['name']:<18} {_fmt_money(r['net']):>14} "
              f"{_fmt_diff(r['net'] - base):>14} {_fmt_money(r['cash']):>14} "
              f"{_fmt_money(r['mv']):>14} {bs:>9} "
              f"{r['risk']:>5} {pos_n:>5}")

    if args.detail:
        for r in rows:
            print(f"\n[{r['name']}] 风控成交 {r['risk']} 笔"
                  + (f"（{dict(r['sources'])}）" if r["sources"] else ""))
            for f in r["risk_fills"]:
                print(f"  {f['at']}  {f['symbol']:<8} {f.get('source', '?'):<10} "
                      f"{f['qty']:>6} 股 @{f['price']:.3f}")

    if args.md:
        lines = [
            f"# 盈亏对比 {args.start} ~ {args.end}",
            "",
            "> dry-run / 临时账本 / 缓存价；信号只算一次，配置差异之外全部同源。",
            "",
            "| 场景 | 净值 | 差额 | 现金 | 市值 | 买/卖 | 风控 | 持仓 |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for r in rows:
            lines.append(
                f"| {r['name']} | {r['net']:,.2f} | {r['net'] - base:+,.2f} | "
                f"{r['cash']:,.2f} | {r['mv']:,.2f} | {r['buys']}/{r['sells']} | "
                f"{r['risk']} | {r['positions']} |")
        Path(args.md).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\n✓ 对比报告已写入 {args.md}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

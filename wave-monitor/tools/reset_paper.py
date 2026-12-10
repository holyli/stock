#!/usr/bin/env python3
"""模拟盘账本清理：只保留指定标的的持仓与订单，其余全部移除。

用途（2026-12-07 用户指令）：把 601899 紫金矿业 / 513180 恒生科技ETF 从持仓
清掉，并清空历史持仓盈亏；当天新买的 601318 / 688347 保留。

为什么必须连订单流水一起清：
    「历史持仓盈亏」由 paper_report.realized() 从订单流水推导，
    只删持仓不删流水，已清仓标的会立刻被重新算回来。

行为
  · 持仓     只保留 --keep 列出的标的，其余移除
  · 订单流水 只保留 --keep 标的的记录，其余行丢弃
  · 净值曲线 默认清空（加 --keep-equity 保留）
  · cash     按保留后的成交重算 = 初始资金 − Σ买入(含费) + Σ卖出(扣费)
  · 备份     整目录先备份到 data/_reset_backup_<时间戳>/

用法
  .venv/bin/python tools/reset_paper.py --keep 601318,688347          # 预演
  .venv/bin/python tools/reset_paper.py --keep 601318,688347 --yes    # 执行
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from domains.matching.api import   OrderStatus, Side            # noqa: E402
from domains.order_exec.api import   OrderStore               # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_DIR / "data"
FILES = ("paper_account.json", "paper_orders.jsonl", "paper_equity.jsonl")


def _parse_keep(raw: str) -> set[str]:
    return {c.strip() for c in raw.split(",") if c.strip()}


def main() -> int:
    ap = argparse.ArgumentParser(description="按标的清理模拟盘账本")
    ap.add_argument("--keep", required=True,
                    help="保留的标的代码，逗号分隔（其余持仓与订单全部清除）")
    ap.add_argument("--keep-equity", action="store_true",
                    help="保留历史净值曲线（默认清空）")
    ap.add_argument("--yes", action="store_true", help="真正执行（否则只预演）")
    args = ap.parse_args()

    keep = _parse_keep(args.keep)
    store = OrderStore(DATA_DIR)
    raw_acc = json.loads((DATA_DIR / "paper_account.json").read_text(encoding="utf-8"))
    acc = store.load_account(float(raw_acc.get("initial_cash") or 0.0))
    orders = store.load_orders()

    drop_pos = [s for s in acc.positions if s not in keep]
    keep_orders = [o for o in orders if o.symbol in keep]
    drop_orders = len(orders) - len(keep_orders)

    # ★ 现金从 0 重算（2026-12-10 用户口径）：本金起点为 0，不是 10 万。
    #   买入不受金额限制（cash 可为负）；卖出回笼用于后续买入；不足即补。
    cash = 0.0
    for o in keep_orders:
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        if o.side == Side.BUY:
            cash -= o.notional + o.fee
        else:
            cash += o.notional - o.fee

    equity_rows = 0
    eq_path = DATA_DIR / "paper_equity.jsonl"
    if eq_path.exists():
        equity_rows = sum(1 for ln in eq_path.read_text(encoding="utf-8").splitlines()
                          if ln.strip())

    print("=== 清理计划 ===")
    print(f"保留持仓   : {', '.join(sorted(keep)) or '（无）'}")
    print(f"移除持仓   : {', '.join(sorted(drop_pos)) or '（无）'}")
    print(f"订单流水   : {len(orders)} 行 → 保留 {len(keep_orders)} 行，丢弃 {drop_orders} 行")
    print(f"净值曲线   : {equity_rows} 行 → "
          f"{'保留' if args.keep_equity else '清空'}")
    print(f"现金重算   : {acc.cash:,.2f} → {cash:,.2f}（从 0 起算；不足即补、不受限）")
    missing = [s for s in keep if s not in acc.positions]
    if missing:
        print(f"⚠ 以下保留标的当前没有持仓：{', '.join(missing)}")

    if not args.yes:
        print("\n预演结束。加 --yes 才会真正执行。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = DATA_DIR / f"_reset_backup_{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        src = DATA_DIR / name
        if src.exists():
            shutil.copy2(src, backup / name)
    print(f"\n已备份到 {backup}")

    # 订单流水：整表按保留标的过滤（保留其全部状态行，latest_states 取最新）
    with store.orders_path.open("w", encoding="utf-8") as fh:
        for o in keep_orders:
            fh.write(json.dumps(o.to_dict(), ensure_ascii=False) + "\n")

    # 账户：持仓只留保留标的，现金从 0 按剩余成交重算；本金字段置 0，
    # 使 flows() 的 injection（补现金）从 0 起算（2026-12-10 用户口径）。
    acc.positions = {k: v for k, v in acc.positions.items() if k in keep}
    acc.initial_cash = 0.0
    acc.cash = round(cash, 2)
    store.save_account(acc)

    # 净值曲线
    if not args.keep_equity and eq_path.exists():
        eq_path.write_text("", encoding="utf-8")

    print(f"完成：持仓 {len(acc.positions)} 只，订单 {len(keep_orders)} 行，"
          f"现金 {acc.cash:,.2f}")
    print("下一步：重新渲染看板（跑一次 main.py 或 scan_log.render_board）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

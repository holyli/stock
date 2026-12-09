#!/usr/bin/env python3
"""刷新模拟盘持仓的真实最新收盘价。

修正 run_reset_replay.sh 内联刷新逻辑的两个 bug：
  ① ETF（5/1 开头）代码拼接错误 → 513180 被拼成 513180513180，westock 报
     「不支持的代码」，刷新静默失败，last_price 一直停在成本价。
  ② 用 --period m60 只取到当日最后一根 60 分钟线，而非日线收盘价。

本脚本统一用 **日线** 最后一根收盘价（westock kline 的 last 列），代码映射：
  A 股股票 6xxxxx → sh / 0xxxxx·3xxxxx → sz
  A 股 ETF/基金 5xxxxx·1xxxxx → sh / sz
  港股 hkXXXXX → hkXXXXX（westock 直接认）
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

ACCOUNT = PROJECT_DIR / "data" / "paper_account.json"
CLI = "/Users/holyli/.local/bin/westock"


def to_wcode(code: str) -> str:
    """内部代码 → westock 代码。ETF/股票按前缀分市场。"""
    if code.startswith("hk"):
        return code  # hk00700 → hk00700，westock 直接纳
    if code.startswith("6") or code.startswith("5"):
        return "sh" + code  # 601318→sh601318 / 513180→sh513180
    if code.startswith(("0", "1", "3")):
        return "sz" + code  # 002460→sz002460 / 159530→sz159530
    return code  # 兜底


def fetch_last_close(code: str) -> float | None:
    """取该标的最近一根日线收盘价（westock kline 的 last 列）。"""
    wcode = to_wcode(code)
    try:
        p = subprocess.run(
            [CLI, "kline", wcode, "--period", "daily",
             "--start", date.today().isoformat(),
             "--end", date.today().isoformat()],
            capture_output=True, text=True, timeout=30)
        rows = [l for l in p.stdout.splitlines()
                if "|" in l and l.strip().startswith("|")]
        if not rows:
            print(f"  [warn] {code} ({wcode}) 无日线数据: {p.stderr.strip()[-120:]}")
            return None
        last = rows[-1].split("|")
        return float(last[3].strip())  # | date | open | last | high | ...
    except Exception as exc:  # noqa: BLE001
        print(f"  [err] {code} ({wcode}): {exc}")
        return None


def main() -> int:
    acc = json.loads(ACCOUNT.read_text(encoding="utf-8"))
    positions = acc.get("positions") or {}
    if not positions:
        print("无持仓，跳过刷新")
        return 0

    changed = 0
    print(f"刷新 {len(positions)} 只持仓的真实收盘价（{date.today()}）：")
    print(f"{'代码':<10}{'westock':<12}{'旧价':>10}{'新价':>10}{'浮动盈亏%':>12}")
    for code, pos in positions.items():
        new_price = fetch_last_close(code)
        if new_price is None or new_price <= 0:
            continue
        old = float(pos.get("last_price") or 0)
        cost = float(pos.get("cost_price") or 0)
        qty = int(pos.get("qty") or 0)
        pos["last_price"] = new_price
        pos["market_value"] = round(new_price * qty, 2)
        pos["pnl"] = round((new_price - cost) * qty, 2)
        pos["pnl_pct"] = round((new_price / cost - 1) * 100, 2) if cost > 0 else 0.0
        changed += 1
        print(f"{code:<10}{to_wcode(code):<12}{old:>10.3f}{new_price:>10.3f}"
              f"{pos['pnl_pct']:>+11.2f}%")

    if changed:
        acc["market_value"] = round(
            sum(v["market_value"] for v in positions.values()), 2)
        from datetime import datetime
        acc["updated_at"] = (date.today().isoformat() + " "
                             + datetime.now().strftime("%H:%M:%S"))
        ACCOUNT.write_text(json.dumps(acc, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        print(f"\n已刷新 {changed} 只，更新持仓市值={acc['market_value']:,.2f}")
    else:
        print("\n无价格更新（数据源全部失败）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
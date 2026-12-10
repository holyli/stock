#!/usr/bin/env python3
"""补挂今日盘中漏掉的卖点（2026-12-09 一次性工具）。

背景：今天 10:48 的 SELL 信号（601318/600760/513180）是在旧代码
「SELL 只标记不下单」时期扫出的，没产生挂单，导致卖点未执行。
本工具用新的 _on_sell_signal 逻辑按当前实时价补挂卖单（模拟盘）。

用法：
    .venv/bin/python tools/backfill_today_sells.py --dry    # 只读预览
    .venv/bin/python tools/backfill_today_sells.py          # 实际补挂

安全约束：
- 只处理明确列出的标的（TARGETS），且必须有可卖持仓。
- 幂等键用今日 K 线时间，重复执行不会重复下单（on_signal 幂等键挡住）。
- 走正常撮合（match_instant），挂单后由 5 分钟 matcher 继续撮合剩余部分。
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from domains.common.api import   load_config, setup_logging  # noqa: E402
from domains.order_exec.api import   TradeEngine  # noqa: E402

# 今日盘中漏掉的卖点（持仓标的）
TARGETS = ["601318", "600760", "513180"]
# 今日信号 K 线时间（用于幂等键，与扫描历史一致）
SIGNAL_BAR = "2026-12-09 10:30"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只读预览，不实际下单")
    args = ap.parse_args()

    cfg = load_config(str(PROJECT_DIR / "config.yaml"))
    logger = setup_logging(cfg)
    trader = TradeEngine(cfg, logger)
    trader.prepare()

    mode = "DRY（只读）" if args.dry else "实盘补挂"
    logger.warning("=== 补挂今日卖点开始（%s）：%s ===", mode, ", ".join(TARGETS))

    # 临时强制 dry_run 用于预览
    if args.dry:
        trader.dry_run = True

    done = 0
    for symbol in TARGETS:
        pos = trader.account.positions.get(symbol)
        if not pos or pos.available <= 0:
            logger.warning("跳过 %s：无持仓可卖", symbol)
            continue
        payload = {
            "symbol": symbol,
            "period": "m60",
            "signal": "SELL",
            "close": pos.last_price,
            "time": SIGNAL_BAR,
        }
        try:
            order = trader._on_sell_signal(
                payload, SIGNAL_BAR, bypass_window=False)
            if order is None:
                logger.warning("%s 补挂未产生订单（可能幂等跳过/不在时段）", symbol)
            else:
                done += 1
                logger.warning("补挂 %s：%d 股 限价 %.3f 状态 %s",
                               symbol, order.qty, order.limit_price,
                               order.status.value)
        except Exception as exc:  # noqa: BLE001
            logger.exception("补挂 %s 失败: %s", symbol, exc)

    logger.warning("=== 补挂完成：%d/%d 笔 ===", done, len(TARGETS))

    # 有实际成交/挂单 → 刷新看板并推送腾讯文档（否则云端看板滞后，看不到补挂结果）
    if done > 0 and not args.dry:
        try:
            from domains.dashboard import scan_log
            scan_log.render_board()
            from domains.dashboard.api import   push_board_throttled
            pushed = push_board_throttled(0)   # 手动补挂，立即推、不受防抖
            logger.warning("补挂后看板刷新：%s",
                           "已推送腾讯文档" if pushed else "推送失败（见 board_push.log）")
        except Exception as exc:  # noqa: BLE001
            logger.warning("补挂后看板刷新失败: %s", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())

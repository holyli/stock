#!/usr/bin/env python3
"""最近两日空仓回放：用最新代码重算买卖点，按信号 K 线价格模拟成交。

背景
----
主链路（main.py）的推送被 is_today_bar 拦截，交易引擎的下单时段/实时价/
分钟线撮合都依赖 datetime.now()，无法回放历史。本脚本绕开这些"当日"逻辑，
直接用当前 config + indicator 在缓存 K 线上重算信号，命中即按该根 K 线收盘价
（= 信号价，即"当时的价格"）撮合成交，复用 PaperBroker 的费用规则与 T+1 冻结。

口径
----
- 只回放 start~end（含）内的买卖点；两个周期（m60/daily）独立扫描、合并到
  同一条时间轴按 bar_time 排序，保证持仓状态演进顺序正确。
- 买价 = 信号 K 线收盘价；卖价 = 信号 K 线收盘价（不加让价，回放按当时价成交）。
- 买入股数沿用 min_buy_amount 加码 + max_units_per_symbol 上限；卖出用 available
  持仓（T+1：A 股当日买入 frozen，跨日日切后转为 available）。
- 无持仓的卖点跳过（SKIPPED），不产生成交。
- 每个交易日结束写一条净值快照；每轮扫描写一条 scan_history 记录并刷新看板。

用法
----
    .venv/bin/python tools/replay_recent.py                      # 默认 12-03~12-04
    .venv/bin/python tools/replay_recent.py --start 2026-12-03 --end 2026-12-04
    .venv/bin/python tools/replay_recent.py --dry                # 只打印不落盘
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker import Account, Fill, Order, OrderStatus, Side  # noqa: E402
from broker.paper import PaperBroker  # noqa: E402
from kline_cache import KlineCache  # noqa: E402
from main import calculate  # noqa: E402
from order_store import OrderStore  # noqa: E402
from utils import PROJECT_DIR, load_config, market_of  # noqa: E402
import scan_log  # noqa: E402

DAILY_FMT = "%Y-%m-%d"


def _buy_qty(broker: PaperBroker, trader_cfg: dict, symbol: str, price: float) -> int:
    """与 TradeEngine._buy_qty 一致：一手起，不足 min_buy_amount 按整手加码。"""
    order_cfg = trader_cfg.get("order") or {}
    lot_cfg = trader_cfg.get("lot_size") or {}
    lot = int(lot_cfg.get(symbol, lot_cfg.get("default", 100)))
    min_amt = float(order_cfg.get("min_buy_amount", 0) or 0)
    if price <= 0 or min_amt <= 0:
        return lot
    if lot * price >= min_amt:
        return lot
    lots = int(-(-min_amt // (lot * price)))
    return max(1, lots) * lot


def _can_buy(acc: Account, store: OrderStore, trader_cfg: dict, symbol: str,
             day: str) -> bool:
    """单标的在手数上限（含当日已成交买单），与 TradeEngine 一致。"""
    order_cfg = trader_cfg.get("order") or {}
    max_units = int(order_cfg.get("max_units_per_symbol", 1) or 0)
    if max_units <= 0:
        return True
    lot_cfg = trader_cfg.get("lot_size") or {}
    lot = int(lot_cfg.get(symbol, lot_cfg.get("default", 100)))
    held = acc.positions[symbol].qty if symbol in acc.positions else 0
    filled_today = 0
    for o in store.latest_states().values():
        if (o.symbol == symbol and o.side == Side.BUY
                and o.status == OrderStatus.FILLED and o.filled_at.startswith(day)):
            filled_today += o.filled_qty
    return held + filled_today < lot * max_units


def collect_signals(cfg: dict, start: str, end: str,
                    logger: logging.Logger) -> list[dict]:
    """用最新代码在缓存 K 线上重算 start~end 内的买卖点，按时间排序。"""
    cache = KlineCache()
    symbols = [s for s in (cfg.get("symbols") or [])
               if isinstance(s, dict) and s.get("code")]
    codes = {str(s["code"]): str(s.get("name") or s["code"]) for s in symbols}
    out: list[dict] = []
    for period in ("m60", "daily"):
        for code, name in codes.items():
            df = cache.load(code, period)
            if df is None or len(df) < 40:
                continue
            res = calculate(df, cfg, period)
            sig = res[res["buy"].fillna(False) | res["sell"].fillna(False)]
            for _, row in sig.iterrows():
                ts = str(row["time"])
                day = ts[:10]
                if not (start <= day <= end):
                    continue
                out.append({
                    "code": code, "name": name, "period": period,
                    "bar_time": ts, "day": day,
                    "signal": "BUY" if bool(row["buy"]) else "SELL",
                    "close": float(row["close"]),
                })
    out.sort(key=lambda x: (x["bar_time"], x["signal"], x["code"]))
    logger.info("窗口 %s~%s 共 %d 个信号（BUY %d / SELL %d）",
                start, end, len(out),
                sum(s["signal"] == "BUY" for s in out),
                sum(s["signal"] == "SELL" for s in out))
    return out


def replay(cfg: dict, signals: list[dict], logger: logging.Logger,
           dry: bool = False, store: OrderStore | None = None) -> dict:
    trader_cfg = cfg.get("trade") or {}
    # dry 用临时目录的账本，彻底不碰真实 data/paper_*.json(l)；"不用落盘"由此保证
    store = store or OrderStore()
    acc = Account(initial_cash=float(trader_cfg.get("initial_cash", 100000.0)),
                  cash=float(trader_cfg.get("initial_cash", 100000.0)),
                  positions={})
    broker = PaperBroker(acc, store, fee_cfg=trader_cfg.get("fee") or {}, logger=logger)

    names = {str(s["code"]): str(s.get("name") or s["code"])
             for s in (cfg.get("symbols") or []) if isinstance(s, dict)}

    fills_all: list[dict] = []
    decisions: list[dict] = []   # 每条信号的处置，供日志/看板
    by_slot: dict[str, list[dict]] = {}   # 按扫描时点分轮，还原真实"一天多轮"
    last_day = None

    for sig in signals:
        day, code, side, price = sig["day"], sig["code"], sig["signal"], sig["close"]
        # 日线信号归到 18:30 那轮；m60 用 K 线自身时点
        slot = "18:30" if sig["period"] == "daily" else sig["bar_time"][11:16]
        slot_ts = f"{day} {slot}:00"
        # 跨日日切：先把 T+1 冻结转成可卖
        if last_day is not None and day != last_day:
            broker.settle()
        last_day = day

        recv = {"code": code, "name": names.get(code, code), "period": sig["period"],
                "bar": sig["bar_time"], "signal": side, "close": price,
                "status": "", "ma7": None}
        if side == "BUY":
            if not _can_buy(acc, store, trader_cfg, code, day):
                recv["status"] = "加仓受限(手数上限)"
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            qty = _buy_qty(broker, trader_cfg, code, price)
            order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                          limit_price=price, created_at=sig["bar_time"] + ":00",
                          bar_time=sig["bar_time"], period=sig["period"],
                          signal_price=price,
                          idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|BUY",
                          note="回放·按信号K线收盘价成交")
            broker.submit(order)
            fee = broker._fee(Side.BUY, price * qty, code)
            broker.apply_fill(order, Fill(True, price=price, fee=fee),
                              filled_at=sig["bar_time"] + ":00")
            store.append(order)
            recv["status"] = "买入成交"
        else:  # SELL
            pos = acc.positions.get(code)
            avail = pos.available if pos else 0
            if avail <= 0:
                recv["status"] = "无持仓/全冻结·跳过"
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                          limit_price=price, created_at=sig["bar_time"] + ":00",
                          bar_time=sig["bar_time"], period=sig["period"],
                          signal_price=price,
                          idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|SELL",
                          note="回放·按信号K线收盘价成交")
            broker.submit(order)
            fee = broker._fee(Side.SELL, price * avail, code)
            broker.apply_fill(order, Fill(True, price=price, fee=fee),
                              filled_at=sig["bar_time"] + ":00")
            store.append(order)
            recv["status"] = "卖出成交"
        decisions.append(recv)
        by_slot.setdefault(slot_ts, []).append(recv)

        pos = acc.positions.get(code)
        fills_all.append({
            "symbol": code, "name": names.get(code, code), "side": side,
            "qty": order.filled_qty, "price": order.filled_price, "fee": order.fee,
            "pos_qty": pos.qty if pos else 0,
            "cost": round(pos.cost_price, 4) if pos else 0.0,
            "at": order.filled_at, "order_at": order.created_at,
            "slot_ts": slot_ts,
        })

    # 收尾日切 + 净值快照
    if last_day is not None:
        broker.settle()
    if not dry:
        from paper_report import flows
        f = flows(store)
        mv = acc.market_value
        store.append_equity(acc, f["invested"], mv - f["invested"])

    # 写扫描看板记录：每个扫描时点一轮，还原真实"一天多轮"
    if not dry:
        for slot_ts in sorted(by_slot):
            items = by_slot[slot_ts]
            day = slot_ts[:10]
            hhmm = slot_ts[11:16]
            slot_fills = [{k: v for k, v in f.items() if k != "slot_ts"}
                          for f in fills_all if f.get("slot_ts") == slot_ts]
            hits = [i for i in items if i.get("signal")]
            record = {
                "ts": slot_ts, "date": day, "time": hhmm,
                "cn": True, "hk": True, "scope": "回放(全部周期)",
                "pushed": len(hits), "failed": 0, "failures": [],
                "items": items, "fills": slot_fills, "pending": [],
                "manual": True,
                "note": f"空仓回放·按信号K线收盘价成交（{len(items)} 个信号）",
            }
            with scan_log.HISTORY.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        scan_log.render_board()

    buys = sum(1 for f in fills_all if f["side"] == "BUY")
    sells = sum(1 for f in fills_all if f["side"] == "SELL")
    return {
        "signals": len(signals), "buys": buys, "sells": sells,
        "fills": fills_all, "decisions": decisions,
        "account": acc.to_dict(),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="最近两日空仓回放（按信号价成交）")
    ap.add_argument("--start", default="2026-12-03")
    ap.add_argument("--end", default="2026-12-04")
    ap.add_argument("--dry", action="store_true", help="只打印，不写账本/看板")
    ap.add_argument("--config", default=str(PROJECT_DIR / "config.yaml"))
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("replay")
    cfg = load_config(args.config)
    signals = collect_signals(cfg, args.start, args.end, logger)

    # dry：账本指向系统临时目录，跑完即删——真实 data/ 与 output/ 一个字节都不碰
    tmp = None
    run_store = None
    if args.dry:
        import tempfile
        tmp = tempfile.TemporaryDirectory(prefix="wave-replay-dry-")
        run_store = OrderStore(data_dir=Path(tmp.name))
    try:
        result = replay(cfg, signals, logger, dry=args.dry, store=run_store)
    finally:
        if tmp is not None:
            tmp.cleanup()

    print("\n=== 回放处置 ===")
    for d in result["decisions"]:
        print(f"  {d['bar']}  {d['code']:<8} {d['period']:<5} "
              f"{d['signal']:<4} @ {d['close']:>9.3f}  {d['status']}")
    print("\n=== 模拟成交 ===")
    for f in result["fills"]:
        print(f"  {f['at']}  {f['symbol']:<8} {f['side']:<4} {f['qty']:>6} 股 "
              f"@ {f['price']:.3f}  费 {f['fee']:.2f}")
    acc = result["account"]
    print(f"\n信号 {result['signals']} 个 → 买入 {result['buys']} 笔 / 卖出 {result['sells']} 笔")
    print(f"期末持仓：{ {k: v['qty'] for k, v in acc['positions'].items()} }")
    print(f"期末市值：{acc['market_value']:.2f}  现金：{acc['cash']:.2f}")
    if args.dry:
        print("\n[dry] 未写账本/看板（临时账本已销毁）")
    else:
        print("\n已写入账本 + 扫描看板：output/扫描看板.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

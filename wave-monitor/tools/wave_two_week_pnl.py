#!/usr/bin/env python3
"""最近两周模拟盘盈亏详情（按需投入 + 真实风控优先级链 R4>R2>R3>R1>MA7确认一根）。

需求（2026-12-06 用户重定资金口径）
----------------------------------
1. 不限制投入金额。
2. 一开始没有投入：初始余额 0，从未交易时投入为 0。
3. 模拟盘余额不足才需要投入：买入时若 cash < 所需金额，注入差额，
   注入累计只增不减（=「投入」）。
4. 卖出后即进入余额：成交回笼直接进 cash。
5. 卖出后资金不退出模拟盘：回笼资金留在账户，可继续用于后续买入。

卖出决策口径（与实盘完全一致）
------------------------------
复用 sell_rules.evaluate_risk() 的固定优先级：
    R4 高点回撤 > R2 累计亏损 > R3 时间退出 > R1 收盘前 > MA7确认一根
MA7 下穿当根只标记 pending，次根 close < MA7 才确认卖出（且无更高优先级命中）。

本脚本逐根构造 RiskContext（live/peak/held/buy_date/ma7_pending/current），
is_preclose 按回放时点精确判定，其余全部交给 evaluate_risk()——
与 trade_engine._risk_exits 同一判定逻辑，只是回放时点替代 datetime.now()。

真隔离：临时目录账本，跑完即删，不碰真实 data/。

用法
----
    .venv/bin/python tools/wave_two_week_pnl.py --start 2026-11-23 --end 2026-12-04
"""
from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402
from domains.matching.api import   Account, Fill, Order, OrderStatus, Side  # noqa: E402
from domains.matching.broker.paper import PaperBroker  # noqa: E402
from domains.data_feed.api import   KlineCache  # noqa: E402
from main import calculate  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402
from domains.risk_exit.api import   (RiskContext, SellConfig, evaluate_risk,  # noqa: E402
                        trading_days_since)
from domains.common.api import   PROJECT_DIR, load_config, market_of  # noqa: E402

DAILY_FMT = "%Y-%m-%d"
# 各市场收盘时刻（分钟）用于 R1 收盘前窗口；与 sell_rules.MARKET_CLOSE_MINUTES 一致
MARKET_CLOSE_MINUTES = {"cn": 15 * 60, "hk": 16 * 60}


def _buy_qty(trader_cfg: dict, symbol: str, price: float) -> int:
    """与 TradeEngine._buy_qty 一致（2026-12-09 用户改）：
    一手金额 > min_buy_amount → 只买一手；否则按整手加码到不超过 min_buy_amount。"""
    order_cfg = trader_cfg.get("order") or {}
    lot_cfg = trader_cfg.get("lot_size") or {}
    lot = int(lot_cfg.get(symbol, lot_cfg.get("default", 100)))
    min_amt = float(order_cfg.get("min_buy_amount", 0) or 0)
    if price <= 0 or min_amt <= 0:
        return lot
    one_lot_value = lot * price
    if one_lot_value > min_amt:
        return lot
    lots = int(min_amt // one_lot_value)
    return max(1, lots) * lot


def _can_buy(acc: Account, store: OrderStore, trader_cfg: dict, symbol: str,
             day: str) -> bool:
    """单标的在手数上限（含当日已成交买单）。

    2026-12-09 用户改：移除 max_units_per_symbol 手数上限，恒返回 True
    （加仓只受 _buy_qty 的「最多 min_buy_amount」约束）。
    """
    return True


def _is_open(day: date, market: str) -> bool:
    """简化交易日历：周一~周五视为开市（回放窗口内无长假，足够判定 R3 满5日）。"""
    return day.weekday() < 5


def collect_events(cfg: dict, start: str, end: str,
                   logger: logging.Logger) -> list[dict]:
    """逐根 K 线事件（含 close/ma7/cross_down/buy/sell），窗口内按时间排序。"""
    cache = KlineCache()
    symbols = [s for s in (cfg.get("symbols") or [])
               if isinstance(s, dict) and s.get("code")]
    codes = {str(s["code"]): str(s.get("name") or s["code"]) for s in symbols}
    events: list[dict] = []
    for period in ("m60", "daily"):
        for code, name in codes.items():
            df = cache.load(code, period)
            if df is None or len(df) < 40:
                continue
            res = calculate(df, cfg, period, code=code)
            for _, row in res.iterrows():
                ts = str(row["time"])
                day = ts[:10]
                if not (start <= day <= end):
                    continue
                ma7 = row.get("ma7", float("nan"))
                events.append({
                    "code": code, "name": name, "period": period,
                    "bar_time": ts, "day": day, "hhmm": ts[11:16],
                    "close": float(row["close"]),
                    "ma7": float(ma7) if pd.notna(ma7) else None,
                    "cross_down": bool(row.get("cross_down", False)),
                    "buy": bool(row.get("buy", False)),
                    "sell": bool(row.get("sell", False)),
                })
    events.sort(key=lambda x: (x["bar_time"], x["code"]))
    logger.info("窗口 %s~%s 共 %d 根 K 线事件",
                start, end, len(events))
    return events


def _preclose_ok(symbol: str, hhmm: str, sell_cfg: SellConfig) -> bool:
    """回放时点的 R1 收盘前窗口判定（替代 datetime.now()）。"""
    market = market_of(symbol)
    total = MARKET_CLOSE_MINUTES.get(market, MARKET_CLOSE_MINUTES["cn"])
    minutes = int(hhmm[:2]) * 60 + int(hhmm[3:5])
    start = total - sell_cfg.preclose_minutes
    return start <= minutes <= total


def replay(cfg: dict, events: list[dict], logger: logging.Logger) -> dict:
    """逐根推进 + 真实 evaluate_risk 判定卖出。"""
    trader_cfg = cfg.get("trade") or {}
    sell_cfg = SellConfig.from_config(cfg)
    tmp = tempfile.TemporaryDirectory(prefix="wave-two-week-pnl-")
    store = OrderStore(data_dir=Path(tmp.name))
    acc = Account(initial_cash=0.0, cash=0.0, positions={})
    broker = PaperBroker(acc, store, fee_cfg=trader_cfg.get("fee") or {}, logger=logger)

    names = {str(s["code"]): str(s.get("name") or s["code"])
             for s in (cfg.get("symbols") or []) if isinstance(s, dict)}
    invested = 0.0
    fills_all: list[dict] = []
    decisions: list[dict] = []
    last_day: str | None = None
    # 每标的最近买点日（用于 R3/R4）
    buy_date: dict[str, str] = {}
    peak_price: dict[str, float] = {}
    # MA7 下穿待确认：cross_down 当根标记，次根判定
    pending_ma7: dict[str, bool] = {}

    def settle_all():
        for p in acc.positions.values():
            if p.frozen:
                p.available += p.frozen
                p.frozen = 0
        store.save_account(acc)

    for ev in events:
        code, period = ev["code"], ev["period"]
        day = ev["day"]
        if last_day is not None and day != last_day:
            settle_all()
        last_day = day

        pos = acc.positions.get(code)

        # ---- BUY：当根买入 ----
        if ev["buy"]:
            # 2026-12-09 用户改：移除 max_units_per_symbol 手数上限，
            # _can_buy 恒返回 True，不再有"加仓受限(手数上限)"拦截。
            qty = _buy_qty(trader_cfg, code, ev["close"])
            need = round(qty * ev["close"] * (1 + float(
                (trader_cfg.get("fee") or {}).get("commission_rate", 0.0003))), 2)
            if acc.cash < need:
                inject = round(need - acc.cash, 2)
                acc.cash = round(acc.cash + inject, 2)
                invested = round(invested + inject, 2)
                logger.info("余额不足，注入 %.2f（累计投入 %.2f）", inject, invested)
            order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                          limit_price=ev["close"], created_at=ev["bar_time"] + ":00",
                          bar_time=ev["bar_time"], period=period,
                          signal_price=ev["close"],
                          idem_key=f"{code}|{period}|{ev['bar_time']}|BUY",
                          note="两周盈亏·按信号K线收盘价成交")
            broker.submit(order)
            fee = broker._fee(Side.BUY, ev["close"] * qty, code)
            broker.apply_fill(order, Fill(True, price=ev["close"], fee=fee),
                              filled_at=ev["bar_time"] + ":00")
            store.append(order)
            # 更新买点日与峰值（与 trade_engine 一致：加仓即重置到最近买点）
            buy_date[code] = day
            peak_price[code] = ev["close"]
            fills_all.append({"symbol": code, "name": names.get(code, code),
                              "side": "BUY", "qty": qty, "price": ev["close"],
                              "fee": fee, "at": order.filled_at})
            decisions.append({"bar": ev["bar_time"], "code": code,
                              "name": names.get(code, code), "period": period,
                              "signal": "BUY", "close": ev["close"],
                              "status": "买入成交"})
            continue

        # ---- MA7 下穿当根：只标记 pending，**跳过本根卖出判定**（等次根确认）----
        if ev["cross_down"]:
            pending_ma7[code] = True
            # 关键：下穿当根不做风控判定，跳到下一根
            # 这样次根才用 pending 状态判定（和实盘 trade_engine 一致）
            continue

        # ---- 逐根跑风控判定（有持仓才判）----
        if pos is None or pos.qty <= 0:
            continue

        live = ev["close"]
        cost = pos.cost_price
        # 峰值：取历史高点（含今日），与实盘一致
        if peak_price.get(code, 0) <= 0:
            peak_price[code] = max(cost, live)
        if live > peak_price.get(code, 0):
            peak_price[code] = live

        # 这里 pending_ma7=True 表示「上一根刚下穿」，本根是次根
        ma7_pending = pending_ma7.get(code, False) and sell_cfg.ma7_confirm
        ma7_current = ev["ma7"] if ev["ma7"] is not None else 0.0

        held_days = trading_days_since(
            buy_date.get(code), date.fromisoformat(day),
            lambda d, m=market_of(code): _is_open(d, m))

        ctx = RiskContext(
            symbol=code,
            live=live,
            cost_price=cost,
            qty=pos.qty,
            available=pos.available,
            scan_signal="BUY" if ev["buy"] else None,
            is_preclose=_preclose_ok(code, ev["hhmm"], sell_cfg),
            buy_price_today=None,
            buy_qty_today=0,
            market=market_of(code),
            buy_date=buy_date.get(code),
            peak_price=peak_price.get(code, 0.0),
            held_trading_days=held_days,
            ma7_pending=ma7_pending,
            ma7_current=ma7_current,
        )
        decision = evaluate_risk(ctx, sell_cfg)
        if decision is None:
            continue

        # 命中风控卖出（R4/R2/R3/R1/MA7确认）→ 在当根 close 成交
        avail = pos.available
        if avail <= 0:
            decisions.append({"bar": ev["bar_time"], "code": code,
                              "name": names.get(code, code), "period": period,
                              "signal": "SELL", "close": ev["close"],
                              "status": "T+1限制，跳过"})
            continue
        order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                      limit_price=live, created_at=ev["bar_time"] + ":00",
                      bar_time=ev["bar_time"], period=period,
                      signal_price=live,
                      idem_key=f"{code}|{period}|{ev['bar_time']}|SELL",
                      note=f"两周盈亏·{decision.source}")
        broker.submit(order)
        fee = broker._fee(Side.SELL, live * avail, code)
        broker.apply_fill(order, Fill(True, price=live, fee=fee),
                          filled_at=ev["bar_time"] + ":00")
        store.append(order)
        fills_all.append({"symbol": code, "name": names.get(code, code),
                          "side": "SELL", "qty": avail, "price": live,
                          "fee": fee, "at": order.filled_at})
        decisions.append({"bar": ev["bar_time"], "code": code,
                          "name": names.get(code, code), "period": period,
                          "signal": "SELL", "close": live,
                          "status": f"{decision.source}卖出"})
        # 清仓后清状态
        if pos.qty <= 0:
            buy_date.pop(code, None)
            peak_price.pop(code, None)
            pending_ma7.pop(code, None)
        else:
            pending_ma7.pop(code, None)   # 部分减仓也清确认标记

    if last_day is not None:
        settle_all()

    rz = _realized(store, names)
    unrealized = round(sum((p.market_value - p.cost_value)
                           for p in acc.positions.values()), 2)
    total_pnl = round(rz["closed_pnl"] + unrealized, 2)
    tmp.cleanup()
    return {
        "signals": len(decisions),
        "buys": sum(1 for f in fills_all if f["side"] == "BUY"),
        "sells": sum(1 for f in fills_all if f["side"] == "SELL"),
        "fills": fills_all, "decisions": decisions,
        "invested": round(invested, 2),
        "cash": acc.cash,
        "market_value": acc.market_value,
        "realized_pnl": rz["closed_pnl"],
        "realized_closed": rz["closed"],
        "unrealized_pnl": unrealized,
        "total_pnl": total_pnl,
        "pnl_pct": round(total_pnl / invested * 100, 2) if invested > 0 else None,
        "positions": {k: v.to_dict() for k, v in acc.positions.items()},
    }


def _realized(store: OrderStore, names: dict[str, str]) -> dict:
    """按标的汇总已实现盈亏（加权平均成本口径，与 paper_report.realized 一致）。"""
    book: dict[str, dict] = {}
    for o in sorted(store.latest_states().values(),
                    key=lambda x: (x.filled_at or x.created_at)):
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        b = book.setdefault(o.symbol, {
            "symbol": o.symbol, "qty": 0, "cost_total": 0.0,
            "buy_qty": 0, "buy_cost": 0.0,
            "sell_qty": 0, "sell_net": 0.0, "pnl": 0.0,
            "first_buy": "", "last_sell": ""})
        at = o.filled_at or o.created_at
        if o.side == Side.BUY:
            b["qty"] += o.filled_qty
            b["cost_total"] += o.notional + o.fee
            b["buy_qty"] += o.filled_qty
            b["buy_cost"] += o.notional + o.fee
            b["first_buy"] = b["first_buy"] or at
        else:
            if b["qty"] <= 0:
                continue
            avg = b["cost_total"] / b["qty"]
            sold = min(o.filled_qty, b["qty"])
            b["qty"] -= sold
            b["cost_total"] -= avg * sold
            b["sell_qty"] += sold
            b["sell_net"] += o.notional - o.fee
            b["pnl"] += o.notional - o.fee - avg * sold
            b["last_sell"] = at
            if b["qty"] <= 1e-9:
                b["qty"], b["cost_total"] = 0, 0.0

    closed = []
    for b in book.values():
        if b["sell_qty"] <= 0:
            continue
        out = {
            "symbol": b["symbol"], "name": names.get(b["symbol"], b["symbol"]),
            "qty": b["sell_qty"],
            "buy_avg": round(b["buy_cost"] / b["buy_qty"], 4) if b["buy_qty"] else 0.0,
            "sell_avg": round(b["sell_net"] / b["sell_qty"], 4) if b["sell_qty"] else 0.0,
            "pnl": round(b["pnl"], 2),
            "basis": round(b["buy_cost"] if b["qty"] <= 0 else
                           b["sell_net"] - b["pnl"], 2),
            "first_buy": b["first_buy"][:10], "last_sell": b["last_sell"][:10],
            "remain": b["qty"],
        }
        out["pnl_pct"] = round(out["pnl"] / out["basis"] * 100, 2) if out["basis"] else None
        if b["qty"] <= 0:
            closed.append(out)
    closed.sort(key=lambda x: x["last_sell"], reverse=True)
    return {"closed": closed, "closed_pnl": round(sum(x["pnl"] for x in closed), 2)}


def main() -> int:
    ap = argparse.ArgumentParser(description="最近两周模拟盘盈亏（真实风控优先级链）")
    ap.add_argument("--start", default=(datetime.now() - timedelta(days=14)).strftime(DAILY_FMT))
    ap.add_argument("--end", default=datetime.now().strftime(DAILY_FMT))
    ap.add_argument("--config", default=str(PROJECT_DIR / "config.yaml"))
    args = ap.parse_args()

    logging.basicConfig(level=logging.WARNING)
    logger = logging.getLogger("two_week_pnl")
    cfg = load_config(args.config)
    events = collect_events(cfg, args.start, args.end, logger)
    result = replay(cfg, events, logger)

    print("\n=== 信号处置 ===")
    for d in result["decisions"]:
        print(f"  {d['bar']}  {d['code']:<8} {d['period']:<5} "
              f"{d['signal']:<4} @ {d['close']:>9.3f}  {d['status']}")
    print("\n=== 模拟成交 ===")
    for f in result["fills"]:
        print(f"  {f['at']}  {f['symbol']:<8} {f['side']:<4} {f['qty']:>6} 股 "
              f"@ {f['price']:.3f}  费 {f['fee']:.2f}")

    print(f"\n=== 资金与盈亏（{args.start} ~ {args.end}）===")
    print(f"信号 {result['signals']} 个 → 买入 {result['buys']} 笔 / 卖出 {result['sells']} 笔")
    print(f"累计投入（余额不足注入，只增不减）：{result['invested']:.2f}")
    print(f"期末现金（卖出回笼留存）：{result['cash']:.2f}")
    print(f"期末持仓市值：{result['market_value']:.2f}")
    print(f"已实现盈亏：{result['realized_pnl']:.2f}")
    print(f"未实现盈亏：{result['unrealized_pnl']:.2f}")
    if result["pnl_pct"] is not None:
        print(f"总盈亏：{result['total_pnl']:.2f} ({result['pnl_pct']:.2f}%)")
    else:
        print(f"总盈亏：{result['total_pnl']:.2f}")

    print("\n=== 已实现盈亏明细（清仓标的）===")
    if result["realized_closed"]:
        for c in result["realized_closed"]:
            pct = f"{c['pnl_pct']:.2f}%" if c["pnl_pct"] is not None else "N/A"
            print(f"  {c['symbol']:<8} {c['name']:<8} 买均 {c['buy_avg']:.3f} → "
                  f"卖均 {c['sell_avg']:.3f}  盈亏 {c['pnl']:>8.2f} ({pct})")
    else:
        print("  （无清仓交易）")

    print("\n=== 期末持仓（未实现盈亏）===")
    if result["positions"]:
        for sym, p in sorted(result["positions"].items()):
            print(f"  {sym:<8} {p['qty']:>5} 股  成本 {p['cost_price']:.3f}  "
                  f"现价 {p['last_price']:.3f}  盈亏 {p['pnl']:>8.2f} ({p['pnl_pct']:.2f}%)")
    else:
        print("  （空仓）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

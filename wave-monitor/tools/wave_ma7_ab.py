#!/usr/bin/env python3
"""风控退出 A/B 对照：MA7 确认一根 开/关（其余优先级链完全一致）。

目的
----
用**真实 sell_rules.evaluate_risk() 优先级链**隔离「MA7 确认一根」对收益的净影响。
两种策略都跑完整 R4 > R2 > R3 > R1 优先级，唯一变量是第 5 条 MA7 确认一根：

  策略 A（关）  ma7_confirm=False —— 只走 R4>R2>R3>R1，MA7 下穿不触发卖出
  策略 B（开）  ma7_confirm=True  —— R4>R2>R3>R1>MA7确认一根（当前实盘口径）

两策略喂**完全相同**的买入事件与 RiskContext，仅 SellConfig.ma7_confirm 不同，
因此买入序列不会像旧版那样被卖出时点带偏——这才是干净的单变量对照。

资金模型与 wave_two_week_pnl.py 一致（按需注入、回笼留存、从零空仓）。
真隔离：临时目录账本，不碰真实 data/。

用法
----
    .venv/bin/python tools/wave_ma7_ab.py --start 2026-11-23 --end 2026-12-04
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
    return day.weekday() < 5


def collect_events(cfg: dict, start: str, end: str,
                   logger: logging.Logger) -> list[dict]:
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
                })
    events.sort(key=lambda x: (x["bar_time"], x["code"]))
    logger.info("窗口 %s~%s 共 %d 根 K 线事件", start, end, len(events))
    return events


def _preclose_ok(symbol: str, hhmm: str, sell_cfg: SellConfig) -> bool:
    market = market_of(symbol)
    total = MARKET_CLOSE_MINUTES.get(market, MARKET_CLOSE_MINUTES["cn"])
    minutes = int(hhmm[:2]) * 60 + int(hhmm[3:5])
    start = total - sell_cfg.preclose_minutes
    return start <= minutes <= total


def replay(cfg: dict, events: list[dict], ma7_confirm: bool,
           logger: logging.Logger) -> dict:
    """按需投入回放，复用真实 evaluate_risk；仅 ma7_confirm 开关不同。"""
    trader_cfg = cfg.get("trade") or {}
    # 唯一变量：ma7_confirm
    sell_cfg = SellConfig.from_config(cfg)
    sell_cfg = SellConfig(**{**sell_cfg.__dict__, "ma7_confirm": ma7_confirm})
    tmp = tempfile.TemporaryDirectory(prefix=f"wave-ma7-ab-{'B' if ma7_confirm else 'A'}-")
    store = OrderStore(data_dir=Path(tmp.name))
    acc = Account(initial_cash=0.0, cash=0.0, positions={})
    broker = PaperBroker(acc, store, fee_cfg=trader_cfg.get("fee") or {}, logger=logger)

    names = {str(s["code"]): str(s.get("name") or s["code"])
             for s in (cfg.get("symbols") or []) if isinstance(s, dict)}
    invested = 0.0
    fills_all: list[dict] = []
    sell_stats: dict[str, int] = {}
    last_day: str | None = None
    buy_date: dict[str, str] = {}
    peak_price: dict[str, float] = {}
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

        # BUY：两策略完全相同的买入逻辑
        if ev["buy"]:
            if not _can_buy(acc, store, trader_cfg, code, day):
                continue
            qty = _buy_qty(trader_cfg, code, ev["close"])
            need = round(qty * ev["close"] * (1 + float(
                (trader_cfg.get("fee") or {}).get("commission_rate", 0.0003))), 2)
            if acc.cash < need:
                inject = round(need - acc.cash, 2)
                acc.cash = round(acc.cash + inject, 2)
                invested = round(invested + inject, 2)
            order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                          limit_price=ev["close"], created_at=ev["bar_time"] + ":00",
                          bar_time=ev["bar_time"], period=period,
                          signal_price=ev["close"],
                          idem_key=f"{code}|{period}|{ev['bar_time']}|BUY",
                          note=f"MA7-AB-{'B' if ma7_confirm else 'A'}")
            broker.submit(order)
            fee = broker._fee(Side.BUY, ev["close"] * qty, code)
            broker.apply_fill(order, Fill(True, price=ev["close"], fee=fee),
                              filled_at=ev["bar_time"] + ":00")
            store.append(order)
            buy_date[code] = day
            peak_price[code] = ev["close"]
            fills_all.append({"symbol": code, "name": names.get(code, code),
                              "side": "BUY", "qty": qty, "price": ev["close"],
                              "fee": fee, "at": order.filled_at})
            continue

        if ev["cross_down"]:
            pending_ma7[code] = True

        if pos is None or pos.qty <= 0:
            continue

        live = ev["close"]
        cost = pos.cost_price
        if peak_price.get(code, 0) <= 0:
            peak_price[code] = max(cost, live)
        if live > peak_price.get(code, 0):
            peak_price[code] = live

        ma7_pending = pending_ma7.get(code, False) and sell_cfg.ma7_confirm
        ma7_current = ev["ma7"] if ev["ma7"] is not None else 0.0
        held_days = trading_days_since(
            buy_date.get(code), date.fromisoformat(day),
            lambda d, m=market_of(code): _is_open(d, m))

        ctx = RiskContext(
            symbol=code, live=live, cost_price=cost, qty=pos.qty,
            available=pos.available, scan_signal=None,
            is_preclose=_preclose_ok(code, ev["hhmm"], sell_cfg),
            buy_price_today=None, buy_qty_today=0,
            market=market_of(code), buy_date=buy_date.get(code),
            peak_price=peak_price.get(code, 0.0), held_trading_days=held_days,
            ma7_pending=ma7_pending, ma7_current=ma7_current,
        )
        decision = evaluate_risk(ctx, sell_cfg)
        if decision is None:
            continue

        avail = pos.available
        if avail <= 0:
            continue
        sell_stats[decision.source] = sell_stats.get(decision.source, 0) + 1
        order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                      limit_price=live, created_at=ev["bar_time"] + ":00",
                      bar_time=ev["bar_time"], period=period,
                      signal_price=live,
                      idem_key=f"{code}|{period}|{ev['bar_time']}|SELL",
                      note=f"MA7-AB-{decision.source}")
        broker.submit(order)
        fee = broker._fee(Side.SELL, live * avail, code)
        broker.apply_fill(order, Fill(True, price=live, fee=fee),
                          filled_at=ev["bar_time"] + ":00")
        store.append(order)
        fills_all.append({"symbol": code, "name": names.get(code, code),
                          "side": "SELL", "qty": avail, "price": live,
                          "fee": fee, "at": order.filled_at})
        if pos.qty <= 0:
            buy_date.pop(code, None)
            peak_price.pop(code, None)
            pending_ma7.pop(code, None)
        else:
            pending_ma7.pop(code, None)

    if last_day is not None:
        settle_all()

    rz = _realized(store, names)
    unrealized = round(sum((p.market_value - p.cost_value)
                           for p in acc.positions.values()), 2)
    total_pnl = round(rz["closed_pnl"] + unrealized, 2)
    tmp.cleanup()
    return {
        "strategy": "B:确认一根开" if ma7_confirm else "A:确认一根关",
        "buys": sum(1 for f in fills_all if f["side"] == "BUY"),
        "sells": sum(1 for f in fills_all if f["side"] == "SELL"),
        "invested": round(invested, 2),
        "cash": acc.cash, "market_value": acc.market_value,
        "realized_pnl": rz["closed_pnl"], "unrealized": unrealized,
        "total_pnl": total_pnl,
        "pnl_pct": round(total_pnl / invested * 100, 2) if invested > 0 else None,
        "closed": rz["closed"], "sell_stats": sell_stats,
        "positions": {k: v.to_dict() for k, v in acc.positions.items()},
    }


def _realized(store: OrderStore, names: dict[str, str]) -> dict:
    book: dict[str, dict] = {}
    for o in sorted(store.latest_states().values(),
                    key=lambda x: (x.filled_at or x.created_at)):
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        b = book.setdefault(o.symbol, {
            "qty": 0, "cost_total": 0.0, "buy_qty": 0, "buy_cost": 0.0,
            "sell_qty": 0, "sell_net": 0.0, "pnl": 0.0, "last_sell": ""})
        at = o.filled_at or o.created_at
        if o.side == Side.BUY:
            b["qty"] += o.filled_qty
            b["cost_total"] += o.notional + o.fee
            b["buy_qty"] += o.filled_qty
            b["buy_cost"] += o.notional + o.fee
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
    for sym, b in book.items():
        if b["sell_qty"] <= 0 or b["qty"] > 0:
            continue
        closed.append({
            "symbol": sym, "name": names.get(sym, sym),
            "pnl": round(b["pnl"], 2), "last_sell": b["last_sell"][:10]})
    closed.sort(key=lambda x: x["last_sell"], reverse=True)
    return {"closed": closed, "closed_pnl": round(sum(x["pnl"] for x in closed), 2)}


def main() -> int:
    ap = argparse.ArgumentParser(description="风控退出 A/B：MA7 确认一根 开/关")
    ap.add_argument("--start", default=(datetime.now() - timedelta(days=14)).strftime(DAILY_FMT))
    ap.add_argument("--end", default=datetime.now().strftime(DAILY_FMT))
    ap.add_argument("--config", default=str(PROJECT_DIR / "config.yaml"))
    args = ap.parse_args()

    logging.basicConfig(level=logging.WARNING)
    logger = logging.getLogger("ma7_ab")
    cfg = load_config(args.config)
    events = collect_events(cfg, args.start, args.end, logger)

    a = replay(cfg, events, ma7_confirm=False, logger=logger)
    b = replay(cfg, events, ma7_confirm=True, logger=logger)

    print(f"\n=== MA7 确认一根 A/B（{args.start} ~ {args.end}，同一批买入）===")
    print(f"{'指标':<14} {'A 关(仅R4R2R3R1)':>18} {'B 开(+MA7确认)':>18} {'差异(B-A)':>14}")
    rows = [
        ("买入笔数", a["buys"], b["buys"]),
        ("卖出笔数", a["sells"], b["sells"]),
        ("累计投入", a["invested"], b["invested"]),
        ("已实现盈亏", a["realized_pnl"], b["realized_pnl"]),
        ("未实现盈亏", a["unrealized"], b["unrealized"]),
        ("总盈亏", a["total_pnl"], b["total_pnl"]),
        ("总盈亏率%", a["pnl_pct"], b["pnl_pct"]),
    ]
    for label, va, vb in rows:
        diff = (vb - va) if isinstance(va, (int, float)) and isinstance(vb, (int, float)) else ""
        print(f"{label:<14} {va:>18,.2f} {vb:>18,.2f} {diff:>14,.2f}")

    print("\n=== 卖出原因分布（source 计数）===")
    sources = sorted(set(a["sell_stats"]) | set(b["sell_stats"]))
    print(f"{'source':<12} {'A 关':>6} {'B 开':>6}")
    for s in sources:
        print(f"{s:<12} {a['sell_stats'].get(s,0):>6} {b['sell_stats'].get(s,0):>6}")

    print("\n=== 清仓标的盈亏对照（差异标的）===")
    a_map = {c["symbol"]: c["pnl"] for c in a["closed"]}
    b_map = {c["symbol"]: c["pnl"] for c in b["closed"]}
    diffs = [(s, a_map.get(s, 0.0), b_map.get(s, 0.0))
             for s in sorted(set(a_map) | set(b_map))]
    diffs.sort(key=lambda x: abs(x[2] - x[1]), reverse=True)
    for s, pa, pb in diffs:
        d = pb - pa
        if abs(d) >= 1.0:
            print(f"  {s:<8} A {pa:>9.2f}  B {pb:>9.2f}  差 {d:>+9.2f}")

    print("\n=== 期末持仓对照 ===")
    print(f"A 关：{list(a['positions'].keys())}")
    print(f"B 开：{list(b['positions'].keys())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

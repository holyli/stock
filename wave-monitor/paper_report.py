"""模拟盘摘要计算（供扫描看板与成交通知使用）。

口径（2026-12-02 用户重定）：
- **不设本金上限**，买入不做资金校验
- **投入 = Σ买入金额(含费)，只增不减**——代表历史上投入股票账户的总金额，
  卖出不会让这个数字变小（用户 2026-12-02 明确）
- **盈亏 = 持仓市值 + Σ卖出回笼 − 投入**（含已实现 + 未实现）
- 盈亏比例 = 盈亏 ÷ 投入；投入为 0（从未买入）时不计算
- 区间收益 = 当前净值 ÷ N 天前净值 − 1，净值 = 1 + 盈亏/投入；历史不足显示「数据不足」
"""

from __future__ import annotations

from datetime import datetime, timedelta

from broker import OrderStatus, Side
from order_store import OrderStore
from utils import PROJECT_DIR

PERIODS = [("week", "近一周", 7), ("month", "近一月", 30), ("year", "近一年", 365)]


def _period_return(daily: list[dict], days: int, current_nv: float) -> float | None:
    if not daily:
        return None
    target = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    candidates = [r for r in daily if str(r.get("date", "")) <= target]
    if not candidates:
        return None
    base = float(candidates[-1].get("net_value") or 0)
    if base <= 0:
        return None
    return (current_nv / base - 1) * 100


def flows(store: OrderStore) -> dict:
    """从订单流水汇总买入/卖出金额与净投入。"""
    buy_amt = sell_amt = 0.0
    for o in store.latest_states().values():
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        if o.side == Side.BUY:
            buy_amt += o.notional + o.fee      # 花出去的钱（含手续费）
        else:
            sell_amt += o.notional - o.fee     # 收回来的钱（扣手续费）
    return {
        "buy_amount": round(buy_amt, 2),
        "sell_amount": round(sell_amt, 2),
        # 投入 = 累计买入，只增不减；卖出回笼不冲减它
        "invested": round(buy_amt, 2),
    }


def _symbol_names() -> dict[str, str]:
    """code → 中文名，取不到就空。"""
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        return {str(x["code"]): str(x.get("name") or x["code"])
                for x in (cfg.get("symbols") or []) if isinstance(x, dict)}
    except (OSError, ValueError, TypeError):
        return {}


def realized(store: OrderStore | None = None) -> dict:
    """按标的汇总结算：已实现盈亏 + 是否已完全清仓。

    口径与账户成本一致——**加权平均成本、买入费计入成本、卖出费冲减收入**：
      cost_total += 成交额 + 费   （买入）
      cost_total -= 均价 × 卖出量 （卖出，均价 = 卖前 cost_total / 卖前持仓）
      已实现盈亏  = 卖出成交额 − 卖出费 − 均价 × 卖出量
    """
    store = store or OrderStore()
    names = _symbol_names()
    book: dict[str, dict] = {}
    for o in sorted(store.latest_states().values(),
                    key=lambda x: (x.filled_at or x.created_at)):
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        b = book.setdefault(o.symbol, {
            "symbol": o.symbol, "qty": 0, "cost_total": 0.0,
            "buy_qty": 0, "buy_cost": 0.0,
            "sell_qty": 0, "sell_net": 0.0, "pnl": 0.0,
            "first_buy": "", "last_sell": "", "sells": 0})
        at = o.filled_at or o.created_at
        if o.side == Side.BUY:
            b["qty"] += o.filled_qty
            b["cost_total"] += o.notional + o.fee
            b["buy_qty"] += o.filled_qty
            b["buy_cost"] += o.notional + o.fee
            b["first_buy"] = b["first_buy"] or at
        else:
            if b["qty"] <= 0:          # 无持仓的卖单不参与成本核算
                continue
            avg = b["cost_total"] / b["qty"]
            sold = min(o.filled_qty, b["qty"])
            b["qty"] -= sold
            b["cost_total"] -= avg * sold
            b["sell_qty"] += sold
            b["sell_net"] += o.notional - o.fee
            b["pnl"] += o.notional - o.fee - avg * sold
            b["last_sell"] = at
            b["sells"] += 1
            if b["qty"] <= 1e-9:
                b["qty"], b["cost_total"] = 0, 0.0

    closed, partial = [], []
    for b in book.values():
        if b["sells"] <= 0:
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
            "first_buy_at": b["first_buy"], "last_sell_at": b["last_sell"],
            "remain": b["qty"],
        }
        out["pnl_pct"] = round(out["pnl"] / out["basis"] * 100, 2) if out["basis"] else None
        (closed if b["qty"] <= 0 else partial).append(out)
    closed.sort(key=lambda x: x["last_sell_at"], reverse=True)
    return {
        "closed": closed,
        "partial": partial,
        "closed_pnl": round(sum(x["pnl"] for x in closed), 2),
        "partial_pnl": round(sum(x["pnl"] for x in partial), 2),
    }


def summary(store: OrderStore | None = None) -> dict:
    """返回看板/通知需要的全部模拟盘数据。"""
    store = store or OrderStore()
    acc = store.load_account()
    f = flows(store)
    invested = f["invested"]
    mv = acc.market_value
    # 盈亏 = 持仓市值 + 已回笼现金 − 累计买入
    pnl = round(mv + f["sell_amount"] - invested, 2)
    pnl_pct = round(pnl / invested * 100, 2) if invested > 0 else None
    net_value = round(1 + pnl / invested, 6) if invested > 0 else 1.0
    ratio = round(mv / invested * 100, 2) if invested > 0 else 0.0

    periods = [{"key": key, "label": label,
                "value": _period_return(store.daily_equity(), days, net_value)}
               for key, label, days in PERIODS]

    names = _symbol_names()
    positions = [{
        "symbol": pos.symbol, "name": names.get(pos.symbol, pos.symbol),
        "qty": pos.qty, "available": pos.available,
        "cost": pos.cost_price, "price": pos.last_price,
        "value": pos.market_value, "pnl": pos.pnl, "pnl_pct": pos.pnl_pct,
    } for pos in sorted(acc.positions.values(), key=lambda p: p.symbol)]

    today = datetime.now().strftime("%Y-%m-%d")
    orders = [{
        "time": o.created_at[11:16],
        "side": o.side.value,
        "symbol": o.symbol,
        "qty": o.filled_qty or o.qty,
        "price": o.filled_price,
        "fee": o.fee,
        "status": o.status.value,
        "note": o.note,
    } for o in store.latest_states(today).values()]

    rz = realized(store)

    return {
        "invested": invested,
        "buy_amount": f["buy_amount"],
        "sell_amount": f["sell_amount"],
        "market_value": mv,
        "position_ratio": ratio,
        "pnl": pnl,
        "pnl_pct": pnl_pct,
        "net_value": net_value,
        "periods": periods,
        "positions": positions,
        "closed": rz["closed"],
        "closed_pnl": rz["closed_pnl"],
        "partial": rz["partial"],
        "partial_pnl": rz["partial_pnl"],
        "today_orders": sorted(orders, key=lambda x: x["time"]),
    }

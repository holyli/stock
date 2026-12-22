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

from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta

from domains.matching.broker import OrderStatus, Side
from domains.order_exec.order_store import OrderStore
from domains.common.utils import PROJECT_DIR

PERIODS = [("week", "近一周", 7), ("month", "近一月", 30), ("year", "近一年", 365)]


def _replay_net_values(store: OrderStore,
                       closes: dict[str, dict[str, float]],
                       as_of: date | None = None) -> dict[str, float]:
    """按订单流 + 日线收盘回算历史每日净值。

    与 ``summary()`` 的净值口径一致：invested = 本金 + 注入；
    net_value = (cash_sim + 持仓市值) / invested。快照缺失时用于区间收益。
    早于首笔订单的日期不输出（近一年因此仍显示「数据不足」）。
    """
    ordered = sorted(
        (((o.filled_at or o.created_at or "")[:10],
          o.filled_at or o.created_at or "", o)
         for o in store.latest_states().values()
         if o.status == OrderStatus.FILLED and o.filled_qty > 0),
        key=lambda t: (t[0], t[1]))
    ordered = [t for t in ordered if t[0]]
    if not ordered:
        return {}
    first = min(t[0] for t in ordered)
    cutoff = as_of.isoformat() if as_of else "9999-12-31"
    dates = set()
    for series in closes.values():
        dates.update(d for d in series if first <= d <= cutoff)
    dates.update(d for d, _, _ in ordered if d <= cutoff)
    if not dates:
        return {}

    base = _real_initial_cash(store)     # 真实本金（注入制的权益基准）
    cash = base
    injection = 0.0
    qty: dict[str, int] = {}
    out: dict[str, float] = {}
    idx = 0
    for d in sorted(dates):
        while idx < len(ordered) and ordered[idx][0] <= d:
            o = ordered[idx][2]
            if o.side == Side.BUY:
                need = o.notional + o.fee
                if cash < need:           # 与 flows() 一致：不足则注入补足
                    injection += round(need - cash, 2)
                    cash = 0.0
                else:
                    cash = round(cash - need, 2)
                qty[o.symbol] = qty.get(o.symbol, 0) + o.filled_qty
            else:
                cash = round(cash + o.notional - o.fee, 2)
                qty[o.symbol] = max(0, qty.get(o.symbol, 0) - o.filled_qty)
            idx += 1
        invested = base + injection
        if invested <= 0:
            continue
        mv = 0.0
        missing = False
        for sym, n in qty.items():
            if n <= 0:
                continue
            series = closes.get(sym) or {}
            earlier = [x for x in series if x <= d]
            if not earlier:
                missing = True
                continue
            mv += n * float(series[max(earlier)])
        if missing:                        # 有持仓却取不到价 → 该日不可靠
            continue
        out[d] = round(1 + (cash + mv - invested) / invested, 6)
    return out


def _period_return(daily: list[dict], days: int, current_nv: float,
                   history: dict[str, float] | None = None) -> float | None:
    """区间收益：优先用净值快照，快照不足时回退到回算的历史净值。"""
    target = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    base = None
    if daily:
        candidates = [r for r in daily if str(r.get("date", "")) <= target]
        if candidates:
            v = float(candidates[-1].get("net_value") or 0)
            if v > 0:
                base = v
    if base is None and history:
        earlier = sorted(d for d in history if d <= target)
        if earlier:
            v = float(history[earlier[-1]])
            if v > 0:
                base = v
    if base is None:
        return None
    return (current_nv / base - 1) * 100


def _real_initial_cash(store: OrderStore) -> float:
    """读账本文件里的真实本金。

    不能走 load_account()——它默认 initial_cash=0.0，会把文件里的本金
    覆盖成 0，导致"本金+注入"口径少算一笔本金、盈亏虚增。
    """
    try:
        import json as _json
        raw = _json.loads(store.account_path.read_text(encoding="utf-8"))
        return float(raw.get("initial_cash") or 0.0)
    except (OSError, ValueError):
        return 0.0


def flows(store: OrderStore) -> dict:
    """从订单流水汇总买入/卖出金额、净投入与追加注入。

    口径（2026-12-08 用户重定「总投入」）：
    - **总投入 = 本金 + 余额不足时的追加注入之和**（卖出回笼的钱可用于后续
      买入，不计入新增投入）。同笔资金反复周转不再被累计买入重复计入。
    - cash_sim 按订单流重放模拟现金：买入时若 cash < need，把差额记为 injection
      并把 cash 补到刚好够；卖出回笼加回。期末 cash_sim ≥ 0，且
      cash_sim = 账本 cash + injection（注入的钱没真进账本，是"假设补足"）。
    """
    buy_amt = sell_amt = injection = 0.0
    base_cash = _real_initial_cash(store)
    cash_sim = base_cash
    for o in store.latest_states().values():
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        if o.side == Side.BUY:
            buy_amt += o.notional + o.fee      # 花出去的钱（含手续费）
            need = o.notional + o.fee
            if cash_sim < need:
                inject = round(need - cash_sim, 2)
                injection += inject
                cash_sim = 0.0
            else:
                cash_sim = round(cash_sim - need, 2)
        else:
            sell_amt += o.notional - o.fee     # 收回来的钱（扣手续费）
            cash_sim = round(cash_sim + o.notional - o.fee, 2)
    return {
        "buy_amount": round(buy_amt, 2),
        "sell_amount": round(sell_amt, 2),
        # 旧字段（累计买入）：净值曲线快照 trade_engine 仍在用，保持兼容
        "invested": round(buy_amt, 2),
        # 新口径：总投入 = 本金 + 余额不足追加注入
        "injection": round(injection, 2),
        "total_invested": round(base_cash + injection, 2),
        # 真实本金（供 trade_engine 计算注入制 pnl = cash+mv−本金）
        "base_cash": round(base_cash, 2),
        # 模拟现金（注入制重放，≥0）：= 账本 cash + injection
        "cash_sim": round(cash_sim, 2),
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


def _avg_hold_days(buys: list[str], sells: list[str]) -> float | None:
    """所有「买入 → 之后卖出」配对持有天数的算术平均（自然日，含首尾）。

    只按时点先后配对，不按股数加权；日期无法解析的配对跳过，无有效配对返回 None。
    """
    total = 0
    pairs = 0
    for sell in sells:
        if not sell:
            continue
        try:
            d1 = date.fromisoformat(str(sell)[:10]).toordinal()
        except (ValueError, TypeError):
            continue
        for buy in buys:
            if not buy or str(buy) > str(sell):
                continue
            try:
                d0 = date.fromisoformat(str(buy)[:10]).toordinal()
            except (ValueError, TypeError):
                continue
            total += max(d1 - d0 + 1, 1)
            pairs += 1
    return round(total / pairs, 1) if pairs else None


def current_holding_days(store: OrderStore | None = None,
                         as_of: date | None = None) -> dict[str, int]:
    """当前持仓周期最早买入日距 as_of 的自然日数（含首尾）。

    按订单流重放：清仓（持仓归零）后重新买入视为新周期，起点重置；
    部分卖出不重置。as_of 默认今天，仅用于测试注入日期。
    """
    store = store or OrderStore()
    as_of = as_of or datetime.now().date()
    qty: dict[str, int] = {}
    first: dict[str, str] = {}
    for o in sorted(store.latest_states().values(),
                    key=lambda x: (x.filled_at or x.created_at)):
        if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
            continue
        at = o.filled_at or o.created_at
        sym = o.symbol
        held = qty.get(sym, 0)
        if o.side == Side.BUY:
            if held <= 0:
                first[sym] = at
            qty[sym] = held + o.filled_qty
        else:
            left = max(0, held - o.filled_qty)
            qty[sym] = left
            if left == 0:
                first.pop(sym, None)

    out: dict[str, int] = {}
    for sym, at in first.items():
        if qty.get(sym, 0) <= 0 or not at:
            continue
        try:
            d0 = date.fromisoformat(str(at)[:10]).toordinal()
        except (ValueError, TypeError):
            continue
        out[sym] = max(as_of.toordinal() - d0 + 1, 1)
    return out


def _filled_orders(store: OrderStore) -> list:
    """已成交且股数 > 0 的订单，按成交时点排序（与 realized() 同口径）。"""
    return sorted(
        (o for o in store.latest_states().values()
         if o.status == OrderStatus.FILLED and o.filled_qty > 0),
        key=lambda x: (x.filled_at or x.created_at),
    )


def _daily_realized(orders: list) -> dict[str, dict]:
    """按卖出成交日汇总已实现盈亏（加权平均成本，与 realized() 一致）。"""
    book: dict[str, dict] = {}
    by: dict[str, dict] = {}
    for o in orders:
        at = o.filled_at or o.created_at
        if not at:
            continue
        d = at[:10]
        b = book.setdefault(o.symbol, {"qty": 0, "cost": 0.0})
        if o.side == Side.BUY:
            b["qty"] += o.filled_qty
            b["cost"] += o.notional + o.fee
            continue
        if b["qty"] <= 0:          # 无持仓的卖单不参与成本核算
            continue
        avg = b["cost"] / b["qty"]
        sold = min(o.filled_qty, b["qty"])
        rec = by.setdefault(d, {"pnl": 0.0, "sells": 0})
        rec["pnl"] += o.notional - o.fee - avg * sold
        rec["sells"] += 1
        b["qty"] -= sold
        b["cost"] -= avg * sold
        if b["qty"] <= 1e-9:
            b["qty"], b["cost"] = 0, 0.0
    return {d: {"pnl": round(v["pnl"], 2), "sells": v["sells"]}
            for d, v in by.items()}


def _daily_batches(orders: list) -> dict[str, dict]:
    """按订单流重放持仓批次，输出每日结束时的快照。

    每个批次 `[买入日, 股数, 含费买入价]`；买入价 = `(notional+fee)/filled_qty`。
    卖出按 FIFO 匹配批次，卖出净价 = `(notional-fee)/filled_qty`；一笔卖出可能
    跨多个批次，但卖出笔数按有效卖单计 1 次。返回：
    `{date: {"lots": {sym: [(buy_date, qty, price), ...]},
             "sells": [(sym, qty, sell_price, buy_date, buy_price), ...],
             "sell_count": int}}`。
    """
    lots: dict[str, list[list]] = {}
    sell_by_day: dict[str, list] = {}
    count_by_day: dict[str, int] = {}
    snap: dict[str, dict] = {}
    for o in orders:
        at = o.filled_at or o.created_at
        if not at:
            continue
        d = at[:10]
        book = lots.setdefault(o.symbol, [])
        if o.side == Side.BUY:
            px = (o.notional + o.fee) / o.filled_qty if o.filled_qty else 0.0
            book.append([d, o.filled_qty, px])
        else:
            px = (o.notional - o.fee) / o.filled_qty if o.filled_qty else 0.0
            remain = o.filled_qty
            rec = sell_by_day.setdefault(d, [])
            matched = False
            for lot in book:
                if remain <= 0:
                    break
                take = min(remain, lot[1])
                rec.append((o.symbol, take, px, lot[0], lot[2]))
                lot[1] -= take
                remain -= take
                matched = True
            book[:] = [x for x in book if x[1] > 1e-9]
            if matched:
                count_by_day[d] = count_by_day.get(d, 0) + 1
        snap[d] = {
            "lots": {s: [(x[0], x[1], x[2]) for x in v if x[1] > 1e-9]
                     for s, v in lots.items() if v},
            "sells": list(sell_by_day.get(d, ())),
            "sell_count": count_by_day.get(d, 0),
        }
    return snap


def _daily_float(dates: list[str], batches: dict[str, dict],
                 closes: dict[str, dict[str, float]],
                 today_prices: dict[str, float], as_of: date
                 ) -> tuple[dict[str, float | None], dict[str, tuple[float, int] | None]]:
    """按批次算每日持仓浮动与当日卖出盈亏。

    隔夜批次基准为昨收，当日买入批次基准为含费买入价；卖出同理。
    当日价用 today_prices，历史用缓存 close。返回 (浮动, (已实现, 卖出笔数))。
    """
    batch_dates = sorted(batches)
    sym_dates = {s: sorted(m) for s, m in closes.items()}
    today = as_of.isoformat()
    fl: dict[str, float | None] = {}
    rz: dict[str, tuple[float, int] | None] = {}
    for d in dates:
        idx = bisect_right(batch_dates, d) - 1
        rec = batches[batch_dates[idx]] if idx >= 0 else {
            "lots": {}, "sells": [], "sell_count": 0}

        def price_pair(sym: str) -> tuple[float, float] | None:
            """返回 (昨收, 当日价)；当日价缺失用昨收占位（无当日价则不更新盈亏）。"""
            series = closes.get(sym) or {}
            ds = sym_dates.get(sym) or []
            if not ds:
                return None
            if d == today and sym in today_prices:
                j = bisect_left(ds, d) - 1
                if j < 0:
                    return None
                return float(series[ds[j]]), float(today_prices[sym])
            if d not in series:
                return None
            j = ds.index(d)
            if j == 0:
                return None
            return float(series[ds[j - 1]]), float(series[d])

        # 持仓浮动：逐批次按买入日选基准价
        total = 0.0
        ok = not rec["lots"]            # 空仓日浮动为 0，不是数据不足
        for sym, lots in rec["lots"].items():
            pair = price_pair(sym)
            if pair is None:
                continue
            prev, cur = pair
            if prev <= 0:
                continue
            for buy_d, q, buy_px in lots:
                if q <= 0:
                    continue
                base = buy_px if buy_d == d else prev
                total += q * (cur - base)
                ok = True
        fl[d] = round(total, 2) if ok else None

        # 当日卖出盈亏：逐卖出批次按买入日选基准价。
        # 昨收只取 closes 中 < d 的最近收盘，不依赖当日价/当前持仓价——
        # 当日清仓卖出的标的已不在持仓里，且当日未收盘时无当日价，若走 price_pair
        # 会误判「数据不足」，把整笔卖出回退成 0（2026-12-22 修复）。
        def prev_close(sym: str) -> float | None:
            series = closes.get(sym) or {}
            ds = sym_dates.get(sym) or []
            j = bisect_left(ds, d) - 1
            return float(series[ds[j]]) if j >= 0 else None

        sell_total = 0.0
        sell_ok = not rec["sells"]
        for sym, q, sell_px, buy_d, buy_px in rec["sells"]:
            if buy_d == d:
                base = buy_px
            else:
                prev = prev_close(sym)
                if prev is None or prev <= 0:
                    continue
                base = prev
            sell_total += q * (sell_px - base)
            sell_ok = True
        rz[d] = (round(sell_total, 2), rec["sell_count"]) if sell_ok else None
    return fl, rz


def daily_pnl(store: OrderStore | None = None,
              closes: dict[str, dict[str, float]] | None = None,
              today_prices: dict[str, float] | None = None,
              as_of: date | None = None) -> dict[str, dict]:
    """按日返回已实现盈亏、卖出笔数、持仓浮盈亏与当日合计。

    - realized / sells（标题栏「已实现」）：加权平均成本口径，与 realized()
      累计口径一致，即 Σ（卖出净价 − 买入平均价）× 卖出股数。
    - float（持仓浮动）：按买入批次拆分，隔夜批次用昨收、当日买入批次用含费
      买入价作基准；当日买入不按整体涨幅起算。
    - total（当日合计）：账户净值日变动 = 持仓浮动 + 当日卖出批次盈亏
      （隔夜批次用昨收衔接、当日买入批次用含费买入价），跨日不重复。
    「已实现」与「当日合计」口径不同、分开展示，不要求相加相等（2026-12-22）。
    closes: {symbol: {date: close}}，来自本地日线缓存；today_prices: {symbol: price}，
    当日未收盘时用账户 last_price。价格缺失时浮动/合计为 None，不伪造 0。
    """
    store = store or OrderStore()
    as_of = as_of or datetime.now().date()
    orders = _filled_orders(store)
    batches = _daily_batches(orders)
    rd = _daily_realized(orders)
    dates = set(batches)
    for m in (closes or {}).values():
        dates |= set(m)
    dates.add(as_of.isoformat())
    fl, rz = _daily_float(sorted(dates), batches, closes or {},
                          today_prices or {}, as_of)
    out: dict[str, dict] = {}
    for d in sorted(dates):
        r = rd.get(d, {"pnl": 0.0, "sells": 0})
        batch = rz.get(d)
        batch_realized = batch[0] if batch else 0.0
        f = fl.get(d)
        out[d] = {
            "realized": r["pnl"], "sells": r["sells"],
            "float": f,
            "total": round(batch_realized + f, 2) if f is not None else None,
        }
    return out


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
            "first_buy": "", "last_sell": "", "sells": 0,
            "buy_dates": [], "sell_dates": []})
        at = o.filled_at or o.created_at
        if o.side == Side.BUY:
            b["qty"] += o.filled_qty
            b["cost_total"] += o.notional + o.fee
            b["buy_qty"] += o.filled_qty
            b["buy_cost"] += o.notional + o.fee
            b["first_buy"] = b["first_buy"] or at
            if at:
                b["buy_dates"].append(at)
        else:
            if b["qty"] <= 0:          # 无持仓的卖单不参与成本核算
                continue
            if at:
                b["sell_dates"].append(at)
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
            "avg_hold_days": _avg_hold_days(b["buy_dates"], b["sell_dates"]),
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


def summary(store: OrderStore | None = None,
            closes: dict[str, dict[str, float]] | None = None) -> dict:
    """返回看板/通知需要的全部模拟盘数据。

    总投入口径（2026-12-08 用户重定）：本金 + 余额不足追加注入，卖出回笼
    的钱可周转复用、不计入新增投入。pnl = 账户现金 + 市值 − 本金（注入额
    在"总权益 − 总投入"两侧抵消，故与注入金额无关）。
    ``closes`` 可选：传入时用订单流+日线回算历史净值补齐区间收益（快照优先）。
    """
    store = store or OrderStore()
    acc = store.load_account()
    f = flows(store)
    base_cash = _real_initial_cash(store)    # 真实本金（不走 load_account，防覆盖成0）
    invested = f["total_invested"]           # 看板总投入 = 本金 + 追加注入
    mv = acc.market_value
    # 盈亏 = 期末总权益(账本现金+市值) − 本金；注入制的注入额两侧抵消
    pnl = round(acc.cash + mv - base_cash, 2)
    pnl_pct = round(pnl / invested * 100, 2) if invested > 0 else None
    net_value = round(1 + pnl / invested, 6) if invested > 0 else 1.0
    ratio = round(mv / invested * 100, 2) if invested > 0 else 0.0

    daily = store.daily_equity()
    history = _replay_net_values(store, closes) if closes else None
    periods = [{"key": key, "label": label,
                "value": _period_return(daily, days, net_value, history)}
               for key, label, days in PERIODS]

    names = _symbol_names()
    hold_days = current_holding_days(store)
    # 老账本可能没有 Position.buy_date：回退到订单流最后一笔成交买单的日期。
    last_buy: dict[str, str] = {}
    for o in store.latest_states().values():
        if o.side == Side.BUY and o.status == OrderStatus.FILLED and o.filled_qty > 0:
            at = o.filled_at or o.created_at
            if at and at > last_buy.get(o.symbol, ""):
                last_buy[o.symbol] = at[:10]
    positions = [{
        "symbol": pos.symbol, "name": names.get(pos.symbol, pos.symbol),
        "qty": pos.qty, "available": pos.available,
        "cost": pos.cost_price, "price": pos.last_price,
        "value": pos.market_value, "pnl": pos.pnl, "pnl_pct": pos.pnl_pct,
        "last_buy": pos.buy_date or last_buy.get(pos.symbol, ""),
        "hold_days": hold_days.get(pos.symbol),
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

"""风控域：持仓退出卖单的判定与执行（R1~R4 + 信号卖点抑制）。

本文件是风控执行逻辑的**唯一实现**，供 TradeEngine 与重放脚本共用。
所有函数接收 eng（TradeEngine 实例），函数内一律通过 eng.xxx 访问
引擎状态——这样测试对 eng._after_close 等实例属性的打桩仍能命中。
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd

from domains.matching.broker import Order, OrderStatus, Side
from domains.common.utils import market_of, market_open_on, prev_trading_day
from domains.risk_exit.sell_rules import (RiskContext, evaluate_risk,
                                          trading_days_since)


def _risk_exits(eng, frames: dict) -> list[dict]:
    """持仓退出卖单的**执行层**：判定由 sell_rules.evaluate_risk 给出。

    四条规则（R4 高点回撤 8% / R2 累计亏损 6%，r2_enabled=false 时关闭 /
    R3 满 5 个交易日收益<3% / R1 收盘前 4%，含 A 股）全部集中在 sell_rules.py。本方法只准备上下文
    （实时价、当日买入均价、最近买点日、买点后峰值、持有交易日数、
    收盘前窗口、本轮信号）并执行：
    持续检查（2026-12-04 用户要求）：止损卖单**未收盘就每轮继续检查**，不受
    「同日只触发一次」限制——
      · 已成交 → 停止，不再重复卖；
      · 挂单中且挂单价仍可成交（≤ 现价）→ 保留原单继续等，只记一条日志；
      · 挂单中但价格已跌破挂单价 → 撤旧单，按最新价重挂（否则永远卖不掉）；
      · 已收盘 → 不再重挂，交给下一交易日的日切与新幂等键。
    幂等键仍为 `symbol|RISK|date`：四条是**替换**旧风控而非并存，同日共用
    一条记录槽，重挂不会产生新键；`source` 只在返回值与 reason 里区分来源。
    峰值与买点日回填在循环内累积，结束后统一 save_account 一次。
    """
    if not eng.enabled or eng.dry_run or not eng.account.positions:
        return []
    period = next(iter(frames), "m60")
    today = datetime.now().strftime("%Y-%m-%d")
    # 当日买入的加权均价：R1 以「当日买入点」为基准，不用摊薄成本
    buy_amt: dict[str, float] = {}
    buy_qty: dict[str, int] = {}
    for o in eng.store.latest_states(today).values():
        if o.side == Side.BUY and o.status == OrderStatus.FILLED:
            buy_amt[o.symbol] = buy_amt.get(o.symbol, 0.0) + o.notional + o.fee
            buy_qty[o.symbol] = buy_qty.get(o.symbol, 0) + o.filled_qty
    # 老账本缺 buy_date：从订单流水最近一笔已成交买单兜底（只查需要的标的）
    missing = {s for s, p in eng.account.positions.items() if not p.buy_date}
    last_buy_date: dict[str, str] = {}
    if missing:
        for o in eng.store.latest_states().values():
            if (o.side == Side.BUY and o.status == OrderStatus.FILLED
                    and o.symbol in missing):
                day = str(o.filled_at or o.created_at)[:10]
                if day and day > last_buy_date.get(o.symbol, ""):
                    last_buy_date[o.symbol] = day
    open_cache: dict[tuple[str, str], bool] = {}

    def is_open(day, market: str) -> bool:
        key = (market, day.isoformat())
        if key not in open_cache:
            open_cache[key] = market_open_on(day, market)
        return open_cache[key]

    out: list[dict] = []
    pos_changed = False

    for symbol, pos in list(eng.account.positions.items()):
        if pos.qty <= 0 or pos.cost_price <= 0:
            continue
        # 2026-12-09 用户改：卖点已由 on_signal 立即挂单（SELL 信号），
        # 风控不再重复处理该标的，避免「on_signal 卖 + 风控再卖」双重卖出。
        # 判断：本轮 scan_signal 为 SELL，且今日已有该标的 SELL 卖单
        #（非 RISK 幂等键、状态为挂单中或已成交）。
        if eng._scan_signals.get(symbol) == "SELL":
            if eng._has_today_sell_order(symbol, today):
                eng.logger.info(
                    "风控跳过 %s：卖点已由信号立即挂单（本轮 scan_signal=SELL）",
                    symbol)
                continue
        live = eng._live_prices({symbol}).get(symbol) or pos.last_price
        if live <= 0:
            continue
        market = market_of(symbol)
        buy_date = pos.buy_date or last_buy_date.get(symbol)
        if buy_date and not pos.buy_date:
            pos.buy_date = buy_date          # 回填，后续轮次不再查流水
            pos_changed = True
        held_days = 0
        if buy_date:
            # 峰值用每轮实时价采样；老持仓缺峰值时从恢复轮起算，不回溯历史高点
            if pos.peak_price <= 0:
                pos.peak_price = max(pos.cost_price, live)
                pos_changed = True
            if live > pos.peak_price:
                pos.peak_price = live
                pos_changed = True
            held_days = trading_days_since(
                buy_date, today, lambda d, m=market: is_open(d, m))

        # MA7 卖出模式（2026-12-07 用户改：m60=下穿即卖 / daily=确认一根）
        # immediate：当根 cross_down → 本轮立即判定（ma7_pending=True 视为本轮命中）
        # confirm  ：上根 cross_down + 本根 close < MA7 → 判定（默认）
        ma7_pending = False
        ma7_current = 0.0
        ma7_mode = eng.sell_cfg.ma7_mode_by_period.get(period, "confirm")
        if ma7_mode == "immediate":
            # 下穿即卖：当根 cross_down 且 close < MA7 → 本轮立即退出
            df = eng._df_of(frames, period, symbol)
            if df is not None and len(df) >= 1:
                curr_bar = df.iloc[-1]
                curr_cd = bool(curr_bar.get("cross_down", False))
                curr_close = float(curr_bar.get("close", 0.0))
                curr_ma7 = float(curr_bar.get("ma7", 0.0)) \
                    if pd.notna(curr_bar.get("ma7", float("nan"))) else 0.0
                if curr_cd and curr_close < curr_ma7:
                    ma7_pending = True
                    ma7_current = curr_ma7
        elif eng.sell_cfg.ma7_confirm:
            # 确认一根：上根 cross_down + 本根 close < MA7
            df = eng._df_of(frames, period, symbol)
            if df is not None and len(df) >= 2:
                prev_bar = df.iloc[-2]
                curr_bar = df.iloc[-1]
                prev_cd = bool(prev_bar.get("cross_down", False))
                curr_close = float(curr_bar.get("close", 0.0))
                curr_ma7 = float(curr_bar.get("ma7", 0.0)) \
                    if pd.notna(curr_bar.get("ma7", float("nan"))) else 0.0
                if prev_cd:
                    ma7_pending = True
                    ma7_current = curr_ma7

        # 「该不该卖 / 为什么卖 / 卖多少」全部交给 sell_rules.evaluate_risk；
        # 用实时价算浮亏，不用可能滞后的 pos.last_price
        ctx = RiskContext(
            symbol=symbol,
            live=live,
            cost_price=pos.cost_price,
            qty=pos.qty,
            available=pos.available,
            scan_signal=eng._scan_signals.get(symbol),
            is_preclose=eng._is_preclose(symbol),
            buy_price_today=(buy_amt[symbol] / buy_qty[symbol]
                             if symbol in buy_qty and buy_qty[symbol] > 0 else None),
            buy_qty_today=buy_qty.get(symbol, 0),
            market=market,
            buy_date=buy_date,
            peak_price=(pos.peak_price if buy_date else 0.0),
            # 上一交易日收盘价：R4 单日跌幅判定用（2026-12-22）。取不到返回 0，
            # 该分支自动跳过，不影响其余规则。
            prev_close=(eng._prev_close(symbol, today) if buy_date else 0.0),
            held_trading_days=held_days,
            ma7_pending=ma7_pending,
            ma7_current=ma7_current,
        )
        decision = evaluate_risk(ctx, eng.sell_cfg)
        if decision is None:
            continue
        reason = decision.reason

        # 以下为执行层：幂等、挂单持续检查、撤单重挂、提交订单
        idem = f"{symbol}|RISK|{today}"
        prev = eng.store.find_by_idem(idem)
        closed = eng._after_close(market_of(symbol))
        if prev is not None:
            # 已成交 → 今日风控任务完成
            if prev.status == OrderStatus.FILLED:
                continue
            # 挂单中：未收盘就持续检查，可成交则原样等待，卖不掉则按新价重挂
            if prev.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED,
                               OrderStatus.PARTIALLY_FILLED):
                if closed:
                    continue
                if prev.limit_price <= live:
                    eng.logger.warning(
                        "风控卖单 %s 仍在挂单中（%s）→ %d 股 @ %.3f，继续等待成交",
                        symbol, reason, prev.qty, prev.limit_price)
                    continue
                eng.broker.cancel(prev, "价格跌破挂单价，风控按最新价重挂")
                eng.store.append(prev)
                eng.logger.warning(
                    "风控卖单 %s 重挂：%.3f → 现价 %.3f（%s）",
                    symbol, prev.limit_price, live, reason)
            # CANCELLED / REJECTED / SKIPPED：收盘后不再补挂，否则允许重下
            elif closed:
                continue
        elif closed:
            # 收盘后才判定出止损：当天已无法成交，不制造挂不掉的废单
            eng.logger.warning("风控卖出 %s 已收盘，本轮不挂单：%s", symbol, reason)
            continue

        # 卖点优先（2026-12-09 用户改）：同一标的既有买又有卖在挂单时，
        # 以后产生的卖点为准，先前挂的买单取消——避免同标的多空单并存，
        # 卖点成交后资金/持仓相互打架。
        for o in eng.store.open_orders():
            if (o.symbol == symbol and o.side == Side.BUY
                    and o.status in (OrderStatus.SUBMITTED,
                                     OrderStatus.PARTIALLY_FILLED)):
                eng.broker.cancel(o, "卖点优先：同标的出现卖点，取消在挂买单")
                eng.store.append(o)
                eng.logger.warning(
                    "卖点优先：取消 %s 在挂买单 %d 股 @ %.3f（现挂卖单）",
                    symbol, o.qty, o.limit_price)

        price = round(live * (1 - eng.limit_pct),
                      3 if market_of(symbol) == "hk" else 2)
        order = Order(order_id="", symbol=symbol, side=Side.SELL,
                      qty=decision.qty, limit_price=price,
                      created_at=_now(),
                      bar_time=datetime.now().strftime("%Y-%m-%d %H:%M"),
                      period=period, signal_price=live, idem_key=idem,
                      risk_source=decision.source)  # 2026-12-22 看板标记来源
        order = eng.broker.submit(order)
        eng.store.append(order)
        if order.status == OrderStatus.SUBMITTED:
            eng.logger.warning("风控卖出 %s：%s → %d 股 @ %.3f",
                                symbol, reason, order.qty, order.limit_price)
            # 卖点原因即时推企微（2026-12-06 用户要求，简短说明）
            try:
                eng.notifier.send_risk_exit(
                    symbol, eng.names.get(symbol, ""), reason,
                    decision.source, order.qty, live, order.limit_price)
            except Exception as exc:  # noqa: BLE001 - 通知失败不影响卖出
                eng.logger.warning("风控卖点通知失败 %s: %s", symbol, exc)
            # 立即撮合：挂单价 = 现价 ×(1-limit_pct)，现价本就高于限价，
            # 真实市场必然成交——不再挂到下轮扫描（2026-12-08 用户方案 A+）
            if eng.match_instant and eng._try_fill_live(order, live):
                eng.logger.warning(
                    "风控卖出 %s 立即成交 %d 股 @ %.3f（实时价）",
                    symbol, order.filled_qty, order.filled_price)
            else:
                # 2026-12-10 用户口径：风控挂单后未成交 → 确保撮合定时器在跑
                eng._start_match_timer_if_needed()
            out.append({"symbol": symbol, "side": "SELL", "qty": order.qty,
                        "limit": order.limit_price, "reason": reason,
                        "source": decision.source})
        else:
            eng.logger.warning("风控卖出 %s 未提交（%s）：%s",
                                symbol, order.note, reason)
    if pos_changed:
        eng.store.save_account(eng.account)
    return out

# ------------------------------------------------------------ 跨日补单
#
# 2026-12-09 用户需求：
#   · 日线买卖点（B/S）收盘后产生 → 次日补单，否则没有挂单时机。
#   · m60 卖单当日未成交 → 收盘撤单，但既然产生了卖点，仍要尽可能
#     卖出止损 → 次日补单重挂。
#   · m60 买点未成交 → 次日不补（影响不大）。
# 本组方法供补单任务（--trade-only，9:45）调用：重挂昨日撤单的卖单。



def _has_today_sell_order(eng, symbol: str, today: str) -> bool:
    """该标的是否已有今日 SELL 卖单（挂单中或已成交，非 RISK 键）。

    用于 _risk_exits 判断「卖点已由 on_signal 立即挂单」时跳过风控，
    避免双重卖出。只看非 RISK 幂等键（symbol|period|bar_time|SELL）的卖单。
    """
    for o in eng.store.latest_states(today).values():
        if (o.symbol == symbol and o.side == Side.SELL
                and o.idem_key and "|RISK|" not in o.idem_key
                and o.status in (OrderStatus.SUBMITTED,
                                 OrderStatus.PARTIALLY_FILLED,
                                 OrderStatus.FILLED)):
            return True
    return False




def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

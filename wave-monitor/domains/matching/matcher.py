"""撮合域：把已挂单的订单用实时价/分钟线回溯判定成交、撤单重挂。

本文件是撮合逻辑的**唯一实现**，供 TradeEngine 与重放脚本共用。
所有函数接收 eng（TradeEngine 实例），函数内一律通过 eng.xxx 访问
引擎状态——这样测试对 eng._after_close 等实例属性的打桩仍能命中。
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime

import pandas as pd

from domains.matching.broker import Fill, Order, OrderStatus, Side
from domains.common.utils import market_of


def run_matcher(eng, dry: bool = False) -> dict:
    """只撮合挂单：返回 {fills, refills, cancels, requests, attempts}。

    dry=True 时全程只读（不 append、不 save、不推送），用于验收隔离性。
    """
    out: dict = {"fills": [], "refills": [], "cancels": [],
                 "requests": 0, "attempts": 0}
    if not eng.enabled or not eng.match_enabled or eng.dry_run:
        return out
    now = datetime.now()
    if not (eng.match_window[0] <= now.strftime("%H:%M") <= eng.match_window[1]):
        return out

    due = [o for o in eng.store.open_orders() if eng._due_for_match(o, now)]
    if not due:
        return out

    # 一次批量取价：挂单标的 ∪ 当前持仓（持仓也要刷市值），仍只 1 次请求
    symbols = {o.symbol for o in due} | set(eng.account.positions)
    eng._price_cache = None
    live_map = eng._live_prices(symbols)
    out["requests"] = 1 if live_map else 0
    if not live_map:
        return out

    for order in due:
        live = float(live_map.get(order.symbol) or 0)
        if live <= 0:
            continue
        closed = eng._after_close(market_of(order.symbol))
        out["attempts"] += 1
        if dry:
            hit = (live >= order.limit_price if order.side == Side.SELL
                   else live <= order.limit_price)
            eng.logger.info("[dry-run] 撮合判定 %s %s 限价 %.3f 现价 %.3f → %s",
                             order.symbol, order.side.value, order.limit_price,
                             live, "可成交" if hit else
                             ("收盘撤单" if closed else "继续等待"))
            continue

        # 下单前检查（2026-12-10 用户口径）：账本里遗留的跨日僵尸挂单与
        # 无持仓幽灵卖单一律撤单清除，不参与本轮撮合。
        if _purge_stale_or_ghost(eng, order):
            out["cancels"].append(order.order_id)
            continue

        order.match_attempts += 1
        order.last_match_at = now.strftime("%Y-%m-%d %H:%M:%S")

        if closed:
            eng.broker.cancel(order, "收盘仍未触及限价，撤单")
            eng.store.append(order)
            out["cancels"].append(order.order_id)
            eng.logger.info("撮合撤单 %s %s：收盘仍未成交",
                             order.symbol, order.side.value)
            continue

        if eng._try_fill_live(order, live):
            out["fills"].append({"symbol": order.symbol,
                                 "side": order.side.value,
                                 "qty": order.filled_qty,
                                 "price": order.filled_price,
                                 "at": order.filled_at})
            continue

        # 卖单已跌破挂单价 → 撤单按最新价重挂，否则永远卖不掉
        if order.side == Side.SELL and order.limit_price > live:
            if eng._refill_sell(order, live):
                out["refills"].append(order.order_id)
                continue
        # 没成交也没重挂：把尝试次数落库，否则 1/5 分钟节奏失效、每 tick 都撮
        eng.store.append(order)

    if out["fills"] or out["refills"] or out["cancels"]:
        eng._mark_prices({})
    return out



def _purge_stale_or_ghost(eng, order: Order) -> bool:
    """下单前检查：判定这笔挂单是否应当被撤单清除（2026-12-10 用户口径）。

    两条约束：
    1. **补单来源交易日校验**：挂单不是「上一交易日」或「今天」产生的
       （如回放脚本遗留的跨日僵尸单，11-25 挂、12-10 才被撮合唤醒）
       → 直接撤单，不做成交判定。正常合法的跨日单（昨 18:30 挂、今成交）
       created_at 是上一交易日，保留。
    2. **卖单持仓校验**：当前无持仓（或全部 T+1 冻结）的卖单 → 撤单，
       不挂单成交，避免凭空卖出虚增现金。

    返回 True 表示已撤单清除（调用方应跳过本轮撮合）。

    注意：dry_run 时不写账本，仅日志记录，返回 False（不拦截判定，
    保持只读验收时行为与旧版一致）。
    """
    if eng.dry_run:
        return False
    today_str = eng._today_str()
    prev_day = eng._prev_trading_day_str()
    created_day = str(order.created_at)[:10]

    # 约束一：非上一交易日/今天产生的挂单 → 僵尸单，清除
    if created_day not in (prev_day, today_str):
        eng.broker.cancel(order, "下单前检查：非上一交易日产生的挂单，清除")
        eng.store.append(order)
        eng.logger.warning(
            "下单前检查清除僵尸挂单 %s %s（created=%s，非上一交易日 %s）",
            order.symbol, order.side.value, created_day, prev_day)
        return True

    # 约束二：无持仓（含全部 T+1 冻结）的卖单 → 不挂单，清除
    if order.side == Side.SELL:
        pos = eng.account.positions.get(order.symbol)
        if pos is None or pos.available <= 0:
            eng.broker.cancel(order, "下单前检查：无持仓的卖单不挂单")
            eng.store.append(order)
            eng.logger.warning(
                "下单前检查清除无持仓卖单 %s（created=%s，available=%s）",
                order.symbol, created_day, pos.available if pos else 0)
            return True
    return False


def _due_for_match(eng, order: Order, now: datetime) -> bool:
    """这笔挂单此刻是否该撮合一次（2026-12-08 改为统一每 5 分钟）。

    统一节奏：交易时间内、只要有挂单，每 interval_seconds（默认 300s）
    尝试撮一次。唯一例外是「从未尝试过的单」（含跨日挂单：daily 标的
    18:30 挂、次日成交，attempts=0）在首个 tick 立即撮合。
    """
    attempts = max(0, int(order.match_attempts))
    if attempts == 0:
        # 跨日单（daily 18:30 挂、次日成交）年龄很大，首 tick 就该撮
        return True
    last = _parse_ts(order.last_match_at)
    if last is None:
        return True
    return (now - last).total_seconds() >= eng.match_interval



def _try_fill_live(eng, order: Order, live: float) -> bool:
    """用实时价判一次成交：卖单市价不低于限价、买单市价不高于限价即成交。

    成交价取实时价（对买卖双方都优于或等于限价），并标记 fill_source=quote。
    已成交/已撤单的订单直接返回 False —— apply_fill 自身没有幂等保护，
    重复成交必须靠这里挡住。
    """
    if order.status not in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED):
        return False
    if live <= 0 or order.limit_price <= 0:
        return False
    hit = (live >= order.limit_price if order.side == Side.SELL
           else live <= order.limit_price)
    if not hit:
        return False
    fee = eng.broker._fee(order.side, live * order.qty, order.symbol)
    order.fill_source = "quote"
    eng.broker.apply_fill(order, Fill(True, price=live, fee=fee),
                           filled_at=_now())
    eng.store.append(order)
    eng._notify(order)
    return True



def _refill_sell(eng, order: Order, live: float) -> bool:
    """卖单跌破挂单价 → 撤旧单、按最新价重挂（同一 order_id 续用）。

    重挂次数受 match.max_refill 限制：matcher 每分钟跑，下跌行情若不设上限
    会每分钟重挂一次，订单行数与请求量双爆。
    """
    if order.side != Side.SELL:
        return False
    if order.refill_count >= eng.match_max_refill:
        eng.logger.info("撮合重挂 %s 已达上限 %d 次，保持挂单等收盘",
                         order.symbol, eng.match_max_refill)
        return False
    old_limit = order.limit_price
    eng.broker.cancel(order, "价格跌破挂单价，撮合按最新价重挂")
    eng.store.append(order)
    order.status = OrderStatus.SUBMITTED
    order.limit_price = round(live * (1 - eng.limit_pct),
                              3 if market_of(order.symbol) == "hk" else 2)
    order.note = ""
    order.refill_count += 1
    order.match_attempts = 0
    order.last_match_at = ""
    eng.store.append(order)
    eng.logger.warning("撮合重挂 %s 卖 %d 股：%.3f → %.3f（现价 %.3f）",
                        order.symbol, order.qty, old_limit,
                        order.limit_price, live)
    return True



def _df_of(frames: dict, period: str, symbol: str):
    """从 {period: {code: (df, source)}} 取 df。

    fetch_batch 返回的是 (DataFrame, source) 二元组，这里统一拆开；
    若调用方直接传 DataFrame 也兼容。
    """
    entry = (frames.get(period) or {}).get(symbol)
    if isinstance(entry, tuple):
        return entry[0] if entry else None
    return entry



def _match_open_orders(eng, frames: dict[str, dict]) -> list[dict]:
    """用 1 分钟线回溯撮合：取**最早触及限价的那一分钟**作为成交时点。

    用户规则（2026-12-03）：下单后按 1/5/10/30 分钟阶梯检查，之后每 30 分钟一次，
    直到收盘；期间最先跌破（买入）/涨破（卖出）限价的时点即成交时间。
    这里一次性回溯 1 分钟线，成交价与成交时间都取真实值——比按 K 线收线判定精确，
    代价只是"确认"发生在下一次扫描。
    """
    orders = eng.store.open_orders()
    if not orders:
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    m1 = eng._m1_bars({o.symbol for o in orders}, today)
    closed_cn = eng._after_close("cn")
    closed_hk = eng._after_close("hk")
    done: list[dict] = []

    for order in orders:
        # 下单前检查（2026-12-10 用户口径）：僵尸挂单 / 无持仓幽灵卖单
        # 一律撤单清除，不参与 1 分钟线回溯撮合。
        # 这就是 11-25 两笔 SUBMITTED 卖单在 12-10 09:30 被唤醒成交、
        # 给现金虚增 ~9 万的根源——必须在判成交前拦住。
        if _purge_stale_or_ghost(eng, order):
            continue
        df = m1.get(order.symbol)
        if df is None or df.empty:
            continue
        # 判定起点必须是「下单时刻」，不能用信号 bar 时间——
        # 否则会拿下单前的分钟线判成交，属于前视偏差
        try:
            wake = pd.Timestamp(order.created_at)
        except (ValueError, TypeError):
            wake = pd.Timestamp(order.bar_time)
        future = df[df["time"] > wake]
        if future.empty:
            # 挂单后还没有新的分钟线：收盘了就撤，否则继续等
            if (closed_hk if order.symbol.startswith("hk") else closed_cn):
                eng.broker.cancel(order, "收盘仍未触及限价，撤单")
                eng.store.append(order)
                eng.logger.info("模拟盘撤单 %s %s：%s",
                                 order.symbol, order.side.value, order.note)
            continue

        if order.side == Side.BUY:
            hits = future[future["low"] <= order.limit_price]
        else:
            hits = future[future["high"] >= order.limit_price]

        if hits.empty:
            # 未触及：收盘后撤单，开盘期间继续等
            if (closed_hk if order.symbol.startswith("hk") else closed_cn):
                eng.broker.cancel(order, "收盘仍未触及限价，撤单")
                eng.store.append(order)
                eng.logger.info("模拟盘撤单 %s %s：%s",
                                 order.symbol, order.side.value, order.note)
            else:
                order.bars_waited += 1
                eng.store.append(order)
            continue

        bar = hits.iloc[0]              # 最早触及的分钟
        op = float(bar["open"])
        price = (min(op, order.limit_price) if order.side == Side.BUY
                 else max(op, order.limit_price))
        fee = eng.broker._fee(order.side, price * order.qty, order.symbol)
        order.fill_source = "m1"        # 成交价来源：分钟线回溯
        eng.broker.apply_fill(order, Fill(True, price=price, fee=fee),
                               filled_at=str(bar["time"]))
        eng.store.append(order)
        eng._notify(order)
        pos = eng.account.positions.get(order.symbol)
        done.append({"symbol": order.symbol,
                     "name": eng.names.get(order.symbol, ""),
                     "side": order.side.value,
                     "qty": order.filled_qty,
                     "price": round(order.filled_price, 3),
                     "fee": order.fee,
                     "pos_qty": pos.qty if pos else 0,
                     "cost": round(pos.cost_price, 4) if pos else 0.0,
                     "at": order.filled_at,
                     "order_at": order.created_at})
    return done



def _m1_bars(eng, symbols: set[str], date: str) -> dict[str, pd.DataFrame]:
    """批量取当日 1 分钟线，返回 {原始code: DataFrame}。"""
    if not symbols:
        return {}
    cli = os.path.expanduser(eng._westock_cli)
    if not os.path.exists(cli):
        return {}
    wmap = {eng._westock_code(c): c for c in symbols}
    args = [cli, "kline", ",".join(sorted(wmap)), "--period", "m1",
            "--start", date, "--end", date]
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=60)
        lines = [ln.strip() for ln in proc.stdout.splitlines()
                 if ln.strip().startswith("|")]
        if len(lines) < 3:
            return {}
        header = [c.strip() for c in lines[0].strip("|").split("|")]
        rows = []
        for ln in lines[2:]:
            cells = [c.strip() for c in ln.strip("|").split("|")]
            if len(cells) == len(header):
                rows.append(cells)
        if not rows:
            return {}
        df = pd.DataFrame(rows, columns=header).rename(
            columns={"date": "time", "last": "close"})
        df["time"] = pd.to_datetime(df["time"], errors="coerce")
        for col in ("open", "high", "low", "close"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["time", "open", "high", "low"])
        out: dict[str, pd.DataFrame] = {}
        if "code" in df.columns:
            for key, grp in df.groupby("code"):
                out[wmap.get(str(key), str(key))] = (
                    grp.sort_values("time").reset_index(drop=True))
        elif len(symbols) == 1:
            # 单只请求时接口不返回 code 列，此前这里直接返回空，
            # 导致「只剩一只挂单」时撮合永远失效（2026-12-04 发现）
            sym = next(iter(symbols))
            out[sym] = df.sort_values("time").reset_index(drop=True)
        return out
    except (OSError, subprocess.SubprocessError) as exc:
        eng.logger.warning("1 分钟线获取失败：%s", exc)
        return {}



def _mark_prices(eng, frames: dict[str, dict]) -> None:
    """刷新持仓市值：优先实时价，取不到再回退到本轮 K 线收盘价。"""
    changed = False
    live = eng._live_prices()
    for symbol in list(eng.account.positions):
        price = float(live.get(symbol) or 0)
        if price <= 0:
            for period in frames:
                df = eng._df_of(frames, period, symbol)
                if df is not None and not df.empty:
                    price = float(df["close"].iloc[-1])
                    if price > 0:
                        break
        pos = eng.account.positions.get(symbol)
        if pos and price > 0 and abs(pos.last_price - price) > 1e-9:
            pos.last_price = price
            changed = True
    if changed:
        eng.store.save_account(eng.account)

# ---------------------------------------------------------------- 内部




def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(value) -> datetime | None:
    """宽松解析账本里的时间字符串（截到秒），失败返回 None。"""
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None

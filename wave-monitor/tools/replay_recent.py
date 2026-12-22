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
- 买入股数沿用 min_buy_amount 加码（最多不超过 min_buy_amount）；卖出用 available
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
import uuid
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from domains.matching.api import   Account, Fill, Order, OrderStatus, Side  # noqa: E402
from domains.matching.broker.paper import PaperBroker  # noqa: E402
from domains.matching.api import  (buy_limit, sell_limit, sell_limit_backfill,
                        judge_fill, judge_fill_timed, within_session)  # noqa: E402
from domains.matching.fill_rules import session_close  # noqa: E402
from domains.data_feed.api import   KlineCache  # noqa: E402
from main import calculate  # noqa: E402
from domains.order_exec.api import   OrderStore  # noqa: E402
from domains.order_exec.api import   buy_qty  # noqa: E402
from domains.common.api import   PROJECT_DIR, load_config, market_of  # noqa: E402
from domains.common.utils import market_open_on  # noqa: E402
from domains.risk_exit.sell_rules import (SellConfig, RiskContext,  # noqa: E402
                        evaluate_risk, trading_days_since)
from domains.dashboard import scan_log  # noqa: E402

DAILY_FMT = "%Y-%m-%d"
# 日线 K 线的 bar_time 是当天 00:00（数据源时间戳，非真实交易时刻）。
# 回放时日线信号统一归到收盘后 18:30：排序、挂单、成交都用它，
# 避免 daily 信号被排到 00:00 破坏时间顺序、也避免挂单/成交出现 0 点
# （2026-12-10 用户口径：挂单和成交都不可能是 0 点）。
DAILY_SLOT = "18:30"


def signal_slot_ts(sig: dict) -> str:
    """信号的真实时刻（YYYY-MM-DD HH:MM:SS）：daily→当日 18:30，m60→K 线自身时点。

    唯一口径来源：排序、挂单 created_at、成交 filled_at、分轮 slot_ts 都调用它，
    保证「排序时间 = 挂单时间 = 成交时间」，不再出现日线 00:00。
    """
    # bar_time：collect_signals 的信号用此键；decisions/看板记录用 bar 键。
    # 两种都要认——打印处置时传的是 decisions（只有 bar），取不到会误归到 18:30。
    bar = str(sig.get("bar_time") or sig.get("bar") or "")
    day = str(sig.get("day") or bar[:10])
    if sig.get("period") == "daily":
        return f"{day} {DAILY_SLOT}:00"
    hhmm = bar[11:16] if len(bar) >= 16 else DAILY_SLOT
    # 兜底：m60 正常收线在 09:30-16:00，若数据异常给出 00 点，
    # 仍归到 09:30——保证任何挂单/成交都不可能是 0 点（2026-12-10）。
    if hhmm.startswith("00:"):
        hhmm = "09:30"
    return f"{day} {hhmm}:00"


# 收盘轮 m60 信号：A 股 15:00 收线、港股 16:00 收线。
# 实盘这几根 K 线要等 16:45 收盘轮扫描（下单时段 09:30-15:00 / 港股 -16:00 已过），
# BUY 写 pending 但次日 backfill 跳过 m60 买点→不成交；SELL 写 pending 次日补单。
CLOSE_ROUND_BAR = {"cn": "15:00", "hk": "16:00"}

# ★ 实盘每轮扫描结束都会跑持仓风控（main.py → on_scan_end → _risk_exits），
#   哪怕这一轮没有任何买卖信号。重放必须还原这些「无信号轮」，否则
#   R1/R2/R3/R4 永远不会在正确时点被评估（这是此前风控卖点未启用的根因之一）。
#   时点取自 com.wave-monitor.plist.template 的实际调度（主任务 + 3 分钟兜底合并去重）。
LIVE_SCAN_SLOTS = ("09:35", "10:45", "11:45", "14:15", "14:50", "15:45", "16:45")


def is_close_round_m60(sig: dict, market: str) -> bool:
    """m60 信号是否属于「收盘轮」（实盘 16:45 才扫描、当日不下单）。"""
    if sig.get("period") != "m60":
        return False
    bar = str(sig.get("bar_time") or sig.get("bar") or "")
    return bar[11:16] == CLOSE_ROUND_BAR.get(market, "15:00")


def _prev_close(cache, code, day: str = "") -> float:
    """昨收 = 信号日之前最后一根日线 close；缺失返回 0（封顶项退化为前两项）。

    修复（2026-12-08）：回放时缓存日线已含到窗口末尾（可能含当日），
    直接取「最后一根」会把当日收盘误当昨收，抬高三重封顶、让本不该成交
    的买单（如宇树科技 756.02 突破昨收×1.03=722.02）错误成交。因此必须
    取 **day 之前** 的最后一根日线收盘，才是真实昨收。

    从 K 线缓存取日线收盘价，用于三重封顶的「昨收×1.03」项。
    返回 0 表示缺失，调用方须判断 `prev_close>0` 才参与 min（否则 0 会压顶）。
    """
    df = cache.load(code, "daily")
    if df is None or len(df) < 1:
        return 0.0
    if day:
        # 取信号日之前（不含当日）的最后一根日线
        before = df[df["time"].astype(str) < day]
        if len(before) > 0:
            return float(before.iloc[-1]["close"])
        return 0.0
    return float(df.iloc[-1]["close"])


# 限价计算与成交判定已统一到 fill_rules.py（实盘/重放共用），
# 买入股数已统一到 order_exec.buy_qty（实盘/重放共用，见 trade_engine）。
# 本脚本只保留「从 K 线缓存取昨收」的 _prev_close 等取数逻辑。


def _can_buy(acc: Account, store: OrderStore, trader_cfg: dict, symbol: str,
             day: str) -> bool:
    """单标的在手数上限（含当日已成交买单），与 TradeEngine 一致。

    2026-12-09 用户改：移除 max_units_per_symbol 手数上限，恒返回 True
    （加仓只受 _buy_qty 的「最多 min_buy_amount」约束）。保留函数签名
    以兼容调用方。
    """
    return True


def collect_signals(cfg: dict, start: str, end: str,
                    logger: logging.Logger) -> tuple[list[dict], dict]:
    """用最新代码在缓存 K 线上重算 start~end 内的买卖点，按时间排序。

    同时返回 frames={period:{code: 带指标的 DataFrame}}，供风控轮次按
    「扫描时点之前最近一根已收线 K 线」取实时价——与实盘 on_scan_end
    传入的 frames 结构一致，保证重放与实盘跑同一套 evaluate_risk。
    """
    cache = KlineCache()
    symbols = [s for s in (cfg.get("symbols") or [])
               if isinstance(s, dict) and s.get("code")]
    codes = {str(s["code"]): str(s.get("name") or s["code"]) for s in symbols}
    # ★ 与实盘 main.py 一致：按标的 period 字段过滤周期。
    #   日线标的只跑 daily、m60 标的只跑 m60，"both"/缺省才两个周期都跑。
    #   重放此前对所有标的都跑两个周期，导致 daily 标的出现 m60 信号、
    #   m60 标的出现 daily 信号（如 002202/688017 的 daily 卖点），与实盘不符。
    code_periods = {str(s["code"]): str(s.get("period") or "both") for s in symbols}
    out: list[dict] = []
    frames: dict[str, dict] = {"m60": {}, "daily": {}}
    for period in ("m60", "daily"):
        for code, name in codes.items():
            cfg_period = code_periods.get(code, "both")
            if cfg_period not in ("both", period):
                continue
            df = cache.load(code, period)
            if df is None or len(df) < 40:
                continue
            res = calculate(df, cfg, period, code=code)
            frames[period][code] = res
            sig = res[res["buy"].fillna(False) | res["sell"].fillna(False)]
            for _, row in sig.iterrows():
                ts = str(row["time"])
                day = ts[:10]
                if not (start <= day <= end):
                    continue
                # 信号之后的 K 线（同周期）→ 成交判定只用「当日收盘前」的部分，
                # 由 fill_rules.within_session 强制时间边界（2026-12-09 修复跨日
                # 后视偏差：688836 挂 722 当日最低 730 应撤单，不能拿次日 706 成交）。
                try:
                    pos = int(row.name)
                except (TypeError, ValueError):
                    pos = -1
                after = res.iloc[pos + 1:] if 0 <= pos < len(res) - 1 else None
                market = market_of(code)
                # 成交判定候选：仅信号当日收盘前（跨日 K 线一律排除）
                after_bars = []
                if after is not None and len(after) > 0:
                    after_bars = within_session(
                        after[["time", "low", "high", "close"]]
                        .to_dict("records"), day, market)
                # 次日补单：取信号后「下一交易日」第一根 K 线作为次日可成交窗口。
                #   2026-12-10 用户改：补单成交判定用「盘中触及即成交」——
                #   卖单 next_high>=限价 / 买单 next_low<=限价 即成交（对齐实盘挂单：
                #   盘中摸到挂单价就成交，不必等到收盘）。原先只用收盘价判，会漏掉
                #   盘中触及的机会（如 300308 12-07 high=438.8 摸到 435.6 却按收盘
                #   409.6 判未成交）。
                next_day_close = None
                next_day = None
                next_bar = None
                if after is not None and len(after) > 0:
                    later = after[after["time"].astype(str).str[:10] > day]
                    if len(later) > 0:
                        r0 = later.iloc[0]
                        next_day_close = float(r0["close"])
                        next_day = str(r0["time"])[:10]
                        next_bar = {"time": str(r0["time"])[:19],
                                    "open": float(r0.get("open") or r0["close"]),
                                    "high": float(r0.get("high") or r0["close"]),
                                    "low": float(r0.get("low") or r0["close"]),
                                    "close": float(r0["close"])}
                out.append({
                    "code": code, "name": name, "period": period,
                    "bar_time": ts, "day": day,
                    "signal": "BUY" if bool(row["buy"]) else "SELL",
                    "close": float(row["close"]),
                    "open": float(row.get("open") or row["close"]),
                    "low": float(row.get("low") or row["close"]),
                    "after_bars": after_bars,
                    "next_bar": next_bar,
                    "next_day_close": next_day_close,
                    "next_day": next_day,
                    "has_after": len(after_bars) > 0,
                })
    # 2026-12-10 修复：按「真实交易时刻」排序，而非日线 K 线的 00:00。
    # daily 信号归到当日 18:30，才不会排到 00:00 破坏时间顺序。
    out.sort(key=lambda x: (signal_slot_ts(x), x["signal"], x["code"]))
    logger.info("窗口 %s~%s 共 %d 个信号（BUY %d / SELL %d）",
                start, end, len(out),
                sum(s["signal"] == "BUY" for s in out),
                sum(s["signal"] == "SELL" for s in out))
    return out, frames


def build_risk_slots(frames: dict, start: str, end: str) -> list[dict]:
    """生成实盘「无信号也要跑风控」的扫描轮次（伪事件，_risk_only=True）。

    时点来自 LIVE_SCAN_SLOTS；每个交易日都生成，哪怕当天没有任何买卖信号。
    重放主循环把伪事件和真实信号合并到同一条时间轴，保证：
      · 同轮内先处理信号（on_signal），再跑风控（on_scan_end→_risk_exits）；
      · 日切、持仓状态、峰值都按真实时间顺序演进。
    """
    days: set[str] = set()
    for period, by_code in frames.items():
        for df in by_code.values():
            if df is None or df.empty or "time" not in df.columns:
                continue
            for ts in df["time"].astype(str):
                day = ts[:10]
                if start <= day <= end:
                    days.add(day)
    out: list[dict] = []
    for day in sorted(days):
        for hhmm in LIVE_SCAN_SLOTS:
            out.append({"_risk_only": True, "day": day,
                        "bar_time": f"{day} {hhmm}:00",
                        "period": "m60", "signal": None})
    return out


def price_at(frames: dict, symbol: str, slot_ts: str) -> float:
    """扫描时点之前最近一根已收线 m60 K 线的收盘价（=重放的「实时价」）。

    实盘用 quote 取实时价；重放没有分钟报价，用已收线的最新价避免未来函数。
    """
    df = (frames.get("m60") or {}).get(symbol)
    if df is None or df.empty or "time" not in df.columns:
        return 0.0
    times = df["time"].astype(str)
    prev = df[times <= slot_ts[:19]]
    if prev.empty:
        return 0.0
    return float(prev.iloc[-1]["close"])


def guard_clean_state(store: OrderStore) -> list[str]:
    """正式重放前的防污染检查：返回仍非空、会被 append 写脏的文件列表。

    背景（2026-12-10 实测事故）：本脚本用 append 模式写 paper_orders.jsonl
    与 scan_history.jsonl，而账本 cash 每次重放都从 0 重置覆盖。调用方若跳过
    reset 直接重放，同一批订单会被重复追加（当时 167 行中 81 组 idem_key 重复），
    导致「历史已实现」（读流水）与「总盈亏」（读账本）对不上。
    dry 模式用临时账本，不调用本函数。
    """
    dirty: list[str] = []
    for path, label in ((store.orders_path, "订单流水"),
                        (scan_log.HISTORY, "扫描历史")):
        try:
            if path.exists() and path.stat().st_size > 0:
                n = sum(1 for ln in path.read_text(encoding="utf-8").splitlines()
                        if ln.strip())
                dirty.append(f"{label} {path.name}（{n} 行）")
        except OSError:
            dirty.append(f"{label} {path.name}（读取失败）")
    return dirty


def replay(cfg: dict, signals: list[dict], frames: dict, logger: logging.Logger,
           dry: bool = False, store: OrderStore | None = None,
           start: str = "", end: str = "",
           backfill_close_round_m60_buy: bool = False,
           filter_small_loss_pct: float = 0.0,
           t_plus2_sell: bool = False,
           t_plus2_risk: bool | None = None) -> dict:
    # t_plus2_sell：仅用于**反事实测算**（2026-12-22 用户）。
    #   False（默认）= 现行口径（A股 T+1 / 港股 T+0）。
    #   True 时改为 T+2：买入当日(held=0)与下个交易日(held=1)都不卖，
    #   第 3 个交易日(held>=2)起才允许卖；信号 SELL 与风控 SELL 两处都生效。
    #   正式重放绝不传 True，故此参数不影响任何生产行为。
    # t_plus2_risk：仅用于**反事实测算**（2026-12-22 用户第二问）。
    #   None（默认）= 跟随 t_plus2_sell（保持既有 T+2 全过滤口径）。
    #   False = 信号卖点走 T+2 过滤，但**风控卖点不受 T+2 约束**（照常卖）。
    #   True = 风控卖点也走 T+2 过滤。正式重放绝不传非 None，不影响生产。
    # backfill_close_round_m60_buy：仅用于**反事实测算**（2026-12-11 用户）。
    #   默认 False = 现行口径（m60 收盘轮买点次日不补单、直接不成交）。
    #   True 时让 m60 收盘轮买点走「日线买点次日补单」同构路径，其余一律不变。
    #   正常重放/正式重放绝不传 True，故此参数不影响任何生产行为。
    # filter_small_loss_pct：仅用于**反事实测算**（2026-12-22 用户）。
    #   0.0（默认）= 现行口径（所有卖点照常执行）。
    #   >0（如 0.02）时，卖点价相对持仓成本处于「小亏」(0 < 亏损率 < 阈值)
    #   则过滤掉不卖、继续持有；盈利或亏损≥阈值照常卖。
    #   信号 SELL 与风控 SELL 两处都生效，保证对比口径公平。
    #   正式重放绝不传 >0，故此参数不影响任何生产行为。
    trader_cfg = cfg.get("trade") or {}
    # T+2 是否作用于风控卖点：None 跟随 t_plus2_sell，否则用显式值
    t2_risk_on = t_plus2_sell if t_plus2_risk is None else t_plus2_risk
    # dry 用临时目录的账本，彻底不碰真实 data/paper_*.json(l)；"不用落盘"由此保证
    store = store or OrderStore()
    # ★ 防污染双保险（2026-12-10）：即使调用方绕过 main()，直接调 replay(dry=False)
    #   也不允许在非空流水上 append。main() 里另有更友好的前置拦截。
    if not dry:
        dirty = guard_clean_state(store)
        if dirty:
            raise RuntimeError(
                "正式重放拒绝执行：以下文件非空，直接重放会 append 污染订单流水 → "
                + "；".join(dirty)
                + "。请先走清零流程（备份→reset→重放）。"
            )
    # ★ 现金口径（2026-12-10 用户明确）：本金从 0 开始，不是 10 万。
    #   - 买入不做资金校验，cash 允许为负（不足即"补现金"，补多少不限）；
    #   - 卖出回笼的现金用于后续买入；
    #   - flows() 的 base_cash 读账本 initial_cash=0 → injection 从 0 起算。
    acc = Account(initial_cash=0.0, cash=0.0, positions={})
    broker = PaperBroker(acc, store, fee_cfg=trader_cfg.get("fee") or {}, logger=logger)

    def is_small_loss(px: float, cost: float) -> bool:
        """卖点价相对成本处于「小亏」(0<亏损率<阈值) → True（过滤掉不卖）。

        盈利(px>=cost)或亏损≥阈值(认赔止损)都返回 False，照常卖。
        filter_small_loss_pct<=0 时恒 False（现行口径，不影响生产）。
        """
        if filter_small_loss_pct <= 0 or cost <= 0 or px >= cost:
            return False
        loss = (cost - px) / cost
        return 0 < loss < filter_small_loss_pct

    def is_t_plus2_locked(pos, day_str: str) -> bool:
        """T+2 锁仓：买入当日(held=0)/下个交易日(held=1) → True（拦下不卖）。

        第三个交易日(held>=2)起放行。不启用时恒 False（现行口径）。
        注意独立于 available：港股 T+0 当日 available>0 也要被 T+2 拦下。
        """
        if not t_plus2_sell:
            return False
        try:
            held = trading_days_since(pos.buy_date, date.fromisoformat(day_str),
                                      lambda d: market_open_on(d, market_of(pos.symbol)))
        except (ValueError, TypeError):
            return False
        return held < 2

    names = {str(s["code"]): str(s.get("name") or s["code"])
             for s in (cfg.get("symbols") or []) if isinstance(s, dict)}

    fills_all: list[dict] = []
    pending_all: list[dict] = []  # 挂单中的卖单（未成交，待次日补单），供看板 pending 行
    decisions: list[dict] = []   # 每条信号的处置，供日志/看板
    by_slot: dict[str, list[dict]] = {}   # 按扫描时点分轮，还原真实"一天多轮"
    last_day = None
    cache = KlineCache()

    def add_fill(order: Order, at: str, slot_ts: str) -> None:
        """成交落 fills_all：成交时间=at（真实成交时点），分轮=slot_ts（信号时点）。"""
        pos = acc.positions.get(order.symbol)
        fills_all.append({
            "symbol": order.symbol, "name": names.get(order.symbol, order.symbol),
            "side": order.side.value, "qty": order.filled_qty,
            "price": order.filled_price, "fee": order.fee,
            "pos_qty": pos.qty if pos else 0,
            "cost": round(pos.cost_price, 4) if pos else 0.0,
            "at": at, "order_at": order.created_at, "slot_ts": slot_ts,
            # 2026-12-22：风控来源标到看板（对齐实盘 order.risk_source）
            "risk_source": getattr(order, "risk_source", ""),
        })

    def record_unfilled_order(symbol: str, side: Side, qty: int, limit: float,
                              created_at: str, sig: dict, price: float,
                              status: OrderStatus, note: str) -> None:
        """未成交/撤单挂单也落盘账本（2026-12-22 用户要求）。

        此前只有成交分支调用 store.append，重放账本全为 FILLED，看板无法
        识别「挂单中/当日未成交」；未成交订单不改账户与净值，仅补流水。
        """
        order = Order(order_id=uuid.uuid4().hex[:12], symbol=symbol, side=side,
                      qty=qty, limit_price=limit, created_at=created_at,
                      bar_time=sig["bar_time"], period=sig["period"],
                      signal_price=price,
                      idem_key=f"{symbol}|{sig['period']}|{sig['bar_time']}|{side.value}",
                      status=status, note=note)
        store.append(order)

    # ★ 风控卖点（2026-12-10 补齐）：实盘每轮扫描结束都会执行
    #   main.py → on_scan_end → _risk_exits → sell_rules.evaluate_risk，
    #   哪怕本轮没有任何买卖信号。重放此前只循环买卖信号，完全没有这一层，
    #   所以 R1/R2/R3/R4 从未触发。这里复用**同一个决策函数**，只补齐上下文。
    sell_cfg = SellConfig.from_config(cfg)
    sig_by_slot_symbol = {(signal_slot_ts(s), s["code"]): s["signal"] for s in signals}
    risk_orders: dict[str, dict] = {}   # idem(symbol|RISK|date) → 状态，同日只一条

    def has_today_sell_order(symbol: str, day: str) -> bool:
        """对齐 risk_engine._has_today_sell_order：避免「信号卖 + 风控卖」双卖。"""
        for o in store.latest_states(day).values():
            if (o.symbol == symbol and o.side == Side.SELL and o.idem_key
                    and "|RISK|" not in o.idem_key
                    and o.status in (OrderStatus.SUBMITTED,
                                     OrderStatus.PARTIALLY_FILLED,
                                     OrderStatus.FILLED)):
                return True
        return False

    def run_risk(slot_ts: str) -> None:
        """一条实盘扫描轮的风控评估：决策走 evaluate_risk，执行走共用限价/撮合规则。"""
        day, hhmm = slot_ts[:10], slot_ts[11:16]
        for symbol, pos in list(acc.positions.items()):
            if pos.qty <= 0 or pos.cost_price <= 0 or pos.available <= 0:
                continue
            market = market_of(symbol)
            # 重放的「实时价」= 本轮之前最近一根已收线 m60 K 线收盘（不未来函数）
            live = price_at(frames, symbol, slot_ts)
            if live <= 0:
                live = pos.last_price or pos.cost_price
            if live <= 0:
                continue
            broker.mark_price(symbol, live)

            cur_sig = sig_by_slot_symbol.get((slot_ts, symbol))
            if cur_sig == "SELL" and has_today_sell_order(symbol, day):
                # 实盘 2026-12-09 口径：卖点已由 on_signal 立即挂单，风控跳过
                continue

            # 峰值按每轮实时价采样（对齐 _risk_exits）；买点日/持有日由 broker 写入
            if pos.peak_price <= 0:
                pos.peak_price = max(pos.cost_price, live)
            elif live > pos.peak_price:
                pos.peak_price = live
            held = trading_days_since(pos.buy_date, date.fromisoformat(day),
                                      lambda d: market_open_on(d, market))
            ws, we = sell_cfg.preclose_window(market)
            ctx = RiskContext(
                symbol=symbol, live=live, cost_price=pos.cost_price,
                qty=pos.qty, available=pos.available, scan_signal=cur_sig,
                is_preclose=(ws <= hhmm <= we),
                buy_price_today=None, buy_qty_today=0, market=market,
                buy_date=pos.buy_date,
                peak_price=(pos.peak_price if pos.buy_date else 0.0),
                # 2026-12-22：R4 单日跌幅分支用昨收（对齐实盘 risk_engine：
                # 有买点日才传昨收，取不到返回 0 → 该分支自动跳过）。
                prev_close=(_prev_close(cache, symbol, day) if pos.buy_date else 0.0),
                held_trading_days=held,
                # MA7 与实盘一致：on_scan_end 收到的 frames 是原始 OHLCV（无
                # ma7/cross_down 列），风控 MA7 分支实际不触发；MA7 卖点已由
                # on_signal → SELL 立即挂单覆盖，故这里同样不构造 MA7 上下文。
                ma7_pending=False, ma7_current=0.0,
            )
            decision = evaluate_risk(ctx, sell_cfg)
            if decision is None:
                continue
            # ★ 反事实测算：T+2 锁仓（买入当日+次日 held<2 不卖）
            #   t2_risk_on=None 时跟随 t_plus2_sell；显式 False 则风控不受 T+2 约束。
            if t2_risk_on and held < 2:
                decisions.append({
                    "code": symbol, "name": names.get(symbol, symbol),
                    "period": "m60", "bar": slot_ts, "day": day,
                    "signal": "SELL", "close": live, "status": "T+2锁仓·不卖",
                    "note": (f"风控卖点但买入后仅 {held} 个交易日(<2) → "
                             f"T+2 锁仓不卖"),
                    "ma7": None, "limit": None, "risk": True,
                })
                continue
            # ★ 反事实测算：风控卖点小亏(<阈值)过滤，与信号卖点同口径
            if is_small_loss(live, pos.cost_price):
                loss = (pos.cost_price - live) / pos.cost_price * 100
                decisions.append({
                    "code": symbol, "name": names.get(symbol, symbol),
                    "period": "m60", "bar": slot_ts, "day": day,
                    "signal": "SELL", "close": live, "status": "小亏过滤·不卖",
                    "note": (f"风控卖点(live {live:.3f}) 相对成本 {pos.cost_price:.3f} "
                             f"亏损 {loss:.2f}% < {filter_small_loss_pct*100:.0f}% → 过滤不卖"),
                    "ma7": None, "limit": None, "risk": True,
                })
                continue
            idem = f"{symbol}|RISK|{day}"
            prev = risk_orders.get(idem)
            if prev and prev.get("status") == "FILLED":
                continue
            if hhmm >= session_close(market):
                # 对齐实盘 _after_close：收盘后才判出的风控不挂废单
                continue
            limit = sell_limit(live, live, cfg, market)
            order = Order(order_id="", symbol=symbol, side=Side.SELL,
                          qty=decision.qty, limit_price=limit,
                          created_at=slot_ts, bar_time=slot_ts, period="m60",
                          signal_price=live, idem_key=idem,
                          note=f"回放·风控卖出·{decision.source}",
                          risk_source=decision.source)
            broker.submit(order)
            # 实盘 match_instant：限价 = 实时价×(1-limit_pct) < 实时价 → 立即成交
            status, fill_price, fill_time = judge_fill_timed(
                "SELL", live, limit, [], day, market, slot_ts)
            if status == "FILLED":
                fee = broker._fee(Side.SELL, fill_price * decision.qty, symbol)
                broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                                  filled_at=fill_time or slot_ts)
                store.append(order)
                risk_orders[idem] = {"status": "FILLED", "limit": limit}
                add_fill(order, fill_time or slot_ts, slot_ts)
                fills_all[-1]["risk"] = True
                fills_all[-1]["source"] = decision.source
                recv = {
                    "code": symbol, "name": names.get(symbol, symbol),
                    "period": "m60", "bar": slot_ts, "day": day,
                    "signal": "SELL", "close": live, "limit": limit,
                    "status": f"风控卖出·{decision.source}",
                    "note": decision.reason, "ma7": None,
                    "risk": True, "source": decision.source,
                    "risk_source": decision.source,
                }
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                logger.warning("回放风控卖出 %s %d 股 @ %.3f（%s）",
                               symbol, decision.qty, fill_price, decision.reason)
            else:
                # 理论不触发（SELL 的 signal_price 恒 >= limit），保留兜底
                store.append(order)
                risk_orders[idem] = {"status": "PENDING", "limit": limit}
                pending_all.append({"symbol": symbol,
                                    "name": names.get(symbol, symbol),
                                    "side": "SELL", "qty": decision.qty,
                                    "limit": limit, "risk": True,
                                    "at": slot_ts, "slot_ts": slot_ts})

    # 把「无信号的实盘扫描轮」与真实信号合并到一条时间轴：
    # 同一时点信号先处理（on_signal），风控后处理（on_scan_end），与实盘顺序一致。
    w_start = start or (min(str(s["day"]) for s in signals) if signals else "")
    w_end = end or (max(str(s["day"]) for s in signals) if signals else "")
    events = list(signals) + build_risk_slots(frames, w_start, w_end)
    events.sort(key=lambda x: (signal_slot_ts(x), 0 if not x.get("_risk_only") else 1,
                               str(x.get("signal") or ""), str(x.get("code") or "")))

    for sig in events:
        # 真实交易时刻（统一口径）：daily→当日 18:30，m60→K 线自身时点。
        # 排序/挂单/成交/分轮都走 signal_slot_ts，保证时间顺序一致、无 0 点。
        slot_ts = signal_slot_ts(sig)
        day = sig["day"]
        # 跨日日切：先把 T+1 冻结转成可卖。**所有轮次**都要走（含无信号风控轮），
        # 否则只有信号的日子才解冻，次日风控面对 T+1 冻结持仓永远不触发。
        if last_day is not None and day != last_day:
            broker.settle()
        last_day = day

        if sig.get("_risk_only"):
            run_risk(slot_ts)
            continue

        code, side, price = sig["code"], sig["signal"], sig["close"]
        slot = slot_ts[11:16]

        recv = {"code": code, "name": names.get(code, code), "period": sig["period"],
                "bar": sig["bar_time"], "day": day, "signal": side, "close": price,
                "status": "", "ma7": None, "limit": None}
        if side == "BUY":
            # 2026-12-09 用户改：移除 max_units_per_symbol 手数上限，
            # _can_buy 恒返回 True，不再有"加仓受限(手数上限)"拦截。
            # 买入股数：与实盘共用 order_exec.buy_qty（2026-12-09）
            order_cfg = trader_cfg.get("order") or {}
            lot_cfg = trader_cfg.get("lot_size") or {}
            lot = int(lot_cfg.get(code, lot_cfg.get("default", 100)))
            min_amt = float(order_cfg.get("min_buy_amount", 0) or 0)
            # 三重封顶：与实盘共用 fill_rules.buy_limit
            market = market_of(code)
            prev_close = _prev_close(cache, code, day)   # day=信号日，取该日前真实昨收

            if sig["period"] == "daily":
                # ★ 日线买点：收盘后 18:30 产生 → 次日 9:35 补单（对齐 backfill）。
                #   限价用次日开盘价算（≈9:35 实时价）；成交判定用次日盘中最低价——
                #   low ≤ 限价 即"盘中触及成交"，成交价 = min(开盘, 限价)（对齐实盘 m1 撮合）。
                nb = sig.get("next_bar")
                next_day = sig.get("next_day")
                if nb is None or next_day is None:
                    recv["status"] = "待次日补单（无次日数据）"
                    recv["note"] = "日线买点在收盘后产生，窗口内无次日K线，无法补单"
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                n_open, n_low = nb["open"], nb["low"]
                # 补单挂单价：prev=signal=price（次日补单时缓存最近日线=信号日收盘）
                limit = buy_limit(n_open, price, price, cfg, market)
                recv["limit"] = limit
                if n_low > limit:
                    record_unfilled_order(
                        code, Side.BUY, buy_qty(lot, min_amt, n_open), limit,
                        f"{next_day} 09:35:00", sig, price,
                        OrderStatus.CANCELLED,
                        "回放·次日补单未触及限价，撤单")
                    recv["status"] = f"次日补单未成交（次日最低 {n_low:.2f} > 限价 {limit:.2f}）"
                    recv["note"] = (f"日线买点收盘后产生，次日 {next_day} 补单，"
                                    f"但当日最低 {n_low:.2f} 未回落到限价 {limit:.2f}，不成交")
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                fill_price = min(n_open, limit)   # 触及即成交：开盘已在限价下方按开盘价，否则按限价
                qty = buy_qty(lot, min_amt, fill_price)
                fill_at = f"{next_day} 09:35:00"
                order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                              limit_price=limit, created_at=fill_at,
                              bar_time=sig["bar_time"], period=sig["period"],
                              signal_price=price,
                              idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|BUY",
                              note="回放·日线买点次日补单·盘中触及")
                broker.submit(order)
                fee = broker._fee(Side.BUY, fill_price * qty, code)
                broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                                  filled_at=fill_at)
                store.append(order)
                recv["status"] = "买入成交·次日补单"
                recv["close"] = fill_price
                recv["note"] = (f"日线买点收盘后产生，次日 {next_day} 补单，"
                                f"盘中最低 {n_low:.2f} 触及限价 {limit:.2f}，"
                                f"成交 @ {fill_price:.2f}")
                add_fill(order, fill_at, slot_ts)
            elif is_close_round_m60(sig, market):
                if not backfill_close_round_m60_buy:
                    # ★ 收盘轮 m60 买点（A股15:00/港股16:00收线）：实盘 16:45 才扫描，
                    #   早已过下单时段→写 pending；次日 backfill 明确跳过 m60 BUY→不成交。
                    #   故重放当日不下单、次日也不补，直接丢弃（2026-12-10 用户口径）。
                    recv["status"] = "收盘轮买点·不成交"
                    recv["note"] = (f"{CLOSE_ROUND_BAR[market]} 收线的 m60 买点在实盘由 16:45 "
                                    "收盘轮扫描（已过下单时段）；m60 买点次日不补单→不成交")
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                # ★ 反事实测算（2026-12-11 用户）：m60 收盘轮买点次日也补单。
                #   与日线买点同构：限价用次日开盘价，成交判定用次日盘中最低。
                nb = sig.get("next_bar")
                next_day = sig.get("next_day")
                if nb is None or next_day is None:
                    recv["status"] = "待次日补单（无次日数据）"
                    recv["note"] = "收盘轮 m60 买点补单，但窗口内无次日K线，无法补单"
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                n_open, n_low = nb["open"], nb["low"]
                limit = buy_limit(n_open, price, price, cfg, market)
                recv["limit"] = limit
                if n_low > limit:
                    record_unfilled_order(
                        code, Side.BUY, buy_qty(lot, min_amt, n_open), limit,
                        f"{next_day} 09:35:00", sig, price,
                        OrderStatus.CANCELLED,
                        "回放·次日补单未触及限价，撤单")
                    recv["status"] = f"次日补单未成交（次日最低 {n_low:.2f} > 限价 {limit:.2f}）"
                    recv["note"] = (f"收盘轮 m60 买点，次日 {next_day} 补单，"
                                    f"但当日最低 {n_low:.2f} 未回落到限价 {limit:.2f}，不成交")
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                fill_price = min(n_open, limit)
                qty = buy_qty(lot, min_amt, fill_price)
                fill_at = f"{next_day} 09:35:00"
                order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                              limit_price=limit, created_at=fill_at,
                              bar_time=sig["bar_time"], period=sig["period"],
                              signal_price=price,
                              idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|BUY",
                              note="回放·收盘轮m60买点次日补单·盘中触及")
                broker.submit(order)
                fee = broker._fee(Side.BUY, fill_price * qty, code)
                broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                                  filled_at=fill_at)
                store.append(order)
                recv["status"] = "买入成交·次日补单"
                recv["close"] = fill_price
                recv["note"] = (f"收盘轮 m60 买点，次日 {next_day} 补单，"
                                f"盘中最低 {n_low:.2f} 触及限价 {limit:.2f}，"
                                f"成交 @ {fill_price:.2f}")
                add_fill(order, fill_at, slot_ts)
            else:
                # m60 买点：盘中信号 → 当日后续 K 线撮合
                qty = buy_qty(lot, min_amt, price)
                limit = buy_limit(price, price, prev_close, cfg, market)
                recv["limit"] = limit
                # judge_fill_timed：成交价 + 真实成交时间（后续触及那根K线时点）
                status, fill_price, fill_time = judge_fill_timed(
                    "BUY", price, limit, sig.get("after_bars") or [], day, market, slot_ts)
                if status == "CANCELLED":
                    lows = [b.get("low") for b in (sig.get("after_bars") or [])]
                    low_txt = min(lows) if lows else "N/A"
                    record_unfilled_order(
                        code, Side.BUY, qty, limit, slot_ts, sig, price,
                        OrderStatus.CANCELLED,
                        "回放·信号确认后挂单未触及限价，收盘撤单")
                    recv["status"] = ("收盘撤单·未成交"
                                      f"（限价 {limit:.2f}，信号确认价 {price:.2f}，"
                                      f"当日最低 {low_txt} > 限价）")
                    recv["note"] = (f"挂单 {limit:.2f} 但信号确认后当日价格从未回落到限价"
                                    f"（确认价 {price:.2f}，当日最低 {low_txt}）→ 收盘撤单")
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                fill_at = fill_time or slot_ts
                order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                              limit_price=limit, created_at=slot_ts,
                              bar_time=sig["bar_time"], period=sig["period"],
                              signal_price=price,
                              idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|BUY",
                              note="回放·信号确认后成交")
                broker.submit(order)
                fee = broker._fee(Side.BUY, fill_price * qty, code)
                broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                                  filled_at=fill_at)
                store.append(order)
                recv["status"] = "买入成交"
                recv["close"] = fill_price
                if fill_price != price:
                    recv["note"] = (f"成交价 {fill_price:.2f}（信号确认价 {price:.2f}，"
                                    f"限价 {limit:.2f}，成交时点 {fill_at[11:16]}）")
                add_fill(order, fill_at, slot_ts)
        else:  # SELL —— 对齐实盘「下浮限价挂单 + 当日/后续撮合 + 次日补单」
            pos = acc.positions.get(code)
            avail = pos.available if pos else 0
            frozen = pos.frozen if pos else 0
            if avail <= 0:
                if pos is None or pos.qty <= 0:
                    recv["status"] = "无持仓"
                elif frozen > 0:
                    recv["status"] = "T+1限制，跳过"    # 全冻结：当日买入不可卖
                else:
                    recv["status"] = "无持仓"
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            # ★ 反事实测算：卖点价相对成本小亏(<阈值) → 过滤不卖、继续持有。
            #   盈利或亏损≥阈值照常卖。默认阈值 0 时 is_small_loss 恒 False。
            if is_small_loss(price, pos.cost_price):
                loss = (pos.cost_price - price) / pos.cost_price * 100
                recv["status"] = "小亏过滤·不卖"
                recv["note"] = (f"卖点价 {price:.3f} 相对成本 {pos.cost_price:.3f} "
                                f"亏损 {loss:.2f}% < {filter_small_loss_pct*100:.0f}% → 过滤不卖")
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            # ★ 反事实测算：T+2 锁仓——买入当日(held=0)+下个交易日(held=1)
            #   都不卖，第 3 个交易日起才可卖。独立于 available（港股 T+0 也拦）。
            if is_t_plus2_locked(pos, day):
                held = trading_days_since(pos.buy_date, date.fromisoformat(day),
                                          lambda d: market_open_on(d, market_of(code)))
                recv["status"] = "T+2锁仓·不卖"
                recv["note"] = (f"买入后仅 {held} 个交易日(<2)，T+2 锁仓不卖、继续持有")
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            market = market_of(code)
            nb = sig.get("next_bar")
            next_price = sig.get("next_day_close")
            next_day = sig.get("next_day")
            n_open = nb["open"] if nb else None
            n_high = nb["high"] if nb else None

            # 卖单能否成交的判定：当日 K 线触及(s_limit) / 次日补单。
            #   补单价用次日开盘价算（≈9:35 实时价）；成交用次日盘中最高价判触及——
            #   high ≥ 限价即成交（2026-12-10 用户口径，对齐实盘挂单盘中成交）。
            if sig["period"] == "daily" or is_close_round_m60(sig, market):
                # ★ 日线卖点 / 收盘轮 m60 卖点：收盘后产生 → 次日 9:35 补单。
                #   收盘轮 m60 卖点（A股15:00/港股16:00收线）实盘 16:45 才扫描，
                #   已过下单时段→写 pending；m60 卖点次日补单（用户口径）→走这里。
                if nb is None or next_day is None:
                    recv["status"] = "待次日补单（无次日数据）"
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                if sig["period"] == "m60":
                    # ★ 收盘轮 m60 卖点次日补单：后续不会再补单，挂单价按补单
                    #   当下实时价(n_open≈9:35)下浮 limit_pct，不受信号价下浮1%限制
                    #   （2026-12-10 用户口径，对齐实盘 refill_cancelled_sells）。
                    s_limit = sell_limit_backfill(n_open, cfg, market)
                else:
                    # 日线卖点补单逻辑不变（仍用当日 sell_limit 口径）
                    s_limit = sell_limit(n_open, price, cfg, market)
                recv["limit"] = s_limit
                fill_at = f"{next_day} 09:35:00"
            else:
                # 盘中 m60 卖点：当日后续 K 线撮合（judge_fill_timed 带真实成交时间）
                s_limit = sell_limit(price, price, cfg, market)
                recv["limit"] = s_limit
                fill_status, fill_price, fill_time = judge_fill_timed(
                    "SELL", price, s_limit, sig.get("after_bars") or [], day, market, slot_ts)
                if fill_status == "FILLED":
                    fill_at = fill_time or slot_ts
                    order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                                  limit_price=s_limit, created_at=slot_ts,
                                  bar_time=sig["bar_time"], period=sig["period"],
                                  signal_price=price,
                                  idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|SELL",
                                  note="回放·下浮限价挂单后成交")
                    broker.submit(order)
                    fee = broker._fee(Side.SELL, fill_price * avail, code)
                    broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                                      filled_at=fill_at)
                    store.append(order)
                    recv["status"] = "T+1限制，部分挂单" if frozen > 0 else "卖出成交"
                    if fill_price != price:
                        recv["note"] = (f"限价 {s_limit:.3f} 触及成交 "
                                        f"（信号价 {price:.3f}，成交时点 {fill_at[11:16]}）")
                    add_fill(order, fill_at, slot_ts)
                    decisions.append(recv)
                    by_slot.setdefault(slot_ts, []).append(recv)
                    continue
                # 当日未触及 → 挂单中 → 次日补单
                fill_at = f"{next_day} 09:35:00" if next_day else ""

            # —— 次日补单成交（daily 直接走这里；m60 未触及时走这里）——
            # 盘中触及即成交：次日盘中最高 high ≥ 限价即成交，成交价 = max(开盘, 限价)。
            # m60 标的 next_bar 是次日第一根 m60 K 线，需把当日全部 m60 K 线的高低点纳入；
            # 这里先用首根 K 线（与「9:35 补单窗口」一致，避免跨天后视）。
            if nb is None or next_day is None:
                record_unfilled_order(
                    code, Side.SELL, avail, s_limit, slot_ts, sig, price,
                    OrderStatus.SUBMITTED,
                    "回放·当日未触及挂单中，窗口内无次日K线，无法补单")
                recv["status"] = "挂单中·待次日补单（无次日数据）"
                recv["note"] = (f"限价 {s_limit:.3f} 当日未触及挂单中，"
                                "窗口内无次日K线，无法补单")
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            if sig["period"] == "m60":
                # ★ 盘中 m60 当日未触及→次日补单：当日限价用的是信号价口径，
                #   补单须按 n_open 重算为「不受下浮1%限制」的挂单价
                #   （后续不会再补单；收盘轮 m60 在上方已设同值，这里重算幂等）。
                #   daily 卖点补单逻辑不变，仍沿用上方 sell_limit(n_open, price)。
                s_limit = sell_limit_backfill(n_open, cfg, market)
                recv["limit"] = s_limit
            if n_high < s_limit:
                # 次日盘中最高都没到限价 → 补单不成交，保持挂单中
                record_unfilled_order(
                    code, Side.SELL, avail, s_limit, slot_ts, sig, price,
                    OrderStatus.SUBMITTED,
                    "回放·当日及次日补单均未触及限价，保持挂单中")
                recv["status"] = "挂单中·次日补单未成交"
                recv["note"] = (f"当日限价 {s_limit:.3f} 未触及；次日 {next_day} "
                                f"盘中最高 {n_high:.3f} 仍低于限价，补单未成交")
                pending_all.append({
                    "symbol": code, "name": names.get(code, code), "side": "SELL",
                    "qty": avail, "limit": s_limit, "risk": False,
                    "at": slot_ts, "slot_ts": slot_ts,
                })
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            fill_price = max(n_open, s_limit)   # 触及即成交：开盘已在限价上方按开盘价，否则按限价
            order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                          limit_price=s_limit, created_at=slot_ts,
                          bar_time=sig["bar_time"], period=sig["period"],
                          signal_price=price,
                          idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|SELL",
                          note="回放·次日补单·盘中触及成交")
            broker.submit(order)
            fee = broker._fee(Side.SELL, fill_price * avail, code)
            broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                              filled_at=fill_at)
            store.append(order)
            recv["status"] = "卖出成交·次日补单"
            recv["note"] = (f"当日限价 {s_limit:.3f} 未触及/日线收盘后信号，"
                            f"次日 {next_day} 盘中最高 {n_high:.3f} 触及限价，"
                            f"补单 @ {fill_price:.3f} 成交")
            add_fill(order, fill_at, slot_ts)

        decisions.append(recv)
        by_slot.setdefault(slot_ts, []).append(recv)

    # 收尾日切 + 净值快照
    if last_day is not None:
        broker.settle()
    if not dry:
        from domains.common.api import   flows
        f = flows(store)
        mv = acc.market_value
        # 净值快照用注入制（2026-12-08 用户口径）：分母=本金+追加注入，
        # pnl = 账户现金+市值−真实本金
        store.append_equity(acc, f["total_invested"],
                            round(acc.cash + mv - f["base_cash"], 2))

    # 写扫描看板记录：每个扫描时点一轮，还原真实"一天多轮"
    if not dry:
        for slot_ts in sorted(by_slot):
            items = by_slot[slot_ts]
            day = slot_ts[:10]
            hhmm = slot_ts[11:16]
            slot_fills = [{k: v for k, v in f.items() if k != "slot_ts"}
                          for f in fills_all if f.get("slot_ts") == slot_ts]
            slot_pending = [{k: v for k, v in p.items() if k != "slot_ts"}
                            for p in pending_all if p.get("slot_ts") == slot_ts]
            hits = [i for i in items if i.get("signal")]
            record = {
                "ts": slot_ts, "date": day, "time": hhmm,
                "cn": True, "hk": True, "scope": "回放(全部周期)",
                "pushed": len(hits), "failed": 0, "failures": [],
                "items": items, "fills": slot_fills, "pending": slot_pending,
                "manual": True,
                "note": (f"空仓回放·买单三重封顶/卖点下浮限价挂单"
                         f"（{len(items)} 个信号）"),
            }
            with scan_log.HISTORY.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        # 重放后刷新持仓最新股价（2026-12-09 用户要求：推送前更新最新价）。
        # 失败只记日志，不影响重放；成功后重新渲染看板使最新价上板。
        try:
            from tools import refresh_real_prices as rrp
            rrp.main()
        except Exception as exc:  # noqa: BLE001 - 刷新失败不影响重放主流程
            print(f"⚠ 刷新持仓最新股价失败: {exc}")
        scan_log.render_board()

        # 重放后同步腾讯文档看板（2026-12-09 用户要求：与本地看板一致）。
        # 失败只记日志，不影响重放主流程。只在非 dry 时推送。
        try:
            from domains.dashboard.api import   push_board
            if push_board():
                print("✓ 腾讯文档看板已同步刷新")
            else:
                print("⚠ 腾讯文档看板同步失败（见 logs/board_push.log），本地看板已更新")
        except Exception as exc:  # noqa: BLE001 - 推送失败不影响重放
            print(f"⚠ 腾讯文档看板同步异常: {exc}")

    buys = sum(1 for f in fills_all if f["side"] == "BUY")
    sells = sum(1 for f in fills_all if f["side"] == "SELL")
    risk_exits = sum(1 for f in fills_all if f.get("risk"))
    return {
        "signals": len(signals), "buys": buys, "sells": sells,
        "risk_exits": risk_exits,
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

    # ★ 正式重放前置保护（2026-12-10）：必须在干净流水上开始。
    #   历史事故：直接跑本脚本跳过 reset，append 把订单流水写脏（81 组重复），
    #   账本却每次从 0 覆盖 → 看板两个盈亏对不上。dry 用临时账本，不受影响。
    if not args.dry:
        dirty = guard_clean_state(OrderStore())
        if dirty:
            script = (Path.home() / ".workbuddy/skills/wave-monitor-reset-replay"
                      / "scripts/run_reset_replay.sh")
            print("✗ 正式重放拒绝执行：以下文件非空，直接重放会 append 污染订单流水：")
            for d in dirty:
                print(f"    - {d}")
            print("请先走清零流程（自动备份 → reset → 重放 → 刷看板 → 推送）：")
            print(f"  bash {script} {args.start} {args.end} --yes")
            print("或手动：")
            print("  .venv/bin/python tools/reset_paper.py --keep __NONE__ --yes")
            print("  : > logs/scan_history.jsonl")
            return 2

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("replay")
    cfg = load_config(args.config)
    signals, frames = collect_signals(cfg, args.start, args.end, logger)

    # dry：账本指向系统临时目录，跑完即删——真实 data/ 与 output/ 一个字节都不碰
    tmp = None
    run_store = None
    if args.dry:
        import tempfile
        tmp = tempfile.TemporaryDirectory(prefix="wave-replay-dry-")
        run_store = OrderStore(data_dir=Path(tmp.name))
    try:
        result = replay(cfg, signals, frames, logger, dry=args.dry,
                        store=run_store, start=args.start, end=args.end)
    finally:
        if tmp is not None:
            tmp.cleanup()

    print("\n=== 回放处置 ===")
    for d in result["decisions"]:
        # 用真实交易时刻展示（daily=18:30、m60=K线时点），不用 bar 的 00:00；
        # d["bar"] 是 K 线标识（幂等键用），不是处置时刻（2026-12-10）。
        show_ts = signal_slot_ts(d)
        print(f"  {show_ts}  {d['code']:<8} {d['period']:<5} "
              f"{d['signal']:<4} @ {d['close']:>9.3f}  {d['status']}")
    print("\n=== 模拟成交 ===")
    for f in result["fills"]:
        print(f"  {f['at']}  {f['symbol']:<8} {f['side']:<4} {f['qty']:>6} 股 "
              f"@ {f['price']:.3f}  费 {f['fee']:.2f}")
    acc = result["account"]
    print(f"\n信号 {result['signals']} 个 → 买入 {result['buys']} 笔 / 卖出 {result['sells']} 笔"
          f"（其中风控退出 {result['risk_exits']} 笔）")
    print(f"期末持仓：{ {k: v['qty'] for k, v in acc['positions'].items()} }")
    print(f"期末市值：{acc['market_value']:.2f}  现金：{acc['cash']:.2f}")
    if args.dry:
        print("\n[dry] 未写账本/看板（临时账本已销毁）")
    else:
        print("\n已写入账本 + 扫描看板：output/扫描看板.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

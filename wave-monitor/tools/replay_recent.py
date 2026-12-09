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
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from broker import Account, Fill, Order, OrderStatus, Side  # noqa: E402
from broker.paper import PaperBroker  # noqa: E402
from fill_rules import (buy_limit, sell_limit, judge_fill,
                        within_session)  # noqa: E402
from kline_cache import KlineCache  # noqa: E402
from main import calculate  # noqa: E402
from order_store import OrderStore  # noqa: E402
from utils import PROJECT_DIR, load_config, market_of  # noqa: E402
import scan_log  # noqa: E402

DAILY_FMT = "%Y-%m-%d"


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
# 本脚本只保留「从 K 线缓存取昨收」的 _prev_close 等取数逻辑。


def _buy_qty(broker: PaperBroker, trader_cfg: dict, symbol: str, price: float) -> int:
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
    """单标的在手数上限（含当日已成交买单），与 TradeEngine 一致。

    2026-12-09 用户改：移除 max_units_per_symbol 手数上限，恒返回 True
    （加仓只受 _buy_qty 的「最多 min_buy_amount」约束）。保留函数签名
    以兼容调用方。
    """
    return True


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
            res = calculate(df, cfg, period, code=code)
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
                # 次日补单价：信号后「下一交易日」第一根 K 线的收盘（≈次日开盘可成交价）
                next_day_close = None
                if after is not None and len(after) > 0:
                    later = after[after["time"].astype(str).str[:10] > day]
                    if len(later) > 0:
                        next_day_close = float(later.iloc[0]["close"])
                out.append({
                    "code": code, "name": name, "period": period,
                    "bar_time": ts, "day": day,
                    "signal": "BUY" if bool(row["buy"]) else "SELL",
                    "close": float(row["close"]),
                    "open": float(row.get("open") or row["close"]),
                    "low": float(row.get("low") or row["close"]),
                    "after_bars": after_bars,
                    "next_day_close": next_day_close,
                    "has_after": len(after_bars) > 0,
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
    pending_all: list[dict] = []  # 挂单中的卖单（未成交，待次日补单），供看板 pending 行
    decisions: list[dict] = []   # 每条信号的处置，供日志/看板
    by_slot: dict[str, list[dict]] = {}   # 按扫描时点分轮，还原真实"一天多轮"
    last_day = None
    cache = KlineCache()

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
                "status": "", "ma7": None, "limit": None}
        if side == "BUY":
            # 2026-12-09 用户改：移除 max_units_per_symbol 手数上限，
            # _can_buy 恒返回 True，不再有"加仓受限(手数上限)"拦截。
            qty = _buy_qty(broker, trader_cfg, code, price)
            # 三重封顶：与实盘共用 fill_rules.buy_limit
            market = market_of(code)
            prev_close = _prev_close(cache, code, day)   # day=信号日，取该日前真实昨收
            limit = buy_limit(price, price, prev_close, cfg, market)
            recv["limit"] = limit      # 挂单价，供看板挂单结果行展示
            # 成交判定：与实盘共用 fill_rules.judge_fill（内置当日收盘边界）
            status, fill_price = judge_fill("BUY", price, limit,
                                            sig.get("after_bars") or [], day, market)
            if status == "CANCELLED":
                # 当日收盘前价格从未触及限价 → 收盘撤单（对齐实盘 run_matcher）
                lows = [b.get("low") for b in (sig.get("after_bars") or [])]
                low_txt = min(lows) if lows else "N/A"
                recv["status"] = ("收盘撤单·未成交"
                                  f"（限价 {limit:.2f}，信号确认价 {price:.2f}，"
                                  f"当日最低 {low_txt} > 限价）")
                recv["note"] = (f"挂单 {limit:.2f} 但信号确认后当日价格从未回落到限价"
                                f"（确认价 {price:.2f}，当日最低 {low_txt}）→ 收盘撤单")
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            order = Order(order_id="", symbol=code, side=Side.BUY, qty=qty,
                          limit_price=limit, created_at=sig["bar_time"] + ":00",
                          bar_time=sig["bar_time"], period=sig["period"],
                          signal_price=price,
                          idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|BUY",
                          note="回放·信号确认后成交")
            broker.submit(order)
            fee = broker._fee(Side.BUY, fill_price * qty, code)
            broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                              filled_at=sig["bar_time"] + ":00")
            store.append(order)
            recv["status"] = "买入成交"
            recv["close"] = fill_price      # 看板显示实际成交价
            if fill_price != price:
                recv["note"] = (f"成交价 {fill_price:.2f}（信号确认价 {price:.2f}，"
                                f"限价 {limit:.2f}）")
        else:  # SELL —— 2026-12-09 用户改：对齐实盘「下浮限价挂单 + 立即/后续撮合 + 次日补单」
            pos = acc.positions.get(code)
            avail = pos.available if pos else 0
            frozen = pos.frozen if pos else 0
            if avail <= 0:
                if pos is None or pos.qty <= 0:
                    recv["status"] = "无持仓"          # 2026-12-09 精简：去⚠/去"/跳过"
                elif frozen > 0:
                    recv["status"] = "T+1限制，跳过"    # 全冻结：当日买入不可卖
                else:
                    recv["status"] = "无持仓"
                decisions.append(recv)
                by_slot.setdefault(slot_ts, []).append(recv)
                continue
            # 卖单挂单价 = 下浮限价（与实盘共用 fill_rules.sell_limit）
            market = market_of(code)
            s_limit = sell_limit(price, price, cfg, market)
            recv["limit"] = s_limit
            fill_status, fill_price = judge_fill("SELL", price, s_limit,
                                                 sig.get("after_bars") or [], day, market)
            if fill_status == "FILLED":
                order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                              limit_price=s_limit, created_at=sig["bar_time"] + ":00",
                              bar_time=sig["bar_time"], period=sig["period"],
                              signal_price=price,
                              idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|SELL",
                              note="回放·下浮限价挂单后成交")
                broker.submit(order)
                fee = broker._fee(Side.SELL, fill_price * avail, code)
                broker.apply_fill(order, Fill(True, price=fill_price, fee=fee),
                                  filled_at=sig["bar_time"] + ":00")
                store.append(order)
                if frozen > 0:
                    recv["status"] = "T+1限制，部分挂单"
                else:
                    recv["status"] = "卖出成交"
                if fill_price != price:
                    recv["note"] = (f"限价 {s_limit:.3f} 触及成交 "
                                    f"（信号价 {price:.3f}）")
            else:
                # PENDING：挂单中 → 生成 SUBMITTED 卖单，待次日补单
                order = Order(order_id="", symbol=code, side=Side.SELL, qty=avail,
                              limit_price=s_limit, created_at=sig["bar_time"] + ":00",
                              bar_time=sig["bar_time"], period=sig["period"],
                              signal_price=price,
                              idem_key=f"{code}|{sig['period']}|{sig['bar_time']}|SELL",
                              note="回放·下浮限价挂单未触及，待次日补单")
                broker.submit(order)
                store.append(order)   # SUBMITTED，不 apply_fill
                recv["status"] = "挂单中"
                highs = [b.get("high") for b in (sig.get("after_bars") or [])]
                high_txt = max(highs) if highs else "N/A"
                recv["note"] = (f"限价 {s_limit:.3f} 未触及（信号价 {price:.3f}"
                                f"，当日最高 {high_txt}）→ 挂单中待补单")
                pending_all.append({
                    "symbol": code, "name": names.get(code, code), "side": "SELL",
                    "qty": avail, "limit": s_limit, "risk": False,
                    "at": order.created_at, "slot_ts": slot_ts,
                })
                # 次日补单：用下一交易日第一根 K 线收盘价（≈次日可成交价）。
                # 若次日价 ≥ 限价 → 补单成交（对齐实盘 9:35 --backfill 读文件补单）。
                next_price = sig.get("next_day_close")
                if next_price is not None and next_price >= s_limit:
                    fee = broker._fee(Side.SELL, next_price * avail, code)
                    broker.apply_fill(order, Fill(True, price=next_price, fee=fee),
                                      filled_at=f"{sig['day']} 09:35:00")
                    store.append(order)   # 同一 order_id 追加 FILLED 状态行
                    recv["status"] = "卖出成交·次日补单"
                    recv["note"] = (f"当日限价 {s_limit:.3f} 未触及挂单中，"
                                    f"次日补单 @ {next_price:.3f} 成交")
                    # 移除 pending（已补单成交）；成交由底部统一 fills_all.append 处理
                    pending_all[:] = [p for p in pending_all if p["symbol"] != code]
        decisions.append(recv)
        by_slot.setdefault(slot_ts, []).append(recv)

        # 成交才写 fills（挂单中不产生成交流；其独立挂单行由 pending_all 渲染）
        if order.status == OrderStatus.FILLED:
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
            from board_push import push_board
            if push_board():
                print("✓ 腾讯文档看板已同步刷新")
            else:
                print("⚠ 腾讯文档看板同步失败（见 logs/board_push.log），本地看板已更新")
        except Exception as exc:  # noqa: BLE001 - 推送失败不影响重放
            print(f"⚠ 腾讯文档看板同步异常: {exc}")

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

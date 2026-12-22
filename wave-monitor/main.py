#!/usr/bin/env python3
"""波段助手买点监控主入口：拉数 -> 闭合校验 -> 算信号 -> 去重 -> 推送 -> 日志。

用法：
    python3 main.py --once                 # 单次扫描（launchd 每时点调用）
    python3 main.py --once --period m60    # 只跑 60 分钟
    python3 main.py --once --force         # 忽略去重，便于 dry-run 验证消息
    python3 main.py --backtest --code 300750 --period m60
"""

from __future__ import annotations

import argparse
import logging
import sys

from domains.data_feed.api import MarketFetcher
from domains.signals.api import compute_indicators, latest_signal
from domains.kdj_score.api import load_score_config, score_series
from domains.notify.api import Notifier
from domains.common.api import ScanLock
from domains.common.api import StateStore
from domains.dashboard import scan_log
from domains.order_exec.api import TradeEngine
from domains.common.api import(is_today_bar, load_config, market_of, setup_logging,
                   trading_day_status, turnover_multiple, validate_last_bar)

PERIODS = ("m60", "daily")
PERIOD_LABELS = {"m60": "60分钟", "daily": "日线"}
# 补单缺省策略：与 2026-12-09 原硬编码一致（m60 买点不补，其余都补）
BACKFILL_DEFAULTS = {"m60_buy": False, "m60_sell": True,
                     "daily_buy": True, "daily_sell": True}


def rho_for(cfg: dict, period: str) -> float:
    """买入方向的 rho=k2/k1；支持按周期覆盖。"""
    ind_cfg = cfg.get("buy_filter") or cfg.get("indicator") or {}
    overrides = ind_cfg.get("rho_by_period", {}) or {}
    return float(overrides.get(period, ind_cfg.get("rho", 1.0)))


def rho_sell_for(cfg: dict, period: str) -> float:
    """卖出方向阈值；高于买入阈值时形成死区，抑制小波动反复出卖点。"""
    ind_cfg = cfg.get("buy_filter") or cfg.get("indicator") or {}
    overrides = ind_cfg.get("rho_sell_by_period", {}) or {}
    return float(overrides.get(period, ind_cfg.get("rho_sell", rho_for(cfg, period))))


def signal_mode_for(cfg: dict, period: str) -> str:
    """信号口径；支持按周期覆盖（cross / state / ma7）。"""
    ind_cfg = cfg.get("buy_filter") or cfg.get("indicator") or {}
    overrides = ind_cfg.get("signal_mode_by_period", {}) or {}
    return str(overrides.get(period, ind_cfg.get("signal_mode", "state")))


def hold_threshold(cfg: dict, period: str) -> float:
    rule = (cfg.get("buy_filter") or cfg.get("indicator") or {}).get("hold_rule", {}) or {}
    key = "turnover_threshold_60m" if period == "m60" else "turnover_threshold_daily"
    return float(rule.get(key, 1.0 if period == "m60" else 0.5))


def calculate(df, cfg: dict, period: str, code: str | None = None):
    ind_cfg = cfg.get("buy_filter") or cfg.get("indicator") or {}
    rule = ind_cfg.get("hold_rule", {}) or {}
    # KDJ 打分门在编排层算分：signals 保持纯函数，周期由本层保证隔离
    score_min = float(ind_cfg.get("kdj_score_min", 0.0) or 0.0)
    scores = (score_series(df, period=period, cfg=load_score_config())["score"]
              if score_min > 0 else None)
    return compute_indicators(
        df,
        rho=rho_for(cfg, period),
        turnover_threshold=hold_threshold(cfg, period),
        require_bullish=bool(rule.get("require_bullish_candle", True)),
        signal_mode=signal_mode_for(cfg, period),
        rho_sell=rho_sell_for(cfg, period),
        ma7_lead_pct=float(ind_cfg.get("ma7_lead_pct", 0.0)) / 100.0,
        turnover_rel_min=float(ind_cfg.get("turnover_rel_min", 0.0)),
        signal_shift=int(ind_cfg.get("signal_shift", 0) or 0),
        skip_buy_after_sell=bool(ind_cfg.get("skip_buy_after_sell", False)),
        kdj_d_max=float(ind_cfg.get("kdj_d_max", 0.0) or 0.0),
        buy_close_pos_min=float(ind_cfg.get("buy_close_pos_min", 0.0) or 0.0),
        sell_turnover_rel_min=float(ind_cfg.get("sell_turnover_rel_min", 0.0) or 0.0),
        ma7_max_dev_pct=float(ind_cfg.get("ma7_max_dev_pct", 0.0) or 0.0),
        kdj_score_min=score_min,
        kdj_scores=scores,
    )


def run_once(cfg: dict, logger: logging.Logger, period_filter: str | None = None,
             symbol_filter: str | None = None, force: bool = False,
             trade_only: bool = False) -> int:
    status = trading_day_status()
    if not status["any"]:
        logger.info("%s：A 股与港股均休市，跳过本次扫描", status["date"])
        return 0
    logger.info("%s 交易日：A股=%s 港股=%s", status["date"],
                "开市" if status["cn"] else "休市",
                "未知" if status["hk"] is None else ("开市" if status["hk"] else "休市"))

    symbols = [s for s in (cfg.get("symbols") or [])
               if isinstance(s, dict) and s.get("code")]
    if symbol_filter:
        symbols = [s for s in symbols if str(s["code"]) == str(symbol_filter)]
    if not symbols:
        logger.warning("配置中没有有效标的（symbols 为空），未执行扫描")
        return 1

    lock = ScanLock(wait_seconds=(cfg.get("general", {}) or {}).get("lock_wait_seconds", 300),
                    logger=logger)
    if not lock.acquire():
        # 不写看板：这一轮没有真的扫，写进去会破坏「四类之和 = 标的数」的统计
        return 0
    try:
        return _scan(cfg, logger, symbols, period_filter, force, trade_only)
    finally:
        lock.release()


def _scan(cfg: dict, logger: logging.Logger, symbols: list[dict],
          period_filter: str | None, force: bool, trade_only: bool = False) -> int:
    # 构造推送 payload 时要读 ma7_dev_warn_pct 等指标配置，勿删
    ind_cfg = cfg.get("buy_filter") or cfg.get("indicator") or {}
    periods_cfg = cfg.get("periods", {}) or {}
    if period_filter:
        periods = [period_filter]
    else:
        periods = [p for p in PERIODS if (periods_cfg.get(p, {}) or {}).get("enabled", True)]
    periods = [p for p in periods
               if (periods_cfg.get(p, {}) or {}).get("push", True)]
    if not periods:
        logger.info("本周期没有启用推送的周期，跳过本次扫描")
        return 0
    # 两个周期彻底分离：一次只取本轮周期的数据，绝不跨周期取数
    # （60 分钟轮次不看日线，18:30 的日线轮次不看 60 分钟）
    logger.info("本轮扫描周期：%s（只取该周期行情）",
                "、".join(PERIOD_LABELS.get(p, p) for p in periods))

    fetcher = MarketFetcher(cfg, logger)
    notifier = Notifier(cfg, logger)
    if not notifier.ready:
        logger.warning("未读到企业微信 webhook key（%s），本轮所有推送都会失败；"
                       "请把 key 写入 ~/.env",
                       (cfg.get("notify", {}) or {}).get("webhook_key_env", "WECOM_WEBHOOK_KEY"))
    store = StateStore(logger=logger)
    trader = TradeEngine(cfg, logger) if (cfg.get("trade") or {}).get("enabled") else None
    if trader:
        trader.prepare()
        logger.info("模拟盘已启用：不设本金上限，下单时段 %s，标的 %s",
                    "-".join(trader.order_window or ("不限",)),
                    "全部监测标的" if not trader.symbols
                    else "、".join(sorted(trader.symbols)))
    scanned: dict[str, dict] = {}
    failures: list[str] = []
    items: list[dict] = []   # 本次扫描逐项结果，供看板留档
    pushed = 0
    codes = [str(s["code"]) for s in symbols]

    for period in periods:
        # 同一周期一次批量取数：缓存已覆盖最新收线的标的直接不发请求
        batch = fetcher.fetch_batch(codes, period)
        scanned[period] = batch
        for sym in symbols:
            code, name = str(sym["code"]), str(sym.get("name") or sym["code"])

            # ★ 按标的的 period 字段过滤：日线标的只跑 daily、m60 标的只跑 m60
            #   period="both" 或省略时两个周期都跑（默认行为）
            symbol_period = str(sym.get("period") or "both")
            if symbol_period != "both" and symbol_period != period:
                logger.debug("%s %s 跳过（标的配置为 %s 周期）",
                             code, period, symbol_period)
                continue
            # 仅观察标的：仍参与上面的批量取数（缓存更新供看板算涨跌），
            # 但不算指标、不推送、不下单、不记 scan_history（2026-12-12 用户）。
            if str(sym.get("mode") or "trade") == "observe":
                logger.debug("%s %s 仅观察，跳过信号计算", code, period)
                continue
            try:
                df, source = batch.get(code, (None, "skipped"))
                if source == "skipped":
                    # 本轮触发了上游限频且没有可用缓存，单独标记，便于看板统计
                    logger.info("%s %s 限频跳过（无可用缓存）", code, period)
                    items.append(dict(code=code, name=name, period=period,
                                      status="限频跳过"))
                    continue
                ok, reason, clean = validate_last_bar(df, period, market=market_of(code))
                if not ok or clean.empty:
                    logger.info("%s %s 跳过：%s", code, period, reason)
                    items.append(dict(code=code, name=name, period=period,
                                      status=f"跳过：{reason}"))
                    continue

                sig = latest_signal(calculate(clean, cfg, period, code=code))
                if sig is None:
                    logger.info("%s %s: 有效 K 线不足，无法计算指标", code, period)
                    items.append(dict(code=code, name=name, period=period,
                                      status="跳过：K 线不足"))
                    continue

                bar_time = sig["time"]

                if trade_only:
                    # 补单模式：上一交易日信号次日执行。不推送、不推进推送水位，
                    # 只把信号交给交易引擎（幂等键防止重复下单）。
                    # 补单策略从 backfill 配置读取（默认行为=原硬编码）：
                    #   m60_buy=False / m60_sell=True / daily_buy=True / daily_sell=True
                    if sig["signal"] and trader:
                        backfill_cfg = cfg.get("backfill") or {}
                        b_key = f"{period}_{sig['signal'].lower()}"
                        if not bool(backfill_cfg.get(b_key, BACKFILL_DEFAULTS.get(b_key, True))):
                            logger.debug("%s %s %s 按 backfill 配置不补单", code, bar_time, b_key)
                            continue
                        try:
                            trader.on_signal(
                                {"symbol": code, "period": period,
                                 "signal": sig["signal"], "close": sig["close"],
                                 "time": bar_time}, bar_time,
                                bypass_window=bool(backfill_cfg.get("bypass_window", True)))
                        except Exception as exc:  # noqa: BLE001
                            logger.exception("补单失败 %s %s: %s", code, period, exc)
                        items.append(dict(code=code, name=name, period=period,
                                          bar=bar_time, signal=sig["signal"],
                                          state=sig["state"], close=sig["close"],
                                          status="补单"))
                    continue

                if not force and not store.should_push(code, period, bar_time):
                    logger.debug("%s %s %s 已处理，跳过去重", code, period, bar_time)
                    continue

                if not sig["signal"]:
                    logger.info("%s %s %s 无买卖信号，状态：%s", code, period, bar_time,
                                sig["state"])
                    store.mark(code, period, bar_time, None)
                    items.append(dict(code=code, name=name, period=period, bar=bar_time,
                                      state=sig["state"], close=sig["close"],
                                      signal=None, status="无信号"))
                    continue

                # 只推当日信号：数据滞后或节假日残留的旧 K 线一律不推
                if not is_today_bar(bar_time):
                    logger.info("%s %s %s 信号日期不是今天，不推送", code, period, bar_time)
                    store.mark(code, period, bar_time, None)
                    items.append(dict(code=code, name=name, period=period, bar=bar_time,
                                      signal=None, state=sig["state"], close=sig["close"],
                                      status=f"非当日({str(bar_time)[:10]})，不推"))
                    continue

                payload = {
                    **sig,
                    "turnover_rel": turnover_multiple(clean),
                    "ma7_dev_warn_pct": float(ind_cfg.get("ma7_dev_warn_pct", 0.0) or 0.0),
                    "symbol": code,
                    "name": name,
                    "period": period,
                    "rho": rho_for(cfg, period),
                    "rho_sell": rho_sell_for(cfg, period),
                    "signal_mode": signal_mode_for(cfg, period),
                    "source": source,
                }

                logger.info("%s %s 命中 %s @ %s 价格 %.2f", code, period,
                            sig["signal"], bar_time, sig["close"])
                trade_note = ""
                if trader:
                    try:
                        trader.on_signal(payload, bar_time)
                    except Exception as exc:  # noqa: BLE001 - 下单失败不影响推送
                        logger.exception("模拟盘下单失败 %s %s: %s", code, period, exc)
                    # 未挂单原因（无持仓 / T+1 冻结 / 非交易时段）随信号落档，
                    # 看板上显示「未挂单·原因」而不是空白（2026-12-14 用户）。
                    trade_note = trader.take_signal_note(
                        code, period, bar_time, sig["signal"])
                if notifier.send_signal(payload):
                    store.mark(code, period, bar_time, sig["signal"])
                    pushed += 1
                    items.append(dict(code=code, name=name, period=period, bar=bar_time,
                                      signal=sig["signal"], state=sig["state"],
                                      close=sig["close"], ma7=sig.get("ma7"),
                                      trade_note=trade_note, status="已推送"))
                else:
                    failures.append(f"{name}({code}) {PERIOD_LABELS[period]} 推送失败")
                    items.append(dict(code=code, name=name, period=period, bar=bar_time,
                                      signal=sig["signal"], state=sig["state"],
                                      close=sig["close"], ma7=sig.get("ma7"),
                                      trade_note=trade_note, status="失败：推送失败"))
            except Exception as exc:  # noqa: BLE001 - 单标的失败不影响其他
                logger.exception("%s %s 处理失败: %s", code, period, exc)
                failures.append(f"{name}({code}) {PERIOD_LABELS[period]} 行情失败: {exc}")
                items.append(dict(code=code, name=name, period=period,
                                  status=f"失败：{exc}"))

    if failures:
        notifier.send_alert(failures)
    logger.info("扫描完成：推送 %d 条，失败 %d 项", pushed, len(failures))
    fills = trader.on_scan_end(scanned) if trader else []
    # 补单模式：重挂昨日收盘撤单的 m60 卖单（2026-12-09 用户口径：
    # 产生卖点就要尽可能卖出止损；挂单价=实时价×(1-limit_pct)）。
    # 放在 on_scan_end 之后：_risk_exits 可能已按新幂等键重挂，这里检测
    # 已有在挂卖单则跳过，避免重复。
    if trade_only and trader:
        try:
            refills = trader.refill_cancelled_sells()
            if refills:
                logger.info("补单重挂 %d 笔昨日撤单卖单：%s",
                            len(refills),
                            ", ".join(f"{r['symbol']} {r['qty']}股@{r['limit']:.2f}"
                                      for r in refills))
        except Exception as exc:  # noqa: BLE001 - 补单失败不影响扫描主流程
            logger.warning("补单重挂昨日撤单卖单失败: %s", exc)
    pending = trader.pending_orders() if trader else []
    # 收盘市场总结（四大指数纯技术观察）：仅 18:30 日线全量轮执行，异常不影响主扫描。
    if "daily" in periods and not trade_only and (cfg.get("market_trend") or {}).get("enabled"):
        try:
            from domains.market_trend.api import run_daily
            run_daily(cfg, logger)
        except Exception as exc:  # noqa: BLE001 - 总结失败不影响扫描/推送/账本
            logger.warning("收盘市场总结生成失败：%s", exc)
        if (cfg.get("industry_trend") or {}).get("enabled"):
            try:
                from domains.industry_trend.api import run_daily as run_industry_daily
                run_industry_daily(cfg, logger)
            except Exception as exc:  # noqa: BLE001 - 行业强弱失败不影响主扫描
                logger.warning("行业强弱/三Tab总结生成失败：%s", exc)
    scan_log.record_run(items, pushed, failures, period_filter,
                        fills=fills, pending=pending)
    logger.info("本次结果已记入看板：output/扫描看板.html")
    return 1 if failures else 0


def run_matcher_once(cfg: dict, logger: logging.Logger, dry: bool = False) -> int:
    """只撮合已挂单：不取 K 线、不算指标、不推信号（2026-12-08 方案 A+）。

    dry=True 时全程只读：不 prepare（日切会写账本）、不落库、不推送。
    """
    status = trading_day_status()
    if not status["any"]:
        logger.info("%s：A 股与港股均休市，跳过撮合", status["date"])
        return 0
    lock = ScanLock(wait_seconds=0, logger=logger)   # 抢不到锁立即退出，不与扫描排队
    if not lock.acquire():
        logger.info("另一扫描/撮合实例正在运行，本次撮合跳过")
        return 0
    try:
        trader = TradeEngine(cfg, logger)
        if not dry:
            trader.prepare()
        res = trader.run_matcher(dry=dry)
        logger.info("撮合完成：成交 %d 笔，重挂 %d 笔，撤单 %d 笔（请求 %d 次）",
                    len(res["fills"]), len(res["refills"]),
                    len(res["cancels"]), res["requests"])
        # 有真实成交 → 刷新腾讯文档看板（带防抖，合并极短时间内多笔成交）
        # 无成交不刷（避免每 5 分钟都推一次持仓微变）；dry 全程只读不推
        if res["fills"] and not dry:
            _refresh_board_for_match(cfg, logger)
        return 0
    finally:
        lock.release()


def run_backfill_once(cfg: dict, logger: logging.Logger, dry: bool = False) -> int:
    """补单：读补单文件，逐条执行交易时段外的买卖点（2026-12-09 用户改）。

    9:35 开盘后由 launchd 调用。幂等由 TradeEngine.on_signal 的
    symbol|period|bar_time|signal 键挡住；每条执行后标记 done。
    同时重挂昨日收盘撤单的 m60 卖单（保留原补单能力）。
    dry=True 时只读不写（验收用）。
    """
    status = trading_day_status()
    if not status["any"]:
        logger.info("%s：A 股与港股均休市，跳过补单", status["date"])
        return 0
    lock = ScanLock(wait_seconds=0, logger=logger)
    if not lock.acquire():
        logger.info("另一扫描/撮合实例正在运行，本次补单跳过")
        return 0
    try:
        trader = TradeEngine(cfg, logger)
        if not dry:
            trader.prepare()
        out = trader.backfill_pending(dry=dry)
        # 重挂昨日收盘撤单的 m60 卖单（2026-12-09 用户口径：产生卖点就要卖出止损）
        refills = []
        if not dry:
            try:
                refills = trader.refill_cancelled_sells()
                if refills:
                    logger.info("补单重挂 %d 笔昨日撤单卖单：%s",
                                len(refills),
                                ", ".join(f"{r['symbol']} {r['qty']}股@{r['limit']:.2f}"
                                          for r in refills))
            except Exception as exc:  # noqa: BLE001 - 重挂失败不影响补单主流程
                logger.warning("补单重挂昨日撤单卖单失败: %s", exc)
        logger.info("补单完成：%d 条（重挂 %d 笔）", len(out), len(refills))
        # 有真实补单动作 → 刷新看板
        if (out or refills) and not dry:
            _refresh_board_for_match(cfg, logger)
        return 0
    finally:
        lock.release()


def _refresh_board_for_match(cfg: dict, logger: logging.Logger) -> None:
    """matcher 成交后刷新看板并推腾讯文档（带防抖）。

    买卖点/扫描轮推送不受防抖（有买卖点必刷）；此处只合并「极短时间内
    多笔撮合成交」的重复推送。
    """
    try:
        from domains.dashboard import scan_log
        scan_log.render_board()
        mcfg = (cfg.get("trade", {}) or {}).get("match", {}) or {}
        debounce = max(1, int(mcfg.get("board_push_debounce_seconds", 60) or 60))
        from domains.dashboard.api import push_board_throttled
        pushed = push_board_throttled(debounce)
        logger.info("看板刷新（matcher 成交）：%s",
                    "已推送腾讯文档" if pushed else "防抖跳过（距上次不足冷却期）")
    except Exception as exc:  # noqa: BLE001 - 看板刷新失败不影响撮合结果
        logger.warning("matcher 成交后看板刷新失败: %s", exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="波段助手 B/S 点监控")
    parser.add_argument("--config", help="配置文件路径，默认 wave-monitor/config.yaml")
    parser.add_argument("--once", action="store_true", help="执行一次扫描（默认行为）")
    parser.add_argument("--backtest", action="store_true", help="导出历史指标 CSV 供截图调参")
    parser.add_argument("--period", choices=PERIODS, help="仅运行指定周期")
    parser.add_argument("--symbol", help="仅运行指定代码（调试用）")
    parser.add_argument("--force", action="store_true", help="忽略去重状态，适合 dry-run 验证")
    parser.add_argument("--trade-only", action="store_true", dest="trade_only",
                        help="补单模式：只把信号交给模拟盘，不推送、不推进去重水位")
    parser.add_argument("--live", action="store_true",
                        help="本次临时关闭 dry_run，真实推送（用于验证企微 webhook，不写回配置）")
    parser.add_argument("--match-only", action="store_true", dest="match_only",
                        help="只撮合已挂单，不扫描不推送（分级撮合入口）")
    parser.add_argument("--backfill", action="store_true", dest="backfill",
                        help="补单：读补单文件，逐条执行交易时段外的买卖点（9:35 调用）")
    parser.add_argument("--dry", action="store_true",
                        help="与 --match-only 搭配：只判定不落库不推送，用于验收隔离性")
    parser.add_argument("--code", help="回测标的，默认取配置第一只")
    parser.add_argument("--bars", type=int, help="回测 K 线根数")
    parser.add_argument("--output", help="回测 CSV 输出路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.live:
        cfg.setdefault("general", {})["dry_run"] = False
    logger = setup_logging(cfg)
    if args.live:
        logger.warning("--live 已启用：本次将真实推送到企业微信（不修改 config.yaml）")
    logger.info("启动 wave-monitor: dry_run=%s, period=%s",
                cfg.get("general", {}).get("dry_run"), args.period or "all")

    if args.backtest:
        from tools.backtest import run_backtest
        return run_backtest(cfg, args, logger)
    if getattr(args, "backfill", False):
        return run_backfill_once(cfg, logger, dry=bool(getattr(args, "dry", False)))
    if getattr(args, "match_only", False):
        return run_matcher_once(cfg, logger, dry=bool(getattr(args, "dry", False)))
    return run_once(cfg, logger, args.period, args.symbol, args.force,
                    trade_only=bool(getattr(args, "trade_only", False)))


if __name__ == "__main__":
    sys.exit(main())

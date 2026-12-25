"""交易引擎：把买卖信号翻译成模拟盘的委托，并负责撮合与日切。

与推送链路完全解耦——推送成败不影响下单，下单成败也不影响推送。
重复执行靠幂等键 `symbol|period|bar_time|signal` 挡住，而不是靠推送状态。

一次扫描的生命周期：
  1. `prepare()`          读配置、加载账户、必要时日切解冻
  2. `on_signal(...)`     信号命中时下委托（每只每信号最多一次）
  3. `on_scan_end(...)`   用新到的 K 线撮合挂单、刷新持仓市值、追加净值快照
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from domains.candle_shadow.api import load_shadow_config, shadow_at
from domains.matching.broker import Fill, Order, OrderStatus, Side
from domains.notify.notifier import Notifier
from domains.matching.broker.paper import PaperBroker
from domains.matching.fill_rules import buy_limit, sell_limit, sell_limit_backfill
from domains.order_exec.order_store import OrderStore
from domains.order_exec.pending_signals import PendingSignals
from domains.risk_exit.sell_rules import (RiskContext, SellConfig, evaluate_risk,
                        trading_days_since)
from domains.common.utils import PROJECT_DIR, market_of, market_open_on, prev_trading_day

import domains.matching.matcher as matcher
import domains.risk_exit.risk_engine as risk_engine

SETTLE_MARK = PROJECT_DIR / "data" / "paper_last_settle.txt"

DEFAULTS = {
    "enabled": False,
    "mode": "paper",
    "dry_run": False,
    # 2026-12-10 用户口径：现金从 0 起（买入不校验、卖出回笼、不足即补、补额不限）。
    # load_account 仅用此值作「本金基准字段」，账本已存在时只同步 initial_cash 字段、
    # 不动 cash/持仓，故实盘日常运行不会清零现金；flows() 的 base_cash 读此字段=0，
    # injection（补现金）才从 0 起算。
    "initial_cash": 0.0,
    "symbols": [],
    "lot_size": {"default": 100},
    "order": {"limit_pct": 0.001, "timeout_bars": 2},
    "fee": {},
    # 统一撮合（2026-12-08）：交易时间内只要有挂单，每 interval_seconds（默认 300s）撮一次
    "match": {
        "enabled": True,
        "instant": True,              # 下单当下用实时价判一次成交（0 额外请求）
        "interval_seconds": 300,      # 统一撮合间隔（launchd StartInterval 对应 300）
        "source": "quote",            # quote=实时价 / m1=分钟线回溯
        "max_refill": 3,              # 卖单撤单重挂次数上限
        "window": ["09:31", "16:01"], # matcher 有效时段（避开集合竞价）
        "quote_fail_limit": 3,        # 连续取价失败多少个 tick 后本轮退出
    },
}


class TradeEngine:
    def __init__(self, cfg: dict, logger: logging.Logger | None = None,
                 store: OrderStore | None = None):
        self.logger = logger or logging.getLogger("wave-monitor")
        raw = dict(DEFAULTS)
        raw.update((cfg or {}).get("trade") or {})
        self.cfg = raw

        self.enabled = bool(raw["enabled"])
        self.dry_run = bool(raw["dry_run"])
        self.symbols = {str(s) for s in (raw.get("symbols") or [])}
        self.lot_sizes = dict(raw.get("lot_size") or {})
        order_cfg = raw.get("order") or {}
        # 相对「实时价」的让价：买 +0.2%、卖 -0.2%，换取更高成交率
        self.limit_pct = float(order_cfg.get("limit_pct", 0.002))
        # 相对「信号价」的封顶/封底：买最高 +1%、卖最低 -1%，防止极端滑点
        # 2026-12-07 用户改：daily 允许最高上浮 2%，m60 保持 1%
        self.max_slip_pct = float(order_cfg.get("max_slip_pct", 0.01))
        self.max_slip_pct_daily = float(order_cfg.get("max_slip_pct_daily", 0.02))
        # 2026-12-08 用户改：买单追高封顶改用「上一交易日收盘价」，上浮超此比例不追高。
        # 挂单价 = min(实时价×(1+limit_pct), 买点价×(1+max_slip), 昨收×(1+chase_pct))
        self.chase_prev_close_pct = float(
            order_cfg.get("chase_prev_close_pct", 3.0) or 3.0) / 100.0
        self.timeout_bars = max(1, int(order_cfg.get("timeout_bars", 2)))
        # 单笔买入最低金额：一手不足这个数就按整手加倍，避免 5 元最低佣金
        # 吃掉小额交易（44 元的 ETF 被收 5 元 = 11.4%）
        self.min_buy_amount = float(order_cfg.get("min_buy_amount", 0) or 0)
        # 单标的最多持有几手（含在途买单）；0 = 不限。
        # 2026-12-04 中际旭创连续两天各买一手 → 仓位翻倍、假突破亏损失去一半
        # 第二道防线（第一道是买点质量门），默认 1 手。
        # 2026-12-09 用户改：移除手数上限（max_units_per_symbol），单笔股数
        # 只由 _buy_qty 的「最多 min_buy_amount」约束，不再设加仓限制。
        self.max_units = 0
        # 只在这个时段内下单；收盘后的轮次（16:35 / 18:30）只推信号不下单
        win = order_cfg.get("order_window") or []
        self.order_window = tuple(win) if len(win) == 2 else None
        # 港股 16:00 才收盘，比 A 股晚一小时，需要独立的可下单时段
        win_hk = order_cfg.get("order_window_hk") or win
        self.order_window_hk = tuple(win_hk) if len(win_hk) == 2 else None
        # 二次校验：下单前重拉最后一根 K 线，收盘价偏离超限则放弃该信号
        vcfg = raw.get("verify") or {}
        self.verify_enabled = bool(vcfg.get("enabled", True))
        self.verify_drift = float(vcfg.get("drift_pct", 0.001))

        # 分级撮合：配置段可能只写一半，必须与默认值合并（不能直接覆盖）
        mcfg = dict(DEFAULTS["match"])
        mcfg.update(raw.get("match") or {})
        self.match_enabled = bool(mcfg.get("enabled", True))
        self.match_instant = bool(mcfg.get("instant", True))
        # 统一撮合间隔（秒）：交易时间内只要有挂单，每此间隔尝试撮一次
        self.match_interval = max(1, int(mcfg.get("interval_seconds", 300) or 300))
        self.match_source = str(mcfg.get("source") or "quote")
        self.match_max_refill = max(0, int(mcfg.get("max_refill", 3) or 0))
        mwin = mcfg.get("window") or ["09:31", "16:01"]
        self.match_window = tuple(mwin) if len(mwin) == 2 else ("09:31", "16:01")
        self.match_fail_limit = max(1, int(mcfg.get("quote_fail_limit", 3) or 3))

        # 卖出阈值与「该不该卖」的判定统一在 sell_rules.py；
        # 本类只保留执行所需的收盘前窗口与每轮信号状态
        self.sell_cfg = SellConfig.from_config(cfg)
        self.preclose_cn = self.sell_cfg.preclose_cn      # _is_preclose 使用
        self.preclose_hk = self.sell_cfg.preclose_hk
        self._scan_signals: dict[str, str] = {}
        # 信号未挂单的原因（无持仓 / 全部 T+1 冻结 / 非交易时段等）。
        # 按幂等键暂存，main 在 on_signal 后取走写入 scan_history，看板显示
        # 「未挂单·无持仓」而不是笼统的「未挂单」（2026-12-14 用户）。
        self._signal_notes: dict[str, str] = {}

        # ★ 日线标的（2026-12-07 用户改）：这些标的只跑 daily 周期，下单时段放宽到全天
        #   日线信号在收盘后产生，需要挂单等次日成交
        self._daily_symbols = {
            str(s["code"]) for s in (cfg.get("symbols") or [])
            if isinstance(s, dict) and s.get("period") == "daily"
        }

        self.store = store or OrderStore()   # 允许注入，便于测试隔离
        self.pending = PendingSignals()      # 交易时段外信号暂存（次日 9:35 补单）
        # 2026-12-25：当日 SELL 卖点内存缓存（收盘后统一判上影线补单用）
        self._today_sell_signals: dict[str, dict] = {}
        self._shadow_cfg = load_shadow_config()
        self.notifier = Notifier(cfg, self.logger)
        self.names = {str(s["code"]): str(s.get("name") or s["code"])
                      for s in (cfg.get("symbols") or []) if isinstance(s, dict)}
        acc = self.store.load_account(float(raw["initial_cash"]))
        self.broker = PaperBroker(acc, self.store,
                                  fee_cfg=raw.get("fee") or {}, logger=self.logger)
        self._prepared = False
        self._price_cache: dict[str, float] | None = None
        self._westock_cli = str((cfg.get("fetch") or {}).get(
            "westock_cli", "~/.local/bin/westock"))

    @property
    def account(self):
        """账户以 broker 持有的那份为准，避免两个引用不同步。"""
        return self.broker.account

    @account.setter
    def account(self, acc) -> None:
        self.broker.account = acc

    # ---------------------------------------------------------------- 生命周期

    def prepare(self) -> None:
        """每轮扫描开始时调用一次：日切解冻。"""
        if self._prepared:
            return
        self._prepared = True
        today = datetime.now().strftime("%Y-%m-%d")
        last = ""
        try:
            if SETTLE_MARK.exists():
                last = SETTLE_MARK.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        if last != today:
            self.broker.settle()
            try:
                SETTLE_MARK.parent.mkdir(parents=True, exist_ok=True)
                SETTLE_MARK.write_text(today, encoding="utf-8")
            except OSError:
                pass
        # 首次运行保证快照存在（空仓时也写一次，避免每次重新初始化）
        self.store.save_account(self.account)

    @staticmethod
    def _signal_key(symbol: str, period: str, bar_time: str, signal: str) -> str:
        return f"{symbol}|{period}|{bar_time}|{signal}"

    def set_signal_note(self, payload: dict, bar_time: str, signal: str,
                        note: str = "") -> None:
        """记录/清除某条信号未挂单的原因，供看板展示。"""
        key = self._signal_key(str(payload.get("symbol") or ""),
                               str(payload.get("period") or ""),
                               str(bar_time), signal)
        if note:
            self._signal_notes[key] = note
        else:
            self._signal_notes.pop(key, None)

    def take_signal_note(self, symbol: str, period: str, bar_time: str,
                         signal: str) -> str:
        """取出并清除执行说明（只取一次，避免重复信号串台）。"""
        return self._signal_notes.pop(
            self._signal_key(str(symbol), str(period), str(bar_time), str(signal)), "")

    def on_signal(self, payload: dict, bar_time: str, *,
                  bypass_window: bool = False,
                  force_backfill: bool = False) -> Order | None:
        """信号命中时的处理（2026-12-09 用户改：卖点出现立刻挂单）。

        BUY：正常下买单。
        SELL（MA7 下穿）：不再只标记，而是**立即下卖单**（对称于 BUY），
        挂单价 = 实时价 × (1 - limit_pct)，复用 match_instant 立即撮合。
        历史 2026-12-06 口径「只记 _scan_signals 不下单」已废弃；
        若需回退到「等确认一根」可改回调用 _risk_exits 的 MA7 分支。

        bypass_window: True 时跳过下单时段检查（用于 --trade-only 补单模式，
                       次日开盘前 9:25 执行昨收信号）。
        force_backfill: True 表示「收盘日K上影线强制补单」，使用独立幂等键，
                       绕过当日卖单的幂等拦截（2026-12-25 用户口径）。
        """
        symbol = str(payload.get("symbol") or "")
        signal = str(payload.get("signal") or "")
        if signal in ("BUY", "SELL"):
            self.set_signal_note(payload, bar_time, signal)  # 清掉上次残留
        if not self.enabled:
            self.set_signal_note(payload, bar_time, signal, "模拟盘未启用")
            return None
        if self.symbols and symbol not in self.symbols:
            self.set_signal_note(payload, bar_time, signal, "未纳入模拟盘标的")
            return None
        if signal not in ("BUY", "SELL"):
            return None
        self._scan_signals[symbol] = signal    # 风控用它排除"同日有买点"的标的

        # SELL：卖点出现立刻挂单（2026-12-09 用户改）
        # 同时记住当日卖点，供收盘后判「日K上影线 → 次日强制补单」（2026-12-25）
        if signal == "SELL":
            if not bypass_window and str(bar_time)[:10] == self._today_str():
                self._today_sell_signals[symbol] = {
                    "period": str(payload.get("period") or ""),
                    "bar_time": str(bar_time),
                    "close": float(payload.get("close") or 0),
                }
            return self._on_sell_signal(payload, bar_time,
                                        bypass_window=bypass_window,
                                        force_backfill=force_backfill)

        # BUY：走原有下单逻辑
        return self._on_buy_signal(payload, bar_time, bypass_window=bypass_window)

    def _on_buy_signal(self, payload: dict, bar_time: str, *,
                       bypass_window: bool = False) -> Order | None:
        """BUY 信号下买单（原 on_signal BUY 分支逻辑，不改动）。

        bypass_window: True 时跳过下单时段检查（用于 --trade-only 补单模式）。
        """
        if not self.enabled:
            self.set_signal_note(payload, bar_time, "BUY", "模拟盘未启用")
            return None
        symbol = str(payload.get("symbol") or "")
        if self.symbols and symbol not in self.symbols:
            self.set_signal_note(payload, bar_time, "BUY", "未纳入模拟盘标的")
            return None
        period = str(payload.get("period") or "")
        close = float(payload.get("close") or 0)
        if not bypass_window and not self._in_order_window(symbol):
            # 2026-12-10 用户口径：次日补单只针对「日线买卖点」与「m60 卖点」。
            # m60 买点（含 15:00 收线）次日不补单——收盘轮扫描到也不暂存，直接丢弃。
            if period == "m60":
                self.logger.info(
                    "模拟盘：%s m60 买点不在下单时段（%s），按用户口径不补单、丢弃",
                    symbol, "-".join(self._window_of(symbol) or ()))
                self.set_signal_note(payload, bar_time, "BUY", "m60 买点不补单")
                return None
            self._stash_pending(symbol, period, bar_time, "BUY", close)
            self.logger.info(
                "模拟盘：%s 日线买点不在下单时段（%s），写入补单文件待 9:35 执行",
                symbol, "-".join(self._window_of(symbol) or ()))
            self.set_signal_note(payload, bar_time, "BUY", "待次日补单")
            return None
        idem = f"{symbol}|{period}|{bar_time}|BUY"

        exists = self.store.find_by_idem(idem)
        # 已撤销/被拒的订单允许重下（复核修正、撤单重试都靠这个口子）
        if exists is not None and exists.status not in (OrderStatus.CANCELLED,
                                                        OrderStatus.REJECTED):
            self.logger.info("模拟盘：%s 已存在订单 %s（%s），跳过",
                             idem, exists.order_id, exists.status.value)
            self.set_signal_note(payload, bar_time, "BUY", "已有相同订单")
            return None

        close = float(payload.get("close") or 0)
        if close <= 0:
            self.set_signal_note(payload, bar_time, "BUY", "信号价无效")
            return None

        # 二次校验：K 线刚收线时数据源仍在补写，收盘价可能变化（实测 11:33 取到
        # 470.50 之外的值、11:43 才稳定）。偏差超限就放弃，避免拿错误价格下单。
        if not self._verify_bar(symbol, period, bar_time, close):
            self.set_signal_note(payload, bar_time, "BUY", "K 线二次校验未通过")
            return None

        # 实时价：一轮扫描只请求一次，挂单价与手数都用它
        live = self._live_prices({symbol}).get(symbol) or close

        # 买单挂单价 = 三重封顶（与重放共用 fill_rules.buy_limit，2026-12-09）
        # min(实时价×(1+limit_pct), 买点价×(1+max_slip), 昨收×(1+chase_pct))
        # 2026-12-20 修复：昨收必须取「信号日之前」的日线，避免盘中日线缓存
        # 已含当日时把当日 close 误当昨收、抬高追高封顶。
        # - 当日下单：信号日 = bar_time 当日，取该日之前的最后一根日线。
        # - 次日补单（bypass_window=True）：此时「昨收」即信号日收盘本身，
        #   与重放侧 daily 补单 buy_limit(n_open, price, price, ...) 口径一致，
        #   用 close（信号价）作昨收，避免重复回退到信号日之前一天。
        if bypass_window:
            prev_close = close
        else:
            prev_close = self._prev_close(symbol, str(bar_time)[:10])
        limit = buy_limit(live, close, prev_close, self.cfg,
                          market_of(symbol))

        # 2026-12-09 用户改：移除单标的手数上限（max_units_per_symbol）。
        # 加仓只由 _buy_qty 的「最多 min_buy_amount」约束，不再限制单标的总持仓。
        qty = self._buy_qty(symbol, live)

        order = Order(
            order_id="",
            symbol=symbol,
            side=Side.BUY,
            qty=qty,
            limit_price=round(limit, 3 if market_of(symbol) == "hk" else 2),
            created_at=_now(),
            bar_time=str(bar_time),
            period=period,
            signal_price=close,
            idem_key=idem,
        )

        if self.dry_run:
            self.logger.info("[dry-run] 打算下单 %s %s %d 股 限价 %.3f（不撮合）",
                             symbol, Side.BUY.value, qty, order.limit_price)
            order.status = OrderStatus.PENDING
            order.note = "dry-run，未提交"
            return order

        order = self.broker.submit(order)
        self.store.append(order)
        if order.status == OrderStatus.SUBMITTED:
            self.logger.info("模拟盘挂单 %s 买 %d 股 限价 %.3f（信号价 %.2f）",
                             symbol, order.qty, order.limit_price, close)
            # 立即撮合：复用本轮已取的实时价，0 额外请求
            if self.match_instant and self._try_fill_live(order, live):
                self.logger.info("模拟盘立即成交 %s 买 %d 股 @ %.3f（实时价）",
                                 symbol, order.filled_qty, order.filled_price)
            else:
                # 2026-12-10 用户口径：有未完成挂单 → 确保撮合定时器在跑。
                # 立即成交后无挂单则不需要（下次 gate 会停掉）。
                self._start_match_timer_if_needed()
        else:
            self.logger.info("模拟盘 %s 买单：%s", symbol, order.note)
            self.set_signal_note(payload, bar_time, "BUY", order.note or "下单被拒")
        return order

    def _on_sell_signal(self, payload: dict, bar_time: str, *,
                        bypass_window: bool = False,
                        force_backfill: bool = False) -> Order | None:
        """SELL 信号立即下卖单（2026-12-09 用户改，对称于 _on_buy_signal）。

        卖点出现就立刻挂单，不再等 MA7 确认一根。挂单价 = 实时价 × (1 - limit_pct)
        （0.2% 下浮），复用 match_instant 立即撮合。股数由 PaperBroker.submit
        自动设为「可卖数量」（清仓但只卖可卖部分，T+1 冻结不动）。

        bypass_window: True 时跳过下单时段检查（补单模式）。
        """
        if not self.enabled:
            self.set_signal_note(payload, bar_time, "SELL", "模拟盘未启用")
            return None
        symbol = str(payload.get("symbol") or "")
        if self.symbols and symbol not in self.symbols:
            self.set_signal_note(payload, bar_time, "SELL", "未纳入模拟盘标的")
            return None
        period = str(payload.get("period") or "")
        close = float(payload.get("close") or 0)
        if not bypass_window and not self._in_order_window(symbol):
            # 2026-12-16 用户口径：完全无持仓的卖点不暂存补单、也不提示"待次日补单"
            # （次日不会凭空多出持仓，补单无意义；589720 已清仓后收盘轮仍提示补单即此 bug）。
            # 只拦 pos is None；T+1 冻结（持仓存在但 available<=0）次日解冻可卖，仍允许暂存。
            pos_now = self.account.positions.get(symbol)
            if pos_now is None:
                self.logger.info(
                    "模拟盘：%s 卖点不在下单时段且无持仓，不暂存补单", symbol)
                self.set_signal_note(payload, bar_time, "SELL", "无持仓")
                return None
            # 2026-12-09 用户改：交易时段外的卖点不丢弃，写入补单文件，次日 9:35 补单
            self._stash_pending(symbol, period, bar_time, "SELL", close)
            self.logger.info(
                "模拟盘：%s 卖点不在下单时段（%s），写入补单文件待 9:35 执行",
                symbol, "-".join(self._window_of(symbol) or ()))
            self.set_signal_note(payload, bar_time, "SELL", "待次日补单")
            return None
        # 2026-12-25：收盘日K上影线补单使用独立幂等键，确保即使当日已挂出/成交
        # 卖单也能在次日执行补单，且不与当日卖单共用同一订单槽。
        idem = f"{symbol}|{period}|{bar_time}|SELL"
        if force_backfill:
            idem += "|UPPER_SHADOW"

        exists = self.store.find_by_idem(idem)
        # 已撤销/被拒的订单允许重下（撤单重试靠这个口子）
        if exists is not None and exists.status not in (OrderStatus.CANCELLED,
                                                        OrderStatus.REJECTED):
            self.logger.info("模拟盘：%s 已存在卖单 %s（%s），跳过",
                             idem, exists.order_id, exists.status.value)
            self.set_signal_note(payload, bar_time, "SELL", "已有相同订单")
            return None

        if close <= 0:
            self.set_signal_note(payload, bar_time, "SELL", "信号价无效")
            return None

        # 无持仓 / 全部 T+1 冻结：提前短路，避免造出 SKIPPED 废单（仅记录日志）
        pos = self.account.positions.get(symbol)
        if pos is None or pos.available <= 0:
            reason = "无持仓" if pos is None else "全部被 T+1 冻结"
            self.logger.info("模拟盘 %s 卖点：%s，跳过", symbol, reason)
            self.set_signal_note(payload, bar_time, "SELL", reason)
            return None

        # 实时价：一轮扫描只请求一次，挂单价与股数都用它
        live = self._live_prices({symbol}).get(symbol) or close

        # 卖单挂单价：
        # - 当日卖单：下浮限价 max(实时价×(1-limit_pct), 信号价×(1-max_slip))，逻辑不变。
        # - m60 补单（bypass_window，后续不会再补单）：按实时价下浮 limit_pct，
        #   不受信号价下浮 1% 限制（2026-12-10 用户口径，与重放 refill_cancelled_sells 一致）。
        #   daily 补单仍用当日口径、不变。
        if bypass_window and period == "m60":
            limit = sell_limit_backfill(live, self.cfg, market_of(symbol))
        else:
            limit = sell_limit(live, close, self.cfg, market_of(symbol))

        order = Order(
            order_id="",
            symbol=symbol,
            side=Side.SELL,
            qty=pos.available,           # submit 会再次 clamp 到可卖
            limit_price=round(limit, 3 if market_of(symbol) == "hk" else 2),
            created_at=_now(),
            bar_time=str(bar_time),
            period=period,
            signal_price=close,
            idem_key=idem,
        )

        if self.dry_run:
            self.logger.info("[dry-run] 打算下单 %s %s %d 股 限价 %.3f（不撮合）",
                             symbol, Side.SELL.value, order.qty, order.limit_price)
            order.status = OrderStatus.PENDING
            order.note = "dry-run，未提交"
            return order

        order = self.broker.submit(order)
        self.store.append(order)
        if order.status == OrderStatus.SUBMITTED:
            self.logger.warning("模拟盘挂单 %s 卖 %d 股 限价 %.3f（信号价 %.2f）",
                                symbol, order.qty, order.limit_price, close)
            # 立即撮合：复用本轮已取的实时价，0 额外请求
            if self.match_instant and self._try_fill_live(order, live):
                self.logger.warning("模拟盘立即成交 %s 卖 %d 股 @ %.3f（实时价）",
                                    symbol, order.filled_qty, order.filled_price)
            else:
                # 2026-12-10 用户口径：有未完成挂单 → 确保撮合定时器在跑。
                self._start_match_timer_if_needed()
        else:
            self.logger.info("模拟盘 %s 卖单：%s", symbol, order.note)
            self.set_signal_note(payload, bar_time, "SELL", order.note or "下单被拒")
        return order

    # ------------------------------------------------------------ 补单暂存
    #
    # 2026-12-09 用户改：交易时段外产生的买卖点（如日线信号在收盘后产生）
    # 不丢弃，写入补单文件，次日 9:35 开盘后由补单任务读文件逐笔补单。
    # 幂等：TradeEngine.on_signal 的幂等键（symbol|period|bar_time|signal）
    # 在补单时挡住重复下单。

    def _stash_pending(self, symbol: str, period: str, bar_time: str,
                       signal: str, close: float, *,
                       force_backfill: bool = False,
                       reason: str = "") -> bool:
        """把一条交易时段外的信号写入补单文件，返回是否新增/升级。"""
        try:
            added = self.pending.add(symbol, period, bar_time, signal, close,
                                     force_backfill=force_backfill, reason=reason)
            if added:
                self.logger.info(
                    "补单暂存 %s %s %s %s @ %.2f（待 9:35 执行%s）",
                    symbol, period, signal, bar_time, close,
                    "·上影线强制补单" if force_backfill else "")
            return added
        except Exception as exc:  # noqa: BLE001 - 补单暂存失败不阻断扫描
            self.logger.warning("补单暂存失败 %s %s: %s", symbol, period, exc)
            return False

    def backfill_pending(self, *, dry: bool = False) -> list[dict]:
        """补单：读补单文件，**只补上一交易日的单，补完清空文件**（2026-12-09 用户口径）。

        规则：
        - 计算上一交易日（A股/港股任一开市）：只处理 signal_date >= 上一交易日的信号；
          更早的信号判为过期、直接丢弃（防止上周五的单周一之后又被补）。
        - 幂等键（symbol|period|bar_time|signal）挡住写入当日已下过的单。
        - 无论执行成功/失败/过期，**最后都清空文件**——文件只承载最近一批，
          不会累积、不会跨日重复补单。

        dry=True 时只读不写（不清空文件，用于验收）。
        """
        out: list[dict] = []
        items = self.pending.pending()
        if not items:
            self.logger.info("补单：无待处理信号")
            return out

        # 上一交易日（A股/港股任一开市即算交易日）
        today = date.today()
        prev_day = today
        for _ in range(15):
            prev_day = prev_day - timedelta(days=1)
            if market_open_on(prev_day, "cn") or market_open_on(prev_day, "hk"):
                break
        prev_str = prev_day.isoformat()
        self.logger.info("补单：读取 %d 条，只补 signal_date >= %s 的信号",
                         len(items), prev_str)

        for rec in items:
            idem = str(rec.get("idem_key") or "")
            symbol = str(rec.get("symbol") or "")
            period = str(rec.get("period") or "")
            bar_time = str(rec.get("bar_time") or "")
            signal = str(rec.get("signal") or "")
            close = float(rec.get("close") or 0)
            signal_date = str(rec.get("signal_date") or bar_time[:10])
            # 过期信号（早于上一交易日）→ 丢弃，不补
            if signal_date < prev_str:
                self.logger.info(
                    "补单丢弃过期信号 %s %s %s（signal_date=%s < %s）",
                    symbol, period, signal, signal_date, prev_str)
                out.append({"symbol": symbol, "period": period, "signal": signal,
                            "bar_time": bar_time, "idem": idem, "status": "expired"})
                continue
            # 2026-12-10 用户口径：m60 买点次日不补单。入口已不再暂存 m60 买点，
            # 这里再挡一道——历史遗留/外部写入的 m60 买点也不补（防御性）。
            if period == "m60" and signal == "BUY":
                self.logger.info(
                    "补单跳过 m60 买点 %s %s（用户口径：m60 买点不补单）",
                    symbol, bar_time)
                out.append({"symbol": symbol, "period": period, "signal": signal,
                            "bar_time": bar_time, "idem": idem, "status": "skip_m60_buy"})
                continue
            force = bool(rec.get("force_backfill"))
            if dry:
                out.append({"symbol": symbol, "period": period, "signal": signal,
                            "bar_time": bar_time, "idem": idem, "status": "dry"})
                continue
            if force:
                self._cancel_prev_sell_for_backfill(symbol, idem, signal_date)
            try:
                self.on_signal(
                    {"symbol": symbol, "period": period, "signal": signal,
                     "close": close, "time": bar_time}, bar_time,
                    bypass_window=True, force_backfill=force)
                out.append({"symbol": symbol, "period": period, "signal": signal,
                            "bar_time": bar_time, "idem": idem, "status": "done"})
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其他
                self.logger.exception("补单失败 %s %s: %s", symbol, signal, exc)
                out.append({"symbol": symbol, "period": period, "signal": signal,
                            "bar_time": bar_time, "idem": idem, "status": "failed"})

        # 补完清空整个文件（无论成功/失败/过期），确保只补这一批、不累积
        if not dry:
            cleared = self.pending.clear()
            self.logger.info("补单完成：%d 条（成功 %d，失败 %d，过期 %d），已清空文件 %d 条",
                             len(out),
                             sum(1 for r in out if r.get("status") == "done"),
                             sum(1 for r in out if r.get("status") == "failed"),
                             sum(1 for r in out if r.get("status") == "expired"),
                             cleared)
        else:
            self.logger.info("补单[dry]：%d 条（不清空文件）", len(out))
        return out

    def _cancel_prev_sell_for_backfill(self, symbol: str, idem: str,
                                       signal_date: str) -> None:
        """上影线强制补单前撤销该标的昨日在挂的 SELL 单，避免重复挂单/重复卖出。"""
        keys = {idem, f"{idem}|UPPER_SHADOW"}
        for o in self.store.open_orders():
            if o.symbol != symbol or o.side != Side.SELL:
                continue
            if str(o.created_at)[:10] != signal_date or o.idem_key not in keys:
                continue
            self.broker.cancel(o, "上影线补单：撤销上一交易日未成交卖单")
            self.store.append(o)
            self.logger.info("上影线补单：撤销昨日未成交卖单 %s %s", symbol, o.order_id)

    def _today_sell_events(self) -> dict[str, dict]:
        """当日产生过的 SELL 卖点：内存缓存 + scan_history 合并（按 symbol）。"""
        today = self._today_str()
        events: dict[str, dict] = {
            sym: ev for sym, ev in self._today_sell_signals.items()
            if str(ev.get("bar_time") or "")[:10] == today
        }
        hist = PROJECT_DIR / "logs" / "scan_history.jsonl"
        try:
            if hist.exists():
                for line in hist.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or f'"{today}"' not in line:
                        continue
                    rec = json.loads(line)
                    if rec.get("date") != today:
                        continue
                    for it in rec.get("items") or []:
                        if it.get("signal") != "SELL":
                            continue
                        bar = str(it.get("bar") or "")
                        sym = str(it.get("code") or "")
                        if bar[:10] != today or not sym:
                            continue
                        events[sym] = {
                            "period": str(it.get("period") or ""),
                            "bar_time": bar,
                            "close": float(it.get("close") or 0),
                        }
        except Exception as exc:  # noqa: BLE001 - scan_history 不可读不阻断登记
            self.logger.warning("读取当日卖点记录失败: %s", exc)
        return events

    def register_upper_shadow_backfills(self,
                                        frames: dict | None = None) -> list[dict]:
        """收盘后日K上影线卖点补单登记（2026-12-25 用户口径）。

        全部满足才写入补单文件：
        1. 当日产生过 SELL 卖点（m60 / daily 均可，盘中或收盘轮）；
        2. 标的所属市场当日已收盘；
        3. 收盘后的当日日K线为显著上影线（domains/candle_shadow 口径）；
        4. 当前有持仓（T+1 冻结允许，次日解冻可卖）；
        5. 不检查是否已有挂出卖单——已有也登记，次日以独立幂等键执行补单。
        """
        out: list[dict] = []
        if not self.enabled or self.dry_run:
            return out
        today = self._today_str()
        events = self._today_sell_events()
        if not events:
            return out
        daily_batch = (frames or {}).get("daily") or {}
        from domains.data_feed.api import KlineCache
        cache = KlineCache()
        for symbol, ev in events.items():
            if self.symbols and symbol not in self.symbols:
                continue
            if not self._after_close(market_of(symbol)):
                continue
            if self.account.positions.get(symbol) is None:
                continue
            df = None
            item = daily_batch.get(symbol)
            if item is not None:
                df = item[0] if isinstance(item, tuple) else item
            try:
                if df is None or len(df) == 0:
                    df = cache.load(symbol, "daily")
                if df is None or len(df) == 0:
                    continue
                day_df = df[df["time"].astype(str).str[:10] == today]
                if day_df.empty:
                    # 当日日K尚未收线/缓存未更新，留待下一轮（如 18:30 日线轮）
                    continue
                res = shadow_at(day_df, f"{today} 23:59:59", period="daily",
                                cfg=self._shadow_cfg)
                if not res.has_upper:
                    continue
            except Exception as exc:  # noqa: BLE001 - 单标的判定失败不阻断
                self.logger.warning("上影线判定失败 %s: %s", symbol, exc)
                continue
            bar_time = str(ev.get("bar_time") or "")
            period = str(ev.get("period") or "")
            close = float(ev.get("close") or 0)
            if self._stash_pending(symbol, period, bar_time, "SELL", close,
                                   force_backfill=True, reason="upper_shadow"):
                out.append({"symbol": symbol, "period": period,
                            "bar_time": bar_time, "reason": "upper_shadow"})
        if out:
            self.logger.info("上影线补单登记：%d 只（%s）",
                             len(out), ", ".join(r["symbol"] for r in out))
        return out

    def on_scan_end(self, frames: dict[str, dict]) -> list[dict]:
        """扫描结束：撮合挂单 → 刷新市值 → 记净值。返回本轮成交列表供看板使用。

        frames 结构为 {period: {code: df}}——撮合必须用订单所属周期的 K 线，
        否则 m60 的挂单会被日线的价格判定成交。
        """
        self._price_cache = None      # 新一轮重新取实时价
        if not self.enabled or self.dry_run:
            return []
        fills: list[dict] = []
        try:
            fills = self._match_open_orders(frames)
            self._mark_prices(frames)
            self._risk_exits(frames)
            # 收盘后日K上影线卖点补单登记（2026-12-25）：不阻断主流程
            try:
                self.register_upper_shadow_backfills(frames)
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("上影线补单登记失败: %s", exc)
            from domains.common.api import flows
            f = flows(self.store)
            mv = self.account.market_value
            # 净值快照用注入制（2026-12-08 用户口径）：分母 = 本金+追加注入，
            # pnl = 账户现金+市值−真实本金（注入额两侧抵消，与注入金额无关）
            invested = f["total_invested"]
            pnl = round(self.account.cash + mv - f["base_cash"], 2)
            self.store.append_equity(self.account, invested, pnl)
        except Exception as exc:  # noqa: BLE001 - 交易异常不应影响扫描主流程
            self.logger.exception("模拟盘结算失败: %s", exc)
        finally:
            self._scan_signals = {}            # 每轮清空
        return fills

    # ------------------------------------------------------------ 分级撮合
    #
    # 2026-12-08 用户方案 A+：下单后 1 分钟、5 分钟各撮合一次，收盘前窗口内
    # 改为每分钟一次。撮合一律用实时价（westock quote）——1 分钟线滞后约 15
    # 分钟（实测 10:02 时最新仅 09:47），拿它做 1 分钟级撮合必然空手。
    #
    # 本组方法只做「已挂单的成交/重挂/撤单」，不取 K 线、不算指标、不推信号，
    # 也不写净值快照——净值曲线仍由每轮扫描的 on_scan_end 负责。

    def run_matcher(self, dry: bool = False) -> dict:
        return matcher.run_matcher(self, dry)

    def _due_for_match(self, order: Order, now: datetime) -> bool:
        return matcher._due_for_match(self, order, now)

    def _try_fill_live(self, order: Order, live: float) -> bool:
        return matcher._try_fill_live(self, order, live)

    def _refill_sell(self, order: Order, live: float) -> bool:
        return matcher._refill_sell(self, order, live)

    def _start_match_timer_if_needed(self) -> None:
        """有新的未完成挂单时，确保撮合定时器已启动（2026-12-10 用户口径）。

        下单域每产生一笔 SUBMITTED 挂单（买/卖/风控/补单重挂）且未立即成交时调用。
        定时器已启动则 no-op；未启动（launchd 未装载）则 bootstrap 拉起，
        使撮合心跳重新进入 5 分钟调度。失败只记日志——启停是增强项，
        不能因 launchd 不可用拖垮下单主流程。
        """
        try:
            from domains.matching.timer import ensure_started
            ensure_started()
        except Exception as exc:  # noqa: BLE001 - 定时器启停失败不影响下单
            self.logger.warning("撮合定时器启动检查失败：%s", exc)

    def pending_orders(self) -> list[dict]:
        """当前仍在挂单中的委托快照，供看板「挂单中」列展示。

        在 on_scan_end 之后调用：撮合与风控都跑完，拿到的是本轮结束时的真实挂单状态。
        """
        if not self.enabled or self.dry_run:
            return []
        try:
            return [{"symbol": o.symbol,
                     "name": self.names.get(o.symbol, o.symbol),
                     "side": o.side.value,
                     "qty": o.qty,
                     "limit": round(float(o.limit_price), 3),
                     "risk": "|RISK|" in (o.idem_key or ""),
                     "risk_source": getattr(o, "risk_source", ""),
                     "at": o.created_at}
                    for o in self.store.open_orders()]
        except Exception:  # noqa: BLE001 - 看板数据不能拖垮扫描
            return []

    # ---------------------------------------------------------------- 撮合
    @staticmethod
    def _df_of(frames: dict, period: str, symbol: str):
        return matcher._df_of(frames, period, symbol)

    def _match_open_orders(self, frames: dict[str, dict]) -> list[dict]:
        return matcher._match_open_orders(self, frames)

    def _m1_bars(self, symbols: set[str], date: str) -> dict[str, pd.DataFrame]:
        return matcher._m1_bars(self, symbols, date)

    def _window_of(self, symbol: str):
        """取该标的所属市场的下单时段。

        日线标的也用正常窗口（09:30-15:00），收盘后信号不挂单，
        等次日 9:25 的 --trade-only 补单模式执行（2026-12-07 方案 B）。
        """
        return self.order_window_hk if market_of(symbol) == "hk" else self.order_window

    def _after_close(self, market: str = "cn") -> bool:
        """是否已过该市场当日收盘时点（用下单时段终点判断）。"""
        win = self.order_window_hk if market == "hk" else self.order_window
        end = win[1] if win else ("16:00" if market == "hk" else "15:00")
        return datetime.now().strftime("%H:%M") >= end

    def _today_str(self) -> str:
        """今天的日期字符串 YYYY-MM-DD（可打桩，供撮合下单前检查用）。"""
        return datetime.now().strftime("%Y-%m-%d")

    def _prev_trading_day_str(self) -> str:
        """上一交易日（A股/港股任一开市即算交易日）的日期字符串 YYYY-MM-DD。

        与 backfill_pending 的上一交易日口径一致；可打桩，供撮合下单前检查用。
        """
        prev = date.today()
        for _ in range(15):
            prev = prev - timedelta(days=1)
            if market_open_on(prev, "cn") or market_open_on(prev, "hk"):
                break
        return prev.isoformat()

    def _is_preclose(self, symbol: str) -> bool:
        """是否处于该市场的收盘前窗口（由 SellConfig.preclose_minutes 倒推）。"""
        now = datetime.now().strftime("%H:%M")
        start, end = self.sell_cfg.preclose_window(market_of(symbol))
        return start <= now <= end

    def _has_today_sell_order(self, symbol: str, today: str) -> bool:
        return risk_engine._has_today_sell_order(self, symbol, today)

    def _risk_exits(self, frames: dict) -> list[dict]:
        return risk_engine._risk_exits(self, frames)

    def refill_cancelled_sells(self) -> list[dict]:
        """重挂上一交易日收盘撤单（CANCELLED）的 m60 卖单。

        补单任务在次日开盘后运行时调用。对每个「上一交易日创建、今日仍
        CANCELLED、是 SELL、该标的有可卖持仓」的订单，按最新实时价重挂卖单：
          挂单价 = 实时价 × (1 - limit_pct)   # 0.2% 下浮，不受卖点价下浮 1% 限制

        只补紧邻的上一交易日（2026-12-09 用户改）：未成交不会持续补单，
        更早的撤单卖单不再追溯。

        幂等：同一标的有 SUBMITTED/PARTIAL 的卖单则跳过（不重复挂）。
        返回重挂成功的订单摘要列表（供看板/日志）。
        """
        out: list[dict] = []
        if not self.enabled or self.dry_run or not self.account.positions:
            return out
        today = datetime.now().strftime("%Y-%m-%d")
        # 只补「上一交易日」产生的 m60 卖单（2026-12-09 用户改）：
        # 补单只针对紧邻的上一交易日，不会因未成交就持续补单。
        # 上一交易日按标的所属市场分别取（A股/港股节假日不同）。
        cancelled_sells: dict[str, Order] = {}
        for o in self.store.latest_states().values():
            if o.side != Side.SELL or o.status != OrderStatus.CANCELLED:
                continue
            if (o.period or "") != "m60":
                continue
            prev_day = prev_trading_day(
                date.today(), market_of(o.symbol)).isoformat()
            if str(o.created_at)[:10] != prev_day:
                continue
            # 取该标的最新的 CANCELLED 卖单（同标的可能多次撤单，取最后）
            cancelled_sells[o.symbol] = o
        if not cancelled_sells:
            self.logger.info("补单：上一交易日无撤单的 m60 卖单，无需重挂")
            return out

        # 已有在挂卖单的标的（幂等，不重复挂）
        open_sells = {o.symbol for o in self.store.open_orders()
                      if o.side == Side.SELL}
        targets = [s for s in cancelled_sells if s not in open_sells]
        if not targets:
            self.logger.info("补单：昨日撤单卖单的标的当前都有在挂卖单，跳过")
            return out

        live_map = self._live_prices(set(targets))
        for symbol in targets:
            prev = cancelled_sells[symbol]
            pos = self.account.positions.get(symbol)
            if pos is None or pos.available <= 0:
                self.logger.info("补单：%s 已无持仓或无可卖（available=%d），跳过",
                                 symbol, pos.available if pos else 0)
                continue
            live = float(live_map.get(symbol) or 0)
            if live <= 0:
                self.logger.info("补单：%s 实时价缺失，跳过", symbol)
                continue
            # 挂单价 = 实时价 × (1 - limit_pct)，不受 max_slip（卖点价下浮 1%）限制
            price = round(live * (1 - self.limit_pct),
                          3 if market_of(symbol) == "hk" else 2)
            order = Order(
                order_id="", symbol=symbol, side=Side.SELL,
                qty=pos.available, limit_price=price,
                created_at=_now(),
                bar_time=datetime.now().strftime("%Y-%m-%d %H:%M"),
                period="m60", signal_price=live,
                idem_key=f"{symbol}|补单|{today}",
                note=f"跨日补单：昨日撤单（原限价 {prev.limit_price:.2f}）按现价重挂")
            order = self.broker.submit(order)
            self.store.append(order)
            if order.status == OrderStatus.SUBMITTED:
                self.logger.warning(
                    "补单重挂 %s 卖 %d 股：%.3f → %.3f（现价 %.3f，昨日撤单 %s）",
                    symbol, order.qty, prev.limit_price, order.limit_price,
                    live, prev.note or "")
                # 立即撮合：现价高于限价即成交（挂单价本就低于现价）
                if self.match_instant and self._try_fill_live(order, live):
                    self.logger.warning(
                        "补单 %s 立即成交 %d 股 @ %.3f（实时价）",
                        symbol, order.filled_qty, order.filled_price)
                else:
                    # 2026-12-10 用户口径：补单重挂后未成交 → 确保撮合定时器在跑
                    self._start_match_timer_if_needed()
                out.append({"symbol": symbol, "qty": order.qty,
                            "limit": order.limit_price, "status": order.status.value,
                            "filled": order.status == OrderStatus.FILLED})
            else:
                self.logger.info("补单 %s 未提交（%s）", symbol, order.note)
        if out:
            self.store.save_account(self.account)
        return out

    def _notify(self, order: Order) -> None:
        """成交后推企微；通知失败不影响账本。"""
        try:
            from domains.common.api import summary
            self.notifier.send_trade(order, summary(self.store),
                                     self.names.get(order.symbol, ""))
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("成交通知发送失败 %s: %s", order.symbol, exc)

    def _mark_prices(self, frames: dict[str, dict]) -> None:
        return matcher._mark_prices(self, frames)

    def _fetch_verify_close(self, symbol: str, period: str, bar_time) -> float | None:
        """重拉该根 K 线的收盘价；取不到返回 None。"""
        cli = os.path.expanduser(self._westock_cli)
        if not os.path.exists(cli):
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        args = [cli, "kline", self._westock_code(symbol),
                "--period", "day" if period == "daily" else "m60",
                "--start", today, "--end", today]
        if period == "daily":
            args += ["--fq", "qfq"]
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=40)
            lines = [ln.strip() for ln in proc.stdout.splitlines()
                     if ln.strip().startswith("|")]
            if len(lines) < 3:
                return None
            header = [c.strip() for c in lines[0].strip("|").split("|")]
            i_t, i_c = header.index("date"), header.index("last")
            want = str(bar_time)[:16]
            for ln in lines[2:]:
                cells = [c.strip() for c in ln.strip("|").split("|")]
                if len(cells) != len(header):
                    continue
                if cells[i_t][:16] == want:
                    return float(cells[i_c])
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self.logger.debug("二次校验取数失败（%s）：%s", symbol, exc)
        return None

    def _verify_bar(self, symbol: str, period: str, bar_time, close: float) -> bool:
        """重拉该根 K 线，确认收盘价没有因数据源补写而变化。"""
        if not self.verify_enabled or close <= 0:
            return True
        fresh = self._fetch_verify_close(symbol, period, bar_time)
        if fresh is None:
            return True                     # 取不到就不拦，避免误伤
        drift = abs(fresh - close) / close
        if drift > self.verify_drift:
            self.logger.warning(
                "二次校验拦截 %s %s %s：收盘价 %.2f → %.2f（偏离 %.2f%% > %.2f%%），"
                "疑似数据未定稿，放弃本次信号",
                symbol, period, str(bar_time)[:16], close, fresh,
                drift * 100, self.verify_drift * 100)
            return False
        return True

    def _in_order_window(self, symbol: str = "") -> bool:
        """是否处于该标的允许下单的时段（A 股 09:30–15:00，港股 09:30–16:00）。"""
        win = self._window_of(symbol) if symbol else self.order_window
        if not win:
            return True
        now = datetime.now().strftime("%H:%M")
        start, end = win
        return start <= now <= end

    def _live_prices(self, extra: set[str] | None = None) -> dict[str, float]:
        """批量取标的实时价，一轮扫描只请求一次。

        覆盖范围 = 配置的标的 ∪ 当前持仓 ∪ extra（下单时临时指定）。
        symbols 为空（不限制标的）时必须靠持仓兜底，否则一只都取不到。

        失败时返回空 dict，调用方回退到信号价——宁可保守，也不能因为
        行情接口抖动就下不出单。
        """
        if self._price_cache is not None:
            return self._price_cache
        self._price_cache = {}
        targets = set(self.symbols) | set(self.account.positions) | set(extra or ())
        if not targets:
            return self._price_cache
        cli = os.path.expanduser(self._westock_cli)
        if not os.path.exists(cli):
            return self._price_cache
        wmap = {self._westock_code(c): c for c in targets}        # 前缀 → 原始 code
        codes = ",".join(sorted(wmap))
        try:
            proc = subprocess.run([cli, "quote", codes], capture_output=True,
                                  text=True, timeout=40)
            lines = [ln.strip() for ln in proc.stdout.splitlines()
                     if ln.strip().startswith("|")]
            if len(lines) < 3:
                return self._price_cache
            header = [c.strip() for c in lines[0].strip("|").split("|")]
            try:
                i_code, i_price = header.index("code"), header.index("price")
            except ValueError:
                return self._price_cache
            for ln in lines[2:]:
                cells = [c.strip() for c in ln.strip("|").split("|")]
                if len(cells) != len(header):
                    continue
                code, px = cells[i_code], cells[i_price]
                try:
                    value = float(px)
                except ValueError:
                    continue
                if value > 0:
                    # 缓存 key 必须是 config 里的原始 code（不带 sh/sz 前缀），
                    # 否则 on_signal 用 symbol 查不到
                    self._price_cache[wmap.get(code, code)] = value
            self.logger.info("实时价已取：%s", ", ".join(
                f"{k}={v}" for k, v in sorted(self._price_cache.items())))
        except (OSError, subprocess.SubprocessError) as exc:
            self.logger.warning("实时价获取失败，回退信号价：%s", exc)
        return self._price_cache

    @staticmethod
    def _westock_code(symbol: str) -> str:
        code = str(symbol).strip()
        if code.startswith(("sh", "sz", "bj", "hk", "us")):
            return code
        if code.startswith(("5", "6", "9")):
            return "sh" + code
        if code.startswith(("4", "8")):
            return "bj" + code
        return "sz" + code

    def _prev_close(self, symbol: str, day: str = "") -> float:
        """取标的的上一交易日收盘价（信号日之前的最后一根日线 close）。

        2026-12-20 修复：原实现直接取 df["close"].iloc[-1]，若盘中日线缓存
        已含当日 K 线，会把当日 close 误当昨收、抬高三重封顶的追高上限。
        改为与重放侧 replay_recent._prev_close 一致：day（信号日）有值时取
        该日之前的最后一根日线；day 缺省时退化为取最后一根（兼容旧调用）。
        缓存不可用或信号日之前无数据返回 0（封顶项退化为前两项）。
        """
        try:
            from domains.data_feed.api import KlineCache
            df = KlineCache().load(symbol, "daily")
            if df is None or len(df) < 1:
                return 0.0
            if day:
                before = df[df["time"].astype(str).str[:10] < str(day)[:10]]
                return float(before.iloc[-1]["close"]) if len(before) > 0 else 0.0
            return float(df["close"].iloc[-1])
        except Exception:  # noqa: BLE001 - 昨收取不到不阻断下单
            pass
        return 0.0

    def _buy_qty(self, symbol: str, price: float) -> int:
        """买入股数（2026-12-09 用户改）：一手金额 > min_buy_amount 则只买一手；
        否则按整手加码到 **不超过** min_buy_amount（向下取整）。

        旧逻辑（向上取整）会让高价股直接加到 2 手突破「手数上限」，
        且低价 ETF 会超出目标金额。新语义：单笔金额封顶 min_buy_amount。

        例子（min_buy_amount=40000）：
        - 300308 @470.5 → 一手 47050 > 4 万 → 100 股
        - 601899 @24.16 → 一手 2416 ≤ 4 万 → 40000//2416=16 手 = 1600 股 ≈ 3.87 万
        - 513180 @0.437 → 一手 43.7 ≤ 4 万 → 40000//43.7=915 手 = 91500 股 ≈ 4.00 万
        """
        lot = self._lot_size(symbol)
        return buy_qty(lot, self.min_buy_amount, price)

    def _lot_size(self, symbol: str) -> int:
        """一手股数：A 股 100，港股按标的配置，缺失时用 default。"""
        val = self.lot_sizes.get(symbol, self.lot_sizes.get("default", 100))
        try:
            return max(1, int(val))
        except (TypeError, ValueError):
            return 100


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(value) -> datetime | None:
    """宽松解析账本里的时间字符串（截到秒），失败返回 None。"""
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def buy_qty(lot: int, min_buy_amount: float, price: float) -> int:
    """买入股数（2026-12-09 用户改）：一手金额 > min_buy_amount 则只买一手；
    否则按整手加码到 **不超过** min_buy_amount（向下取整）。

    实盘 TradeEngine._buy_qty 与重放脚本共用此纯函数，保证口径一致。
    """
    lot = max(1, int(lot))
    if price <= 0 or min_buy_amount <= 0:
        return lot
    one_lot_value = lot * price
    if one_lot_value > min_buy_amount:
        return lot
    lots = int(min_buy_amount // one_lot_value)   # 向下取整：不超上限
    return max(1, lots) * lot

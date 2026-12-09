"""交易引擎：把买卖信号翻译成模拟盘的委托，并负责撮合与日切。

与推送链路完全解耦——推送成败不影响下单，下单成败也不影响推送。
重复执行靠幂等键 `symbol|period|bar_time|signal` 挡住，而不是靠推送状态。

一次扫描的生命周期：
  1. `prepare()`          读配置、加载账户、必要时日切解冻
  2. `on_signal(...)`     信号命中时下委托（每只每信号最多一次）
  3. `on_scan_end(...)`   用新到的 K 线撮合挂单、刷新持仓市值、追加净值快照
"""

from __future__ import annotations

import logging
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from broker import Fill, Order, OrderStatus, Side
from notifier import Notifier
from broker.paper import PaperBroker
from fill_rules import buy_limit, sell_limit
from order_store import OrderStore
from pending_signals import PendingSignals
from sell_rules import (RiskContext, SellConfig, evaluate_risk,
                        trading_days_since)
from utils import PROJECT_DIR, market_of, market_open_on, prev_trading_day

SETTLE_MARK = PROJECT_DIR / "data" / "paper_last_settle.txt"

DEFAULTS = {
    "enabled": False,
    "mode": "paper",
    "dry_run": False,
    "initial_cash": 100000.0,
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

        # ★ 日线标的（2026-12-07 用户改）：这些标的只跑 daily 周期，下单时段放宽到全天
        #   日线信号在收盘后产生，需要挂单等次日成交
        self._daily_symbols = {
            str(s["code"]) for s in (cfg.get("symbols") or [])
            if isinstance(s, dict) and s.get("period") == "daily"
        }

        self.store = store or OrderStore()   # 允许注入，便于测试隔离
        self.pending = PendingSignals()      # 交易时段外信号暂存（次日 9:35 补单）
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

    def on_signal(self, payload: dict, bar_time: str, *,
                  bypass_window: bool = False) -> Order | None:
        """信号命中时的处理（2026-12-09 用户改：卖点出现立刻挂单）。

        BUY：正常下买单。
        SELL（MA7 下穿）：不再只标记，而是**立即下卖单**（对称于 BUY），
        挂单价 = 实时价 × (1 - limit_pct)，复用 match_instant 立即撮合。
        历史 2026-12-06 口径「只记 _scan_signals 不下单」已废弃；
        若需回退到「等确认一根」可改回调用 _risk_exits 的 MA7 分支。

        bypass_window: True 时跳过下单时段检查（用于 --trade-only 补单模式，
                       次日开盘前 9:25 执行昨收信号）。
        """
        if not self.enabled:
            return None
        symbol = str(payload.get("symbol") or "")
        if self.symbols and symbol not in self.symbols:
            return None
        signal = str(payload.get("signal") or "")
        if signal not in ("BUY", "SELL"):
            return None
        self._scan_signals[symbol] = signal    # 风控用它排除"同日有买点"的标的

        # SELL：卖点出现立刻挂单（2026-12-09 用户改）
        if signal == "SELL":
            return self._on_sell_signal(payload, bar_time, bypass_window=bypass_window)

        # BUY：走原有下单逻辑
        return self._on_buy_signal(payload, bar_time, bypass_window=bypass_window)

    def _on_buy_signal(self, payload: dict, bar_time: str, *,
                       bypass_window: bool = False) -> Order | None:
        """BUY 信号下买单（原 on_signal BUY 分支逻辑，不改动）。

        bypass_window: True 时跳过下单时段检查（用于 --trade-only 补单模式）。
        """
        if not self.enabled:
            return None
        symbol = str(payload.get("symbol") or "")
        if self.symbols and symbol not in self.symbols:
            return None
        period = str(payload.get("period") or "")
        close = float(payload.get("close") or 0)
        if not bypass_window and not self._in_order_window(symbol):
            # 2026-12-09 用户改：交易时段外的信号不丢弃，写入补单文件，次日 9:35 补单
            self._stash_pending(symbol, period, bar_time, "BUY", close)
            self.logger.info(
                "模拟盘：%s 买点不在下单时段（%s），写入补单文件待 9:35 执行",
                symbol, "-".join(self._window_of(symbol) or ()))
            return None
        idem = f"{symbol}|{period}|{bar_time}|BUY"

        exists = self.store.find_by_idem(idem)
        # 已撤销/被拒的订单允许重下（复核修正、撤单重试都靠这个口子）
        if exists is not None and exists.status not in (OrderStatus.CANCELLED,
                                                        OrderStatus.REJECTED):
            self.logger.info("模拟盘：%s 已存在订单 %s（%s），跳过",
                             idem, exists.order_id, exists.status.value)
            return None

        close = float(payload.get("close") or 0)
        if close <= 0:
            return None

        # 二次校验：K 线刚收线时数据源仍在补写，收盘价可能变化（实测 11:33 取到
        # 470.50 之外的值、11:43 才稳定）。偏差超限就放弃，避免拿错误价格下单。
        if not self._verify_bar(symbol, period, bar_time, close):
            return None

        # 实时价：一轮扫描只请求一次，挂单价与手数都用它
        live = self._live_prices({symbol}).get(symbol) or close

        # 买单挂单价 = 三重封顶（与重放共用 fill_rules.buy_limit，2026-12-09）
        # min(实时价×(1+limit_pct), 买点价×(1+max_slip), 昨收×(1+chase_pct))
        prev_close = self._prev_close(symbol)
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
            self.logger.info("模拟盘 %s 买单：%s", symbol, order.note)
        return order

    def _on_sell_signal(self, payload: dict, bar_time: str, *,
                        bypass_window: bool = False) -> Order | None:
        """SELL 信号立即下卖单（2026-12-09 用户改，对称于 _on_buy_signal）。

        卖点出现就立刻挂单，不再等 MA7 确认一根。挂单价 = 实时价 × (1 - limit_pct)
        （0.2% 下浮），复用 match_instant 立即撮合。股数由 PaperBroker.submit
        自动设为「可卖数量」（清仓但只卖可卖部分，T+1 冻结不动）。

        bypass_window: True 时跳过下单时段检查（补单模式）。
        """
        if not self.enabled:
            return None
        symbol = str(payload.get("symbol") or "")
        if self.symbols and symbol not in self.symbols:
            return None
        period = str(payload.get("period") or "")
        close = float(payload.get("close") or 0)
        if not bypass_window and not self._in_order_window(symbol):
            # 2026-12-09 用户改：交易时段外的卖点不丢弃，写入补单文件，次日 9:35 补单
            self._stash_pending(symbol, period, bar_time, "SELL", close)
            self.logger.info(
                "模拟盘：%s 卖点不在下单时段（%s），写入补单文件待 9:35 执行",
                symbol, "-".join(self._window_of(symbol) or ()))
            return None
        idem = f"{symbol}|{period}|{bar_time}|SELL"

        exists = self.store.find_by_idem(idem)
        # 已撤销/被拒的订单允许重下（撤单重试靠这个口子）
        if exists is not None and exists.status not in (OrderStatus.CANCELLED,
                                                        OrderStatus.REJECTED):
            self.logger.info("模拟盘：%s 已存在卖单 %s（%s），跳过",
                             idem, exists.order_id, exists.status.value)
            return None

        if close <= 0:
            return None

        # 无持仓 / 全部 T+1 冻结：提前短路，避免造出 SKIPPED 废单（仅记录日志）
        pos = self.account.positions.get(symbol)
        if pos is None or pos.available <= 0:
            reason = "无持仓" if pos is None else "全部被 T+1 冻结"
            self.logger.info("模拟盘 %s 卖点：%s，跳过", symbol, reason)
            return None

        # 实时价：一轮扫描只请求一次，挂单价与股数都用它
        live = self._live_prices({symbol}).get(symbol) or close

        # 卖单挂单价 = 下浮限价（与重放共用 fill_rules.sell_limit，2026-12-09）
        # max(实时价×(1-limit_pct), 信号价×(1-max_slip))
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
            self.logger.info("模拟盘 %s 卖单：%s", symbol, order.note)
        return order

    # ------------------------------------------------------------ 补单暂存
    #
    # 2026-12-09 用户改：交易时段外产生的买卖点（如日线信号在收盘后产生）
    # 不丢弃，写入补单文件，次日 9:35 开盘后由补单任务读文件逐笔补单。
    # 幂等：TradeEngine.on_signal 的幂等键（symbol|period|bar_time|signal）
    # 在补单时挡住重复下单。

    def _stash_pending(self, symbol: str, period: str, bar_time: str,
                       signal: str, close: float) -> None:
        """把一条交易时段外的信号写入补单文件。"""
        try:
            added = self.pending.add(symbol, period, bar_time, signal, close)
            if added:
                self.logger.info(
                    "补单暂存 %s %s %s %s @ %.2f（待 9:35 执行）",
                    symbol, period, signal, bar_time, close)
        except Exception as exc:  # noqa: BLE001 - 补单暂存失败不阻断扫描
            self.logger.warning("补单暂存失败 %s %s: %s", symbol, period, exc)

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
            if dry:
                out.append({"symbol": symbol, "period": period, "signal": signal,
                            "bar_time": bar_time, "idem": idem, "status": "dry"})
                continue
            try:
                self.on_signal(
                    {"symbol": symbol, "period": period, "signal": signal,
                     "close": close, "time": bar_time}, bar_time,
                    bypass_window=True)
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
            from paper_report import flows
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
        """只撮合挂单：返回 {fills, refills, cancels, requests, attempts}。

        dry=True 时全程只读（不 append、不 save、不推送），用于验收隔离性。
        """
        out: dict = {"fills": [], "refills": [], "cancels": [],
                     "requests": 0, "attempts": 0}
        if not self.enabled or not self.match_enabled or self.dry_run:
            return out
        now = datetime.now()
        if not (self.match_window[0] <= now.strftime("%H:%M") <= self.match_window[1]):
            return out

        due = [o for o in self.store.open_orders() if self._due_for_match(o, now)]
        if not due:
            return out

        # 一次批量取价：挂单标的 ∪ 当前持仓（持仓也要刷市值），仍只 1 次请求
        symbols = {o.symbol for o in due} | set(self.account.positions)
        self._price_cache = None
        live_map = self._live_prices(symbols)
        out["requests"] = 1 if live_map else 0
        if not live_map:
            return out

        for order in due:
            live = float(live_map.get(order.symbol) or 0)
            if live <= 0:
                continue
            closed = self._after_close(market_of(order.symbol))
            out["attempts"] += 1
            if dry:
                hit = (live >= order.limit_price if order.side == Side.SELL
                       else live <= order.limit_price)
                self.logger.info("[dry-run] 撮合判定 %s %s 限价 %.3f 现价 %.3f → %s",
                                 order.symbol, order.side.value, order.limit_price,
                                 live, "可成交" if hit else
                                 ("收盘撤单" if closed else "继续等待"))
                continue

            order.match_attempts += 1
            order.last_match_at = now.strftime("%Y-%m-%d %H:%M:%S")

            if closed:
                self.broker.cancel(order, "收盘仍未触及限价，撤单")
                self.store.append(order)
                out["cancels"].append(order.order_id)
                self.logger.info("撮合撤单 %s %s：收盘仍未成交",
                                 order.symbol, order.side.value)
                continue

            if self._try_fill_live(order, live):
                out["fills"].append({"symbol": order.symbol,
                                     "side": order.side.value,
                                     "qty": order.filled_qty,
                                     "price": order.filled_price,
                                     "at": order.filled_at})
                continue

            # 卖单已跌破挂单价 → 撤单按最新价重挂，否则永远卖不掉
            if order.side == Side.SELL and order.limit_price > live:
                if self._refill_sell(order, live):
                    out["refills"].append(order.order_id)
                    continue
            # 没成交也没重挂：把尝试次数落库，否则 1/5 分钟节奏失效、每 tick 都撮
            self.store.append(order)

        if out["fills"] or out["refills"] or out["cancels"]:
            self._mark_prices({})
        return out

    def _due_for_match(self, order: Order, now: datetime) -> bool:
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
        return (now - last).total_seconds() >= self.match_interval

    def _try_fill_live(self, order: Order, live: float) -> bool:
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
        fee = self.broker._fee(order.side, live * order.qty, order.symbol)
        order.fill_source = "quote"
        self.broker.apply_fill(order, Fill(True, price=live, fee=fee),
                               filled_at=_now())
        self.store.append(order)
        self._notify(order)
        return True

    def _refill_sell(self, order: Order, live: float) -> bool:
        """卖单跌破挂单价 → 撤旧单、按最新价重挂（同一 order_id 续用）。

        重挂次数受 match.max_refill 限制：matcher 每分钟跑，下跌行情若不设上限
        会每分钟重挂一次，订单行数与请求量双爆。
        """
        if order.side != Side.SELL:
            return False
        if order.refill_count >= self.match_max_refill:
            self.logger.info("撮合重挂 %s 已达上限 %d 次，保持挂单等收盘",
                             order.symbol, self.match_max_refill)
            return False
        old_limit = order.limit_price
        self.broker.cancel(order, "价格跌破挂单价，撮合按最新价重挂")
        self.store.append(order)
        order.status = OrderStatus.SUBMITTED
        order.limit_price = round(live * (1 - self.limit_pct),
                                  3 if market_of(order.symbol) == "hk" else 2)
        order.note = ""
        order.refill_count += 1
        order.match_attempts = 0
        order.last_match_at = ""
        self.store.append(order)
        self.logger.warning("撮合重挂 %s 卖 %d 股：%.3f → %.3f（现价 %.3f）",
                            order.symbol, order.qty, old_limit,
                            order.limit_price, live)
        return True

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
                     "at": o.created_at}
                    for o in self.store.open_orders()]
        except Exception:  # noqa: BLE001 - 看板数据不能拖垮扫描
            return []

    # ---------------------------------------------------------------- 撮合
    @staticmethod
    def _df_of(frames: dict, period: str, symbol: str):
        """从 {period: {code: (df, source)}} 取 df。

        fetch_batch 返回的是 (DataFrame, source) 二元组，这里统一拆开；
        若调用方直接传 DataFrame 也兼容。
        """
        entry = (frames.get(period) or {}).get(symbol)
        if isinstance(entry, tuple):
            return entry[0] if entry else None
        return entry

    def _match_open_orders(self, frames: dict[str, dict]) -> list[dict]:
        """用 1 分钟线回溯撮合：取**最早触及限价的那一分钟**作为成交时点。

        用户规则（2026-12-03）：下单后按 1/5/10/30 分钟阶梯检查，之后每 30 分钟一次，
        直到收盘；期间最先跌破（买入）/涨破（卖出）限价的时点即成交时间。
        这里一次性回溯 1 分钟线，成交价与成交时间都取真实值——比按 K 线收线判定精确，
        代价只是"确认"发生在下一次扫描。
        """
        orders = self.store.open_orders()
        if not orders:
            return []
        today = datetime.now().strftime("%Y-%m-%d")
        m1 = self._m1_bars({o.symbol for o in orders}, today)
        closed_cn = self._after_close("cn")
        closed_hk = self._after_close("hk")
        done: list[dict] = []

        for order in orders:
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
                    self.broker.cancel(order, "收盘仍未触及限价，撤单")
                    self.store.append(order)
                    self.logger.info("模拟盘撤单 %s %s：%s",
                                     order.symbol, order.side.value, order.note)
                continue

            if order.side == Side.BUY:
                hits = future[future["low"] <= order.limit_price]
            else:
                hits = future[future["high"] >= order.limit_price]

            if hits.empty:
                # 未触及：收盘后撤单，开盘期间继续等
                if (closed_hk if order.symbol.startswith("hk") else closed_cn):
                    self.broker.cancel(order, "收盘仍未触及限价，撤单")
                    self.store.append(order)
                    self.logger.info("模拟盘撤单 %s %s：%s",
                                     order.symbol, order.side.value, order.note)
                else:
                    order.bars_waited += 1
                    self.store.append(order)
                continue

            bar = hits.iloc[0]              # 最早触及的分钟
            op = float(bar["open"])
            price = (min(op, order.limit_price) if order.side == Side.BUY
                     else max(op, order.limit_price))
            fee = self.broker._fee(order.side, price * order.qty, order.symbol)
            order.fill_source = "m1"        # 成交价来源：分钟线回溯
            self.broker.apply_fill(order, Fill(True, price=price, fee=fee),
                                   filled_at=str(bar["time"]))
            self.store.append(order)
            self._notify(order)
            pos = self.account.positions.get(order.symbol)
            done.append({"symbol": order.symbol,
                         "name": self.names.get(order.symbol, ""),
                         "side": order.side.value,
                         "qty": order.filled_qty,
                         "price": round(order.filled_price, 3),
                         "fee": order.fee,
                         "pos_qty": pos.qty if pos else 0,
                         "cost": round(pos.cost_price, 4) if pos else 0.0,
                         "at": order.filled_at,
                         "order_at": order.created_at})
        return done

    def _m1_bars(self, symbols: set[str], date: str) -> dict[str, pd.DataFrame]:
        """批量取当日 1 分钟线，返回 {原始code: DataFrame}。"""
        if not symbols:
            return {}
        cli = os.path.expanduser(self._westock_cli)
        if not os.path.exists(cli):
            return {}
        wmap = {self._westock_code(c): c for c in symbols}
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
            self.logger.warning("1 分钟线获取失败：%s", exc)
            return {}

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

    def _is_preclose(self, symbol: str) -> bool:
        """是否处于该市场的收盘前窗口（由 SellConfig.preclose_minutes 倒推）。"""
        now = datetime.now().strftime("%H:%M")
        start, end = self.sell_cfg.preclose_window(market_of(symbol))
        return start <= now <= end

    def _has_today_sell_order(self, symbol: str, today: str) -> bool:
        """该标的是否已有今日 SELL 卖单（挂单中或已成交，非 RISK 键）。

        用于 _risk_exits 判断「卖点已由 on_signal 立即挂单」时跳过风控，
        避免双重卖出。只看非 RISK 幂等键（symbol|period|bar_time|SELL）的卖单。
        """
        for o in self.store.latest_states(today).values():
            if (o.symbol == symbol and o.side == Side.SELL
                    and o.idem_key and "|RISK|" not in o.idem_key
                    and o.status in (OrderStatus.SUBMITTED,
                                     OrderStatus.PARTIALLY_FILLED,
                                     OrderStatus.FILLED)):
                return True
        return False

    def _risk_exits(self, frames: dict) -> list[dict]:
        """持仓退出卖单的**执行层**：判定由 sell_rules.evaluate_risk 给出。

        四条规则（R2 累计亏损 6% / R1 港股收盘前 4% / R4 高点回撤 8% /
        R3 满 5 个交易日收益<3%）全部集中在 sell_rules.py。本方法只准备上下文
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
        if not self.enabled or self.dry_run or not self.account.positions:
            return []
        period = next(iter(frames), "m60")
        today = datetime.now().strftime("%Y-%m-%d")
        # 当日买入的加权均价：R1 以「当日买入点」为基准，不用摊薄成本
        buy_amt: dict[str, float] = {}
        buy_qty: dict[str, int] = {}
        for o in self.store.latest_states(today).values():
            if o.side == Side.BUY and o.status == OrderStatus.FILLED:
                buy_amt[o.symbol] = buy_amt.get(o.symbol, 0.0) + o.notional + o.fee
                buy_qty[o.symbol] = buy_qty.get(o.symbol, 0) + o.filled_qty
        # 老账本缺 buy_date：从订单流水最近一笔已成交买单兜底（只查需要的标的）
        missing = {s for s, p in self.account.positions.items() if not p.buy_date}
        last_buy_date: dict[str, str] = {}
        if missing:
            for o in self.store.latest_states().values():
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

        for symbol, pos in list(self.account.positions.items()):
            if pos.qty <= 0 or pos.cost_price <= 0:
                continue
            # 2026-12-09 用户改：卖点已由 on_signal 立即挂单（SELL 信号），
            # 风控不再重复处理该标的，避免「on_signal 卖 + 风控再卖」双重卖出。
            # 判断：本轮 scan_signal 为 SELL，且今日已有该标的 SELL 卖单
            #（非 RISK 幂等键、状态为挂单中或已成交）。
            if self._scan_signals.get(symbol) == "SELL":
                if self._has_today_sell_order(symbol, today):
                    self.logger.info(
                        "风控跳过 %s：卖点已由信号立即挂单（本轮 scan_signal=SELL）",
                        symbol)
                    continue
            live = self._live_prices({symbol}).get(symbol) or pos.last_price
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
            ma7_mode = self.sell_cfg.ma7_mode_by_period.get(period, "confirm")
            if ma7_mode == "immediate":
                # 下穿即卖：当根 cross_down 且 close < MA7 → 本轮立即退出
                df = self._df_of(frames, period, symbol)
                if df is not None and len(df) >= 1:
                    curr_bar = df.iloc[-1]
                    curr_cd = bool(curr_bar.get("cross_down", False))
                    curr_close = float(curr_bar.get("close", 0.0))
                    curr_ma7 = float(curr_bar.get("ma7", 0.0)) \
                        if pd.notna(curr_bar.get("ma7", float("nan"))) else 0.0
                    if curr_cd and curr_close < curr_ma7:
                        ma7_pending = True
                        ma7_current = curr_ma7
            elif self.sell_cfg.ma7_confirm:
                # 确认一根：上根 cross_down + 本根 close < MA7
                df = self._df_of(frames, period, symbol)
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
                scan_signal=self._scan_signals.get(symbol),
                is_preclose=self._is_preclose(symbol),
                buy_price_today=(buy_amt[symbol] / buy_qty[symbol]
                                 if symbol in buy_qty and buy_qty[symbol] > 0 else None),
                buy_qty_today=buy_qty.get(symbol, 0),
                market=market,
                buy_date=buy_date,
                peak_price=(pos.peak_price if buy_date else 0.0),
                held_trading_days=held_days,
                ma7_pending=ma7_pending,
                ma7_current=ma7_current,
            )
            decision = evaluate_risk(ctx, self.sell_cfg)
            if decision is None:
                continue
            reason = decision.reason

            # 以下为执行层：幂等、挂单持续检查、撤单重挂、提交订单
            idem = f"{symbol}|RISK|{today}"
            prev = self.store.find_by_idem(idem)
            closed = self._after_close(market_of(symbol))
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
                        self.logger.warning(
                            "风控卖单 %s 仍在挂单中（%s）→ %d 股 @ %.3f，继续等待成交",
                            symbol, reason, prev.qty, prev.limit_price)
                        continue
                    self.broker.cancel(prev, "价格跌破挂单价，风控按最新价重挂")
                    self.store.append(prev)
                    self.logger.warning(
                        "风控卖单 %s 重挂：%.3f → 现价 %.3f（%s）",
                        symbol, prev.limit_price, live, reason)
                # CANCELLED / REJECTED / SKIPPED：收盘后不再补挂，否则允许重下
                elif closed:
                    continue
            elif closed:
                # 收盘后才判定出止损：当天已无法成交，不制造挂不掉的废单
                self.logger.warning("风控卖出 %s 已收盘，本轮不挂单：%s", symbol, reason)
                continue

            # 卖点优先（2026-12-09 用户改）：同一标的既有买又有卖在挂单时，
            # 以后产生的卖点为准，先前挂的买单取消——避免同标的多空单并存，
            # 卖点成交后资金/持仓相互打架。
            for o in self.store.open_orders():
                if (o.symbol == symbol and o.side == Side.BUY
                        and o.status in (OrderStatus.SUBMITTED,
                                         OrderStatus.PARTIALLY_FILLED)):
                    self.broker.cancel(o, "卖点优先：同标的出现卖点，取消在挂买单")
                    self.store.append(o)
                    self.logger.warning(
                        "卖点优先：取消 %s 在挂买单 %d 股 @ %.3f（现挂卖单）",
                        symbol, o.qty, o.limit_price)

            price = round(live * (1 - self.limit_pct),
                          3 if market_of(symbol) == "hk" else 2)
            order = Order(order_id="", symbol=symbol, side=Side.SELL,
                          qty=decision.qty, limit_price=price,
                          created_at=_now(),
                          bar_time=datetime.now().strftime("%Y-%m-%d %H:%M"),
                          period=period, signal_price=live, idem_key=idem)
            order = self.broker.submit(order)
            self.store.append(order)
            if order.status == OrderStatus.SUBMITTED:
                self.logger.warning("风控卖出 %s：%s → %d 股 @ %.3f",
                                    symbol, reason, order.qty, order.limit_price)
                # 卖点原因即时推企微（2026-12-06 用户要求，简短说明）
                try:
                    self.notifier.send_risk_exit(
                        symbol, self.names.get(symbol, ""), reason,
                        decision.source, order.qty, live, order.limit_price)
                except Exception as exc:  # noqa: BLE001 - 通知失败不影响卖出
                    self.logger.warning("风控卖点通知失败 %s: %s", symbol, exc)
                # 立即撮合：挂单价 = 现价 ×(1-limit_pct)，现价本就高于限价，
                # 真实市场必然成交——不再挂到下轮扫描（2026-12-08 用户方案 A+）
                if self.match_instant and self._try_fill_live(order, live):
                    self.logger.warning(
                        "风控卖出 %s 立即成交 %d 股 @ %.3f（实时价）",
                        symbol, order.filled_qty, order.filled_price)
                out.append({"symbol": symbol, "side": "SELL", "qty": order.qty,
                            "limit": order.limit_price, "reason": reason,
                            "source": decision.source})
            else:
                self.logger.warning("风控卖出 %s 未提交（%s）：%s",
                                    symbol, order.note, reason)
        if pos_changed:
            self.store.save_account(self.account)
        return out

    # ------------------------------------------------------------ 跨日补单
    #
    # 2026-12-09 用户需求：
    #   · 日线买卖点（B/S）收盘后产生 → 次日补单，否则没有挂单时机。
    #   · m60 卖单当日未成交 → 收盘撤单，但既然产生了卖点，仍要尽可能
    #     卖出止损 → 次日补单重挂。
    #   · m60 买点未成交 → 次日不补（影响不大）。
    # 本组方法供补单任务（--trade-only，9:45）调用：重挂昨日撤单的卖单。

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
            from paper_report import summary
            self.notifier.send_trade(order, summary(self.store),
                                     self.names.get(order.symbol, ""))
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("成交通知发送失败 %s: %s", order.symbol, exc)

    def _mark_prices(self, frames: dict[str, dict]) -> None:
        """刷新持仓市值：优先实时价，取不到再回退到本轮 K 线收盘价。"""
        changed = False
        live = self._live_prices()
        for symbol in list(self.account.positions):
            price = float(live.get(symbol) or 0)
            if price <= 0:
                for period in frames:
                    df = self._df_of(frames, period, symbol)
                    if df is not None and not df.empty:
                        price = float(df["close"].iloc[-1])
                        if price > 0:
                            break
            pos = self.account.positions.get(symbol)
            if pos and price > 0 and abs(pos.last_price - price) > 1e-9:
                pos.last_price = price
                changed = True
        if changed:
            self.store.save_account(self.account)

    # ---------------------------------------------------------------- 内部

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

    def _prev_close(self, symbol: str) -> float:
        """取标的的上一交易日收盘价（日线最近一根 close）。

        从 kline_cache 的 daily 缓存读最近一根日线 close，即昨收。
        缓存不可用或为空返回 0，调用方回退到仅用实时价与买点价封顶。
        """
        try:
            from kline_cache import KlineCache
            df = KlineCache().load(symbol, "daily")
            if df is not None and len(df) > 0:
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
        if price <= 0 or self.min_buy_amount <= 0:
            return lot
        one_lot_value = lot * price
        if one_lot_value > self.min_buy_amount:
            return lot
        lots = int(self.min_buy_amount // one_lot_value)   # 向下取整：不超上限
        return max(1, lots) * lot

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

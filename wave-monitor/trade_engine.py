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
from datetime import datetime
from pathlib import Path

import pandas as pd

from broker import Fill, Order, OrderStatus, Side
from notifier import Notifier
from broker.paper import PaperBroker
from order_store import OrderStore
from utils import PROJECT_DIR, market_of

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
        self.max_slip_pct = float(order_cfg.get("max_slip_pct", 0.01))
        self.timeout_bars = max(1, int(order_cfg.get("timeout_bars", 2)))
        # 单笔买入最低金额：一手不足这个数就按整手加倍，避免 5 元最低佣金
        # 吃掉小额交易（44 元的 ETF 被收 5 元 = 11.4%）
        self.min_buy_amount = float(order_cfg.get("min_buy_amount", 0) or 0)
        # 单标的最多持有几手（含在途买单）；0 = 不限。
        # 2026-12-04 中际旭创连续两天各买一手 → 仓位翻倍、假突破亏损失去一半
        # 第二道防线（第一道是买点质量门），默认 1 手。
        self.max_units = int(order_cfg.get("max_units_per_symbol", 1) or 0)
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

        # 持仓风控：浮亏触发强制卖出
        rcfg = raw.get("risk") or {}
        self.stop_loss_pct = float(rcfg.get("stop_loss_pct", 6.0))
        self.preclose_stop_pct = float(rcfg.get("preclose_stop_pct", 4.0))
        self.preclose_cn = tuple(rcfg.get("preclose_cn") or ("14:50", "15:00"))
        self.preclose_hk = tuple(rcfg.get("preclose_hk") or ("15:45", "16:00"))
        self._scan_signals: dict[str, str] = {}

        self.store = store or OrderStore()   # 允许注入，便于测试隔离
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

    def on_signal(self, payload: dict, bar_time: str) -> Order | None:
        """信号命中时下委托。返回订单（含 REJECTED/SKIPPED），不交易则返回 None。"""
        if not self.enabled:
            return None
        symbol = str(payload.get("symbol") or "")
        if self.symbols and symbol not in self.symbols:
            return None
        if not self._in_order_window(symbol):
            self.logger.info("模拟盘：当前不在 %s 的下单时段 %s，%s 仅推送不下单",
                             "港股" if market_of(symbol) == "hk" else "A股",
                             "-".join(self._window_of(symbol) or ()), symbol)
            return None
        signal = str(payload.get("signal") or "")
        if signal not in ("BUY", "SELL"):
            return None
        self._scan_signals[symbol] = signal    # 风控用它排除"同日有买点"的标的

        period = str(payload.get("period") or "")
        idem = f"{symbol}|{period}|{bar_time}|{signal}"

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

        side = Side.BUY if signal == "BUY" else Side.SELL
        # 实时价：一轮扫描只请求一次，挂单价与手数都用它
        live = self._live_prices({symbol}).get(symbol) or close

        # 买单：实时价 +0.2%，最高不超信号价 +1%（防止追高）
        # 卖单：实时价 -0.2%，取消「不低于信号价 -1%」的下限（2026-12-04 用户要求，
        #       让卖单更容易成交，避免止损时挂着卖不掉）
        if side == Side.BUY:
            limit = min(live * (1 + self.limit_pct), close * (1 + self.max_slip_pct))
        else:
            limit = live * (1 - self.limit_pct)

        if side == Side.BUY:
            # 单标的上限：已持有（含在途买单）达到上限则不再加仓。
            # 用「手数」计而不是金额，避免高价股一手就超过金额上限时的误判。
            lot = self._lot_size(symbol)
            pos = self.account.positions.get(symbol)
            held = pos.qty if pos else 0
            today = datetime.now().strftime("%Y-%m-%d")
            inflight = sum(o.qty for o in self.store.open_orders()
                           if o.symbol == symbol and o.side == Side.BUY
                           and o.created_at.startswith(today))
            cap = lot * self.max_units
            if self.max_units > 0 and held + inflight >= cap:
                self.logger.info(
                    "模拟盘：%s 已持有 %d 股（在途买单 %d 股），达到单标的上限 %d 手，跳过加仓",
                    symbol, held, inflight, self.max_units)
                return None
            qty = self._buy_qty(symbol, live)
        else:
            pos = self.account.positions.get(symbol)
            qty = pos.qty if pos else 0
            if qty <= 0:
                self.logger.info("模拟盘：%s 收到卖点但无持仓，跳过", symbol)
                return None

        order = Order(
            order_id="",
            symbol=symbol,
            side=side,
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
                             symbol, side.value, qty, order.limit_price)
            order.status = OrderStatus.PENDING
            order.note = "dry-run，未提交"
            return order

        order = self.broker.submit(order)
        self.store.append(order)
        if order.status == OrderStatus.SUBMITTED:
            self.logger.info("模拟盘挂单 %s %s %d 股 限价 %.3f（信号价 %.2f）",
                             symbol, side.value, order.qty, order.limit_price, close)
        else:
            self.logger.info("模拟盘 %s %s：%s", symbol, side.value, order.note)
        return order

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
            self.store.append_equity(self.account, f["invested"], mv - f["invested"])
        except Exception as exc:  # noqa: BLE001 - 交易异常不应影响扫描主流程
            self.logger.exception("模拟盘结算失败: %s", exc)
        finally:
            self._scan_signals = {}            # 每轮清空
        return fills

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
        """取该标的所属市场的下单时段。"""
        return self.order_window_hk if market_of(symbol) == "hk" else self.order_window

    def _after_close(self, market: str = "cn") -> bool:
        """是否已过该市场当日收盘时点（用下单时段终点判断）。"""
        win = self.order_window_hk if market == "hk" else self.order_window
        end = win[1] if win else ("16:00" if market == "hk" else "15:00")
        return datetime.now().strftime("%H:%M") >= end

    def _is_preclose(self, symbol: str) -> bool:
        """是否处于该市场的收盘前窗口。"""
        now = datetime.now().strftime("%H:%M")
        win = self.preclose_hk if market_of(symbol) == "hk" else self.preclose_cn
        return win[0] <= now <= win[1]

    def _risk_exits(self, frames: dict) -> list[dict]:
        """持仓风控：浮亏超阈值时强制卖出。

        两条规则（2026-12-04 用户要求）：
          1. 任意扫描，浮亏 ≥ stop_loss_pct（默认 6%）——除非本轮该标的刚出买点
          2. 收盘前扫描（A 股 14:50-15:00、港股 15:45-16:00），当日买入且浮亏 ≥
             preclose_stop_pct（默认 4%）
        持续检查（2026-12-04 用户要求）：止损卖单**未收盘就每轮继续检查**，不受
        「同日只触发一次」限制——
          · 已成交 → 停止，不再重复卖；
          · 挂单中且挂单价仍可成交（≤ 现价）→ 保留原单继续等，只记一条日志；
          · 挂单中但价格已跌破挂单价 → 撤旧单，按最新价重挂（否则永远卖不掉）；
          · 已收盘 → 不再重挂，交给下一交易日的日切与新幂等键。
        幂等键仍为 `symbol|RISK|date`：同一天所有重挂共用一条记录槽，
        `find_by_idem` 取最后一条状态，重挂不会产生新键。
        """
        if not self.enabled or self.dry_run or not self.account.positions:
            return []
        period = next(iter(frames), "m60")
        today = datetime.now().strftime("%Y-%m-%d")
        # 当日买入的加权均价：收盘前 4% 判定以「当日买入点」为基准，
        # 而不是摊薄后的持仓成本（历史低价仓会把浮亏算小）
        buy_amt: dict[str, float] = {}
        buy_qty: dict[str, int] = {}
        for o in self.store.latest_states(today).values():
            if o.side == Side.BUY and o.status == OrderStatus.FILLED:
                buy_amt[o.symbol] = buy_amt.get(o.symbol, 0.0) + o.notional + o.fee
                buy_qty[o.symbol] = buy_qty.get(o.symbol, 0) + o.filled_qty
        out: list[dict] = []

        for symbol, pos in list(self.account.positions.items()):
            if pos.qty <= 0 or pos.cost_price <= 0:
                continue
            live = self._live_prices({symbol}).get(symbol) or pos.last_price
            if live <= 0:
                continue
            # 用实时价算浮亏，不用可能滞后的 pos.last_price
            pnl = round((live - pos.cost_price) / pos.cost_price * 100, 2)
            reason = ""
            if pnl <= -self.stop_loss_pct and self._scan_signals.get(symbol) != "BUY":
                reason = (f"浮亏 {pnl:.2f}% 触发止损（阈值 {self.stop_loss_pct:g}%，"
                          f"本轮无买点）")
            elif self._is_preclose(symbol) and symbol in buy_qty:
                buy_px = buy_amt[symbol] / buy_qty[symbol]
                drop = (live - buy_px) / buy_px * 100
                if drop <= -self.preclose_stop_pct:
                    sold = min(pos.available, pos.qty)
                    frozen = pos.qty - sold
                    reason = (f"收盘前较当日买入价 {buy_px:.3f} 下跌 {drop:.2f}%"
                              f"（阈值 {self.preclose_stop_pct:g}%）→ 清历史持仓 {sold} 股"
                              + (f"，当日买入 {frozen} 股受 T+1 限制暂不处理" if frozen else ""))
            if not reason:
                continue
            # 全被 T+1 冻结时没有可卖数量，下单会被拒，直接跳过
            if pos.available <= 0:
                continue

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

            price = round(live * (1 - self.limit_pct),
                          3 if market_of(symbol) == "hk" else 2)
            order = Order(order_id="", symbol=symbol, side=Side.SELL,
                          qty=max(0, pos.available), limit_price=price,
                          created_at=_now(),
                          bar_time=datetime.now().strftime("%Y-%m-%d %H:%M"),
                          period=period, signal_price=live, idem_key=idem)
            order = self.broker.submit(order)
            self.store.append(order)
            if order.status == OrderStatus.SUBMITTED:
                self.logger.warning("风控卖出 %s：%s → %d 股 @ %.3f",
                                    symbol, reason, order.qty, order.limit_price)
                out.append({"symbol": symbol, "side": "SELL", "qty": order.qty,
                            "limit": order.limit_price, "reason": reason})
            else:
                self.logger.warning("风控卖出 %s 未提交（%s）：%s",
                                    symbol, order.note, reason)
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

    def _buy_qty(self, symbol: str, price: float) -> int:
        """买入股数：至少一手；若一手金额低于 min_buy_amount，则按整手加码。

        低价 ETF 一手只有几十元，5 元最低佣金会占去 10% 以上，加码到
        最低金额后佣金占比降到 0.05% 量级。
        """
        lot = self._lot_size(symbol)
        if price <= 0 or self.min_buy_amount <= 0:
            return lot
        one_lot_value = lot * price
        if one_lot_value >= self.min_buy_amount:
            return lot
        lots = int(-(-self.min_buy_amount // one_lot_value))   # 向上取整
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

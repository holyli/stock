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
        # 只在这个时段内下单；收盘后的轮次（16:35 / 18:30）只推信号不下单
        win = order_cfg.get("order_window") or []
        self.order_window = tuple(win) if len(win) == 2 else None

        self.store = store or OrderStore()   # 允许注入，便于测试隔离
        self.notifier = Notifier(cfg, self.logger)
        self.names = {str(s["code"]): str(s.get("name") or s["code"])
                      for s in (cfg.get("symbols") or []) if isinstance(s, dict)}
        self.account = self.store.load_account(float(raw["initial_cash"]))
        self.broker = PaperBroker(self.account, self.store,
                                  fee_cfg=raw.get("fee") or {}, logger=self.logger)
        self._prepared = False
        self._price_cache: dict[str, float] | None = None
        self._westock_cli = str((cfg.get("fetch") or {}).get(
            "westock_cli", "~/.local/bin/westock"))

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
        if not self._in_order_window():
            self.logger.info("模拟盘：当前不在下单时段 %s，%s 仅推送不下单",
                             "-".join(self.order_window or ()), symbol)
            return None
        signal = str(payload.get("signal") or "")
        if signal not in ("BUY", "SELL"):
            return None

        period = str(payload.get("period") or "")
        idem = f"{symbol}|{period}|{bar_time}|{signal}"

        exists = self.store.find_by_idem(idem)
        if exists is not None:
            self.logger.info("模拟盘：%s 已存在订单 %s（%s），跳过",
                             idem, exists.order_id, exists.status.value)
            return None

        close = float(payload.get("close") or 0)
        if close <= 0:
            return None

        side = Side.BUY if signal == "BUY" else Side.SELL
        # 以实时价让价挂单，再受信号价 ±1% 的封顶/封底约束
        live = self._live_prices({symbol}).get(symbol) or close
        if side == Side.BUY:
            limit = min(live * (1 + self.limit_pct), close * (1 + self.max_slip_pct))
        else:
            limit = max(live * (1 - self.limit_pct), close * (1 - self.max_slip_pct))

        if side == Side.BUY:
            qty = self._lot_size(symbol)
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
            from paper_report import flows
            f = flows(self.store)
            mv = self.account.market_value
            self.store.append_equity(self.account, f["invested"], mv - f["invested"])
        except Exception as exc:  # noqa: BLE001 - 交易异常不应影响扫描主流程
            self.logger.exception("模拟盘结算失败: %s", exc)
        return fills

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
        closed = self._after_close()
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
                if closed:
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
                if closed:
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
                         "at": order.filled_at})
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
            return out
        except (OSError, subprocess.SubprocessError) as exc:
            self.logger.warning("1 分钟线获取失败：%s", exc)
            return {}

    def _after_close(self) -> bool:
        """是否已过当日收盘时点（用下单时段终点判断）。"""
        end = self.order_window[1] if self.order_window else "15:00"
        return datetime.now().strftime("%H:%M") >= end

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

    def _in_order_window(self) -> bool:
        """是否处于允许下单的时段（默认 09:30–15:00）。"""
        if not self.order_window:
            return True
        now = datetime.now().strftime("%H:%M")
        start, end = self.order_window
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

    def _lot_size(self, symbol: str) -> int:
        """一手股数：A 股 100，港股按标的配置，缺失时用 default。"""
        val = self.lot_sizes.get(symbol, self.lot_sizes.get("default", 100))
        try:
            return max(1, int(val))
        except (TypeError, ValueError):
            return 100


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

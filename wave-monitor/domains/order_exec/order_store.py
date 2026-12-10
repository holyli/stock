"""模拟盘账本：订单流水 + 账户快照 + 净值曲线。

三个文件各司其职：
- `data/paper_orders.jsonl`  订单流水，**只追加不改写**，状态变更写新行带 parent_id
- `data/paper_account.json`  账户快照（现金/持仓），原子写
- `data/paper_equity.jsonl`  净值快照，每次扫描追加一条，用于算周/月/年收益

为什么不复用 state_store：那边的 key 是 `symbol|period`，只用来推进"已推送水位"，
无信号时也会前进；下单判重必须用另一套幂等键，否则会出现"推送成功但没下单"或
"推送重试导致重复下单"。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from domains.matching.broker import Account, Order, OrderStatus, Position
from domains.common.utils import PROJECT_DIR

DATA_DIR = PROJECT_DIR / "data"
ORDERS_PATH = DATA_DIR / "paper_orders.jsonl"
ACCOUNT_PATH = DATA_DIR / "paper_account.json"
EQUITY_PATH = DATA_DIR / "paper_equity.jsonl"


class OrderStore:
    def __init__(self, data_dir: Path | None = None):
        base = Path(data_dir) if data_dir else DATA_DIR
        base.mkdir(parents=True, exist_ok=True)
        self.orders_path = base / ORDERS_PATH.name
        self.account_path = base / ACCOUNT_PATH.name
        self.equity_path = base / EQUITY_PATH.name
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 账户

    def load_account(self, initial_cash: float = 0.0) -> Account:
        """读快照；不存在则按本金初始化。本金变化时以配置为准并记录。"""
        if self.account_path.exists():
            try:
                raw = json.loads(self.account_path.read_text(encoding="utf-8"))
                acc = Account.from_dict(raw)
                if abs(acc.initial_cash - float(initial_cash)) > 0.01:
                    # 本金被改过：保留持仓现金，但换新本金基准
                    acc.initial_cash = float(initial_cash)
                return acc
            except (ValueError, KeyError, OSError):
                pass
        return Account(initial_cash=float(initial_cash), cash=float(initial_cash),
                       positions={}, updated_at=_now())

    def save_account(self, acc: Account) -> None:
        """mkstemp + os.replace，崩溃不会写坏快照。"""
        acc.updated_at = _now()
        with self._lock:
            self.account_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="acct-", suffix=".json",
                                       dir=self.account_path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(acc.to_dict(), fh, ensure_ascii=False, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.account_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

    # ---------------------------------------------------------------- 订单

    def append(self, order: Order) -> None:
        """追加一条订单记录（新建或状态变更都用它）。"""
        with self._lock:
            self.orders_path.parent.mkdir(parents=True, exist_ok=True)
            with self.orders_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(order.to_dict(), ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    def load_orders(self, date: str | None = None) -> list[Order]:
        """读全部订单；传 date（YYYY-MM-DD）则只读当天的。"""
        if not self.orders_path.exists():
            return []
        out: list[Order] = []
        for line in self.orders_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if date and not str(d.get("created_at", "")).startswith(date):
                continue
            try:
                out.append(Order.from_dict(d))
            except (KeyError, ValueError, TypeError):
                continue
        return out

    def latest_states(self, date: str | None = None) -> dict[str, Order]:
        """按 order_id 归并，取每条订单的最后状态。"""
        latest: dict[str, Order] = {}
        for o in self.load_orders(date):
            latest[o.order_id] = o
        return latest

    def find_by_idem(self, idem_key: str) -> Order | None:
        """幂等查询：返回该幂等键的**最后一条**记录（含已撤销）。

        之前遇到第一条 SUBMITTED 就 return，导致同一幂等键后来被撤销后，
        再查仍返回那条 SUBMITTED，撤销等于失效、当天再也下不了单。
        调用方应自行判断状态（CANCELLED / REJECTED 视为可重下）。
        """
        last = None
        for o in self.load_orders():
            if o.idem_key == idem_key:
                last = o
        return last

    def open_orders(self) -> list[Order]:
        """仍处于挂单状态的订单（崩溃恢复时重撮合）。"""
        return [o for o in self.latest_states().values()
                if o.status in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED)]

    def todays(self) -> list[Order]:
        """当天产生过的订单（最后状态），按时间排序。"""
        today = datetime.now().strftime("%Y-%m-%d")
        items = list(self.latest_states(today).values())
        return sorted(items, key=lambda o: o.created_at)

    # ---------------------------------------------------------------- 净值

    def append_equity(self, acc: Account, invested: float = 0.0,
                      pnl: float = 0.0) -> None:
        """追加一条净值快照，日报按日期取当天最后一条。

        net_value 以「投入」为基准：1 + 盈亏/投入；无投入时记 1.0。
        """
        net_value = round(1 + pnl / invested, 6) if invested > 0 else 1.0
        rec = {
            "ts": _now(),
            "date": datetime.now().strftime("%Y-%m-%d"),
            "cash": round(acc.cash, 2),
            "market_value": acc.market_value,
            "invested": round(invested, 2),
            "pnl": round(pnl, 2),
            "net_value": net_value,
            "positions": len(acc.positions),
        }
        with self._lock:
            self.equity_path.parent.mkdir(parents=True, exist_ok=True)
            with self.equity_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    def load_equity(self) -> list[dict]:
        if not self.equity_path.exists():
            return []
        out = []
        for line in self.equity_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def daily_equity(self) -> list[dict]:
        """每个交易日只留最后一条净值，用于算区间收益。"""
        by_date: dict[str, dict] = {}
        for r in self.load_equity():
            d = str(r.get("date", ""))
            if d:
                by_date[d] = r
        return [by_date[d] for d in sorted(by_date)]

    # ---------------------------------------------------------------- 恢复

    def recover(self, account: Account) -> Account:
        """按账本重放，把快照里的现金/持仓校正到与流水一致。

        正常情况下快照就是最新的，这个函数只在快照丢失或写坏时兜底：
        以最后一批已成交订单为准重建持仓成本，现金以快照为起点不做重算
        （避免把历史全部重放一遍）。
        """
        if account.positions:
            return account
        rebuilt: dict[str, Position] = {}
        for o in self.latest_states().values():
            if o.status != OrderStatus.FILLED or o.filled_qty <= 0:
                continue
            pos = rebuilt.get(o.symbol)
            if o.side.value == "BUY":
                # 重建时一并恢复最近买点日与峰值（加仓以最后一笔为准）
                buy_date = str(o.filled_at or o.created_at)[:10] or None
                peak = float(o.filled_price or 0)
                if pos is None:
                    rebuilt[o.symbol] = Position(
                        symbol=o.symbol, qty=o.filled_qty,
                        available=o.filled_qty, frozen=0,
                        cost_price=round((o.notional + o.fee) / o.filled_qty, 4),
                        last_price=0.0,   # 交给 _mark_prices 用实时价填充
                        buy_date=buy_date, peak_price=peak)
                else:
                    total_cost = pos.cost_price * pos.qty + o.notional + o.fee
                    pos.qty += o.filled_qty
                    pos.available += o.filled_qty
                    pos.cost_price = round(total_cost / pos.qty, 4)
                    pos.last_price = 0.0
                    pos.buy_date = buy_date
                    pos.peak_price = peak
            else:
                if pos is not None:
                    pos.qty -= o.filled_qty
                    pos.available -= o.filled_qty
                    pos.last_price = 0.0
                    if pos.qty <= 0:
                        rebuilt.pop(o.symbol, None)
        account.positions = rebuilt
        return account


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

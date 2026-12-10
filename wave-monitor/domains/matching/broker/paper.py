"""模拟券商：用真实 K 线撮合，不做任何"按信号价成交"的假设。

撮合口径刻意保守——信号在收盘后才产生，真实成交只能发生在后续 K 线：
  买入：限价 L = 信号收盘价 × 1.001；下一根 low <= L 才成交，价取 min(open, L)
        一字涨停 / 跳空高开（low > L）买不进，顺延直至超时撤销
  卖出：限价 L = 信号收盘价 × 0.999；下一根 high >= L 才成交，价取 max(open, L)
        一字跌停（high < L）卖不出，顺延直至超时撤销

费用：买卖各收佣金（万三、最低 5 元）；A 股卖出加印花税千分之一，
港股买卖双边印花税各千分之一（简化处理，实际按成交金额计）。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from domains.matching.broker import Account, Fill, Order, OrderStatus, Position, Side
from domains.matching.broker.base import Broker
from domains.order_exec.order_store import OrderStore
from domains.common.utils import market_of

DEFAULT_FEE = {
    "commission_rate": 0.0003,
    "commission_min": 5.0,
    "stamp_tax_cn_sell": 0.001,
    "stamp_tax_hk": 0.001,
}


class PaperBroker(Broker):
    def __init__(self, account: Account, store: OrderStore,
                 fee_cfg: dict | None = None, logger: logging.Logger | None = None):
        self.account = account
        self.store = store
        self.fee = {**DEFAULT_FEE, **(fee_cfg or {})}
        self.logger = logger or logging.getLogger("wave-monitor")

    # ---------------------------------------------------------------- 下单

    def submit(self, order: Order) -> Order:
        """检查现金/持仓后置为 SUBMITTED 或直接拒单。"""
        if not order.order_id:
            order.order_id = uuid.uuid4().hex[:12]

        if order.side == Side.BUY:
            # 模拟盘不设本金上限：买入不做资金校验，现金允许为负
            pass
        else:
            pos = self.account.positions.get(order.symbol)
            avail = pos.available if pos else 0
            if avail <= 0:
                order.status = OrderStatus.SKIPPED
                order.note = ("无可卖持仓" if not pos else
                              f"全部被 T+1 冻结（持有 {pos.qty}，可卖 0）")
                return order
            order.qty = avail          # 用户规则：卖点清仓，但只卖可卖部分

        order.status = OrderStatus.SUBMITTED
        return order

    # ---------------------------------------------------------------- 撮合

    def try_fill(self, order: Order, bar: dict) -> Fill:
        """拿一根后续 K 线判成交。纯判定，不改账户。"""
        try:
            op = float(bar["open"])
            hi = float(bar["high"])
            lo = float(bar["low"])
        except (KeyError, TypeError, ValueError):
            return Fill(False, reason="K 线数据不完整")

        if order.side == Side.BUY:
            if lo <= order.limit_price:
                price = min(op, order.limit_price)
                return Fill(True, price=self._round_price(price, order.symbol),
                            fee=self._fee(order.side, price * order.qty, order.symbol))
            return Fill(False, reason=f"未触及：最低 {lo:.2f} > 限价 {order.limit_price:.2f}")

        if hi >= order.limit_price:
            price = max(op, order.limit_price)
            return Fill(True, price=self._round_price(price, order.symbol),
                        fee=self._fee(order.side, price * order.qty, order.symbol))
        return Fill(False, reason=f"未触及：最高 {hi:.2f} < 限价 {order.limit_price:.2f}")

    def apply_fill(self, order: Order, fill: Fill, filled_at: str = "") -> Order:
        """把成交写进账户并落盘。

        filled_at 可指定真实成交时点（分钟回溯撮合时传分钟线时间），
        缺省用当前时间。
        """
        order.status = OrderStatus.FILLED
        order.filled_qty = order.qty
        order.filled_price = round(fill.price, 3)
        order.fee = round(fill.fee, 2)
        order.filled_at = filled_at or _now()

        if order.side == Side.BUY:
            self.account.cash = round(self.account.cash - order.notional - order.fee, 2)
            pos = self.account.positions.get(order.symbol) or Position(symbol=order.symbol)
            total_cost = pos.cost_price * pos.qty + order.notional + order.fee
            pos.qty += order.qty
            # A 股当日买入冻结，港股 T+0 直接可卖
            if market_of(order.symbol) == "hk":
                pos.available += order.qty
            else:
                pos.frozen += order.qty
            pos.cost_price = round(total_cost / pos.qty, 4)
            pos.last_price = order.filled_price
            # 四条退出规则的计时与峰值以「最近成交买点」为准，加仓即重置
            pos.buy_date = str(order.filled_at)[:10] or str(order.created_at)[:10]
            pos.peak_price = float(order.filled_price)
            self.account.positions[order.symbol] = pos
        else:
            self.account.cash = round(self.account.cash + order.notional - order.fee, 2)
            pos = self.account.positions.get(order.symbol)
            if pos is not None:
                # 减仓不重置 buy_date / peak_price；清仓时随 Position 一起移除
                pos.qty -= order.qty
                pos.available = max(0, pos.available - order.qty)
                if pos.qty <= 0:
                    self.account.positions.pop(order.symbol, None)

        self.store.save_account(self.account)
        self.logger.info("模拟成交 %s %s %d 股 @ %.3f（费用 %.2f）",
                         order.symbol, order.side.value, order.filled_qty,
                         order.filled_price, order.fee)
        return order

    def cancel(self, order: Order, reason: str) -> Order:
        order.status = OrderStatus.CANCELLED
        order.note = reason
        return order

    # ---------------------------------------------------------------- 查询

    def account_snapshot(self) -> Account:
        return self.account

    def account(self) -> Account:      # noqa: D401 - 接口实现
        return self.account

    def positions(self) -> dict[str, Position]:
        return self.account.positions

    # ---------------------------------------------------------------- 日切

    def settle(self) -> int:
        """A 股 T+1 日切：frozen → available。返回解冻的标的数。"""
        n = 0
        for pos in self.account.positions.values():
            if pos.frozen:
                pos.available += pos.frozen
                pos.frozen = 0
                n += 1
        if n:
            self.store.save_account(self.account)
            self.logger.info("日切解冻 %d 只标的", n)
        return n

    # ---------------------------------------------------------------- 内部

    def mark_price(self, symbol: str, price: float) -> None:
        """用最新收盘价刷新持仓市值（每日/每轮扫描后调用）。"""
        pos = self.account.positions.get(symbol)
        if pos and price > 0:
            pos.last_price = float(price)

    def _fee(self, side: Side, notional: float, symbol: str) -> float:
        fee = max(notional * float(self.fee["commission_rate"]),
                  float(self.fee["commission_min"]))
        if market_of(symbol) == "hk":
            fee += notional * float(self.fee["stamp_tax_hk"])
        elif side == Side.SELL:
            fee += notional * float(self.fee["stamp_tax_cn_sell"])
        return round(fee, 2)

    @staticmethod
    def _round_price(price: float, symbol: str) -> float:
        """报价精度：港股统一 3 位；A 股股票 0.01、ETF/LOF 0.001。

        ETF 若按 0.01 取整，0.4409 会被抹成 0.44，低于真实限价，容易买不到。
        """
        code = str(symbol)
        if market_of(code) == "hk":
            return round(price, 3)
        if code.startswith(("5", "15", "16")):      # 沪 51/56/58、深 15/16 开头的 ETF/LOF
            return round(price, 3)
        return round(price, 2)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

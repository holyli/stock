"""Broker 抽象接口。

第一版只有 paper.py 一个实现。将来接富途时新增 broker/futu.py 实现同一组方法，
`trade_engine` 与 `order_store` 不需要改动——这是把它们隔在这里的唯一目的。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from domains.matching.broker import Account, Fill, Order, Position


class Broker(ABC):
    """券商接口。所有方法都应幂等或可安全重入。"""

    @abstractmethod
    def submit(self, order: Order) -> Order:
        """提交委托。返回更新后的 order（可能是 SUBMITTED 或 REJECTED）。"""

    @abstractmethod
    def try_fill(self, order: Order, bar: dict) -> Fill:
        """拿一根后续 K 线尝试撮合。

        bar 需包含 open/high/low/close/time 五个键。
        返回 Fill(filled=True, price, fee) 或 Fill(filled=False, reason)。
        """

    @abstractmethod
    def cancel(self, order: Order, reason: str) -> Order:
        """撤单，返回状态更新后的 order。"""

    @abstractmethod
    def account(self) -> Account:
        """当前账户快照（现金 + 持仓）。"""

    @abstractmethod
    def positions(self) -> dict[str, Position]:
        """当前持仓，按 symbol 索引。"""

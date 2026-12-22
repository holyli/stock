"""模拟盘交易的数据结构。

只放数据本身，不含任何业务逻辑，方便 broker/paper.py 用纯函数撮合、也方便
单元测试直接构造。字段命名对齐富途 OpenAPI 的 place_order 语义（side/limit_price/
trd_env 位），将来接真实券商时只换实现不换结构。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    PENDING = "PENDING"        # 已生成，未提交
    SUBMITTED = "SUBMITTED"    # 已挂单，等待后续 K 线撮合
    PARTIALLY_FILLED = "PARTIAL"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"    # 超时撤单
    REJECTED = "REJECTED"      # 现金不足 / 无持仓 / 其他
    SKIPPED = "SKIPPED"        # 信号无法执行（如无持仓的卖点），不产生订单


# 终态：不再变化
TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELLED,
            OrderStatus.REJECTED, OrderStatus.SKIPPED}


@dataclass
class Order:
    """一笔委托。"""

    order_id: str
    symbol: str
    side: Side
    qty: int
    limit_price: float
    created_at: str                  # "YYYY-MM-DD HH:MM:SS"
    bar_time: str = ""               # 触发信号的 K 线时间
    period: str = ""                 # m60 / daily
    signal_price: float = 0.0        # 信号 K 线的收盘价
    idem_key: str = ""               # symbol|period|bar_time|signal
    status: OrderStatus = OrderStatus.PENDING
    bars_waited: int = 0             # 已等待的 K 线根数
    filled_qty: int = 0
    filled_price: float = 0.0
    filled_at: str = ""
    fee: float = 0.0
    note: str = ""                   # 拒单/撤单原因
    risk_source: str = ""            # 风控卖点来源：stop/preclose/trail/time_exit/ma7_confirm（2026-12-22 看板标记用）
    # 分级撮合（2026-12-08）：成交价来源、已撮合次数、上次撮合时刻、重挂次数
    fill_source: str = ""            # quote=实时价撮合 / m1=分钟线回溯
    match_attempts: int = 0
    last_match_at: str = ""
    refill_count: int = 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["side"] = self.side.value
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Order":
        d = dict(d)
        d["side"] = Side(d["side"])
        d["status"] = OrderStatus(d["status"])
        return cls(**{k: v for k, v in d.items()
                      if k in cls.__dataclass_fields__})

    @property
    def notional(self) -> float:
        """成交金额（未扣费）。"""
        return self.filled_qty * self.filled_price


@dataclass
class Position:
    """单只标的的持仓。

    A 股 T+1：当日买入进 frozen，次日日切转为 available。
    港股 T+0：买入直接进 available，不冻结。

    buy_date / peak_price（2026-12-06 四条退出规则新增）：
    记录最近成交买点日与其后的最高价，加仓时一并重置；
    老账本缺字段时用默认值，R3/R4 不触发（见 sell_rules.evaluate_risk）。
    """

    symbol: str
    qty: int = 0                     # 总股数
    available: int = 0               # 可卖
    frozen: int = 0                  # 当日买入，不可卖
    cost_price: float = 0.0          # 摊薄成本（含费用）
    last_price: float = 0.0          # 最新收盘价
    buy_date: str | None = None       # 最近成交买点日 YYYY-MM-DD
    peak_price: float = 0.0          # 自最近买点后的最高价（实时价采样）

    @property
    def market_value(self) -> float:
        return round(self.qty * self.last_price, 2)

    @property
    def cost_value(self) -> float:
        return round(self.qty * self.cost_price, 2)

    @property
    def pnl(self) -> float:
        return round(self.market_value - self.cost_value, 2)

    @property
    def pnl_pct(self) -> float:
        if self.cost_value <= 0:
            return 0.0
        return round(self.pnl / self.cost_value * 100, 2)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(market_value=self.market_value, pnl=self.pnl,
                 pnl_pct=self.pnl_pct)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        return cls(**{k: v for k, v in d.items()
                      if k in cls.__dataclass_fields__})


@dataclass
class Fill:
    """撮合结果，由 paper.py 返回。"""

    filled: bool
    price: float = 0.0
    fee: float = 0.0
    reason: str = ""


@dataclass
class Account:
    """模拟账户快照。

    **不设本金上限**：买入不做资金校验，`cash` 允许为负（代表累计净流出）。
    「投入」与「盈亏」不再由账户推算——它们来自订单流水（见 paper_report.summary）：
        投入 = Σ买入金额 − Σ卖出回笼
        盈亏 = 持仓市值 − 投入
    这样空仓且从未交易时投入为 0，周转的钱也不会被重复计入。
    """

    initial_cash: float = 0.0           # 历史字段，保留兼容；不再作为统计基准
    cash: float = 0.0                   # 记账用，可为负
    positions: dict[str, Position] = field(default_factory=dict)
    updated_at: str = ""

    @property
    def market_value(self) -> float:
        return round(sum(p.market_value for p in self.positions.values()), 2)

    @property
    def total(self) -> float:
        """资产口径 = 持仓市值（现金不再参与，因为不设本金）。"""
        return self.market_value

    def to_dict(self) -> dict:
        return {
            "initial_cash": self.initial_cash,
            "cash": round(self.cash, 2),
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            "updated_at": self.updated_at,
            "market_value": self.market_value,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Account":
        return cls(
            initial_cash=float(d["initial_cash"]),
            cash=float(d["cash"]),
            positions={k: Position.from_dict(v)
                       for k, v in (d.get("positions") or {}).items()},
            updated_at=str(d.get("updated_at", "")),
        )

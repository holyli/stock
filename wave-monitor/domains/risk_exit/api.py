"""risk_exit 域公共接口。

对外只暴露卖出/风控判定与执行的公共函数/类；域内实现细节不对外。
"""
from domains.risk_exit.sell_rules import (
    RiskContext,
    SellConfig,
    SellDecision,
    evaluate_risk,
    signal_sell_mask,
    trading_days_since,
)
from domains.risk_exit.risk_engine import _has_today_sell_order, _risk_exits

__all__ = [
    "RiskContext",
    "SellConfig",
    "SellDecision",
    "evaluate_risk",
    "signal_sell_mask",
    "trading_days_since",
    "_has_today_sell_order",
    "_risk_exits",
]

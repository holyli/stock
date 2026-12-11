"""matching 域公共接口。

对外只暴露撮合/费用/成交判定的公共函数与类；域内实现细节不对外。
"""
from domains.matching.fill_rules import (
    buy_limit,
    judge_fill,
    judge_fill_timed,
    sell_limit,
    sell_limit_backfill,
    session_close,
    within_session,
)
from domains.matching.matcher import (
    _df_of,
    _due_for_match,
    _m1_bars,
    _mark_prices,
    _match_open_orders,
    _now,
    _parse_ts,
    _purge_stale_or_ghost,
    _refill_sell,
    _try_fill_live,
    run_matcher,
)
from domains.matching.broker import Account, Fill, Order, OrderStatus, Position, Side
from domains.matching.broker.base import Broker
from domains.matching.broker.paper import PaperBroker
from domains.matching.timer import ensure_started, is_running, stop as timer_stop

__all__ = [
    "buy_limit",
    "judge_fill",
    "judge_fill_timed",
    "sell_limit",
    "sell_limit_backfill",
    "session_close",
    "within_session",
    "run_matcher",
    "_df_of",
    "_due_for_match",
    "_m1_bars",
    "_mark_prices",
    "_match_open_orders",
    "_now",
    "_parse_ts",
    "_purge_stale_or_ghost",
    "_refill_sell",
    "_try_fill_live",
    "Account",
    "Fill",
    "Order",
    "OrderStatus",
    "Position",
    "Side",
    "Broker",
    "PaperBroker",
    "ensure_started",
    "is_running",
    "timer_stop",
]

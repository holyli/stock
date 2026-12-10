"""common 域公共接口。

对外只暴露共享工具/状态/统计的公共函数与类；域内实现细节不对外。
"""
from domains.common.utils import (
    BAR_GRACE_SECONDS,
    DAILY_CLOSE,
    PROJECT_DIR,
    is_any_trading_day,
    is_hk_trading_day,
    is_today_bar,
    is_trading_day,
    load_config,
    load_secret,
    market_of,
    market_open_on,
    prev_trading_day,
    setup_logging,
    sh_now,
    trading_day_status,
    turnover_multiple,
    validate_last_bar,
)
from domains.common.state_store import StateStore
from domains.common.scan_lock import ScanLock
from domains.common.paper_report import (
    current_holding_days, daily_pnl, flows, realized, summary,
)

__all__ = [
    "BAR_GRACE_SECONDS",
    "DAILY_CLOSE",
    "PROJECT_DIR",
    "is_any_trading_day",
    "is_hk_trading_day",
    "is_today_bar",
    "is_trading_day",
    "load_config",
    "load_secret",
    "market_of",
    "market_open_on",
    "prev_trading_day",
    "setup_logging",
    "sh_now",
    "trading_day_status",
    "turnover_multiple",
    "validate_last_bar",
    "StateStore",
    "ScanLock",
    "flows",
    "realized",
    "summary",
    "current_holding_days",
    "daily_pnl",
]

"""signals 域公共接口。

对外只暴露指标计算与信号生成的公共函数；域内实现细节不对外。
"""
from domains.signals.indicator import (
    EXPORT_COLUMNS,
    compute_indicators,
    kdj_series,
    latest_signal,
    normalize_columns,
)

__all__ = [
    "EXPORT_COLUMNS",
    "compute_indicators",
    "kdj_series",
    "latest_signal",
    "normalize_columns",
]

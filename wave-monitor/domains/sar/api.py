"""sar 域公共接口。

对外只暴露 SAR 计算入口与配置加载；域内实现细节不对外。
其他域 / tools / tests 一律 import 本模块，禁止直接 import sar.py。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from domains.common.api import load_config
from domains.sar.sar import (
    RESULT_COLUMNS,
    SarAf,
    SarConfig,
    SarResult,
    sar_at_index,
    sar_series as _sar_series,
)
from domains.signals.api import normalize_columns

__all__ = [
    "SarAf",
    "SarConfig",
    "SarResult",
    "load_sar_config",
    "sar_at",
    "sar_series",
]


def load_sar_config(path=None) -> SarConfig:
    """从 config.yaml 的 sar 段构建配置；缺段/缺键回退到 Wilder 默认值。"""
    raw = load_config(path).get("sar") or {}

    def num(key: str, default, cast):
        try:
            return cast(raw.get(key, default))
        except (TypeError, ValueError):
            return default

    start = num("af_start", 0.02, float)
    step = num("af_step", 0.02, float)
    cap = num("af_max", 0.2, float)
    by_period: dict[str, SarAf] = {}
    raw_periods = raw.get("by_period") or {}
    for period in ("m60", "daily"):
        item = raw_periods.get(period) or {}
        by_period[period] = SarAf(
            float(item.get("af_start", start)),
            float(item.get("af_step", step)),
            float(item.get("af_max", cap)),
        )
    return SarConfig(af_start=start, af_step=step, af_max=cap, by_period=by_period)


def sar_at(df: pd.DataFrame, at, period: str = "m60",
           cfg: SarConfig | None = None) -> SarResult:
    """在指定时间点取 SAR，只使用 time <= at 的最后一根 K 线。

    at 支持字符串 / datetime / Timestamp；带时区的时间先转北京时间再去掉时区。
    at 早于首根 K 线时返回空结果（sar=None），不抛异常。
    period 只用于选择 AF 分档与结果标注，不触发任何取数；周期隔离由调用方保证。
    """
    cfg = cfg or load_sar_config()
    ts = pd.Timestamp(at)
    if ts is pd.NaT:
        raise ValueError("at 不是可解析的时间")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Shanghai").tz_localize(None)

    work = normalize_columns(df)
    if work.empty:
        return SarResult(period=period)
    mask = (work["time"] <= ts).to_numpy()
    if not bool(mask.any()):
        return SarResult(period=period)
    idx = int(np.flatnonzero(mask)[-1])
    return sar_at_index(work, idx, cfg, period)


def sar_series(df: pd.DataFrame, period: str = "m60",
               cfg: SarConfig | None = None) -> pd.DataFrame:
    """逐根计算 SAR，返回 time/sar/trend/color/af/ep。"""
    cfg = cfg or load_sar_config()
    return _sar_series(df, cfg, period).loc[:, list(RESULT_COLUMNS)]

"""candle_shadow 域公共接口。

对外只暴露影线判定入口与配置加载；域内实现细节不对外。
其他域 / tools / tests 一律 import 本模块，禁止直接 import shadow.py。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from domains.candle_shadow.shadow import (
    RESULT_COLUMNS,
    ShadowConfig,
    ShadowResult,
    classify,
    shadow_at_index,
)
from domains.common.api import load_config
from domains.signals.api import normalize_columns

__all__ = [
    "ShadowConfig",
    "ShadowResult",
    "load_shadow_config",
    "shadow_at",
    "shadow_series",
]


def load_shadow_config(path=None) -> ShadowConfig:
    """从 config.yaml 的 candle_shadow 段构建配置；缺段/缺键回退显著影线默认值。"""
    raw = load_config(path).get("candle_shadow") or {}

    def num(key: str, default: float) -> float:
        try:
            value = float(raw.get(key, default))
            return value if np.isfinite(value) else default
        except (TypeError, ValueError):
            return default

    try:
        return ShadowConfig(
            min_body_mult=num("min_body_mult", 1.0),
            min_range_ratio=num("min_range_ratio", 0.6),
        )
    except ValueError:
        return ShadowConfig()


def shadow_at(df: pd.DataFrame, at, period: str = "m60",
              cfg: ShadowConfig | None = None) -> ShadowResult:
    """在指定时间点取影线判定，只使用 time <= at 的最后一根 K 线。

    at 支持字符串 / datetime / Timestamp；带时区的时间先转北京时间再去掉时区。
    at 早于首根 K 线时返回空结果（shadow_type="none"、几何量 None），不抛异常。
    period 只用于结果标注，不触发任何取数；周期隔离由调用方保证。
    """
    cfg = cfg or load_shadow_config()
    ts = pd.Timestamp(at)
    if ts is pd.NaT:
        raise ValueError("at 不是可解析的时间")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Shanghai").tz_localize(None)

    work = normalize_columns(df)
    if work.empty:
        return ShadowResult(period=period)
    mask = (work["time"] <= ts).to_numpy()
    if not bool(mask.any()):
        return ShadowResult(period=period)
    idx = int(np.flatnonzero(mask)[-1])
    return shadow_at_index(work, idx, cfg, period)


def shadow_series(df: pd.DataFrame, period: str = "m60",
                  cfg: ShadowConfig | None = None) -> pd.DataFrame:
    """逐根判定是否上影线 / 下影线，返回 time/has_upper/has_lower/shadow_type + 几何量。"""
    cfg = cfg or load_shadow_config()
    return classify(df, cfg, period).loc[:, list(RESULT_COLUMNS)]

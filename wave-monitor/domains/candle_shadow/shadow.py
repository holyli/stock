"""K 线影线判定（显著影线口径）：纯函数，无 IO、无配置读取。

回答「给定已按周期隔离的一段 OHLC 上，每根 / 某个时间点的 K 线是否为上影线、
下影线」。本模块不取数、不判断周期、不混算 m60 与 daily 样本；`period` 只用于
结果标注。调用方传入已按周期隔离的行情，周期隔离由调用方保证。

几何量（每根 K 线）：
    body  = abs(close - open)
    upper = max(high - max(open, close), 0)
    lower = max(min(open, close) - low, 0)
    total = max(high - low, 0)
    upper_ratio / lower_ratio / body_ratio = 各自长度 ÷ total（total == 0 记 0）

显著影线判定（默认 min_body_mult=1.0、min_range_ratio=0.6）：
    上影线 = upper >= body × min_body_mult 且 upper / total >= min_range_ratio
    下影线 = lower >= body × min_body_mult 且 lower / total >= min_range_ratio
    shadow_type 取 "upper" / "lower" / "both" / "none"。比较带 1e-9 浮点容差。
    默认 0.6 下单根不可能同时满足上/下影线（两端占比之和 ≤ 1），"both"
    仅在把 min_range_ratio 调到 ≤ 0.5 时才可能出现（如等长十字星）。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from domains.signals.api import normalize_columns

EPS = 1e-9
METRIC_COLUMNS = (
    "time", "upper", "lower", "body", "total",
    "upper_ratio", "lower_ratio", "body_ratio",
)
RESULT_COLUMNS = (
    "time", "has_upper", "has_lower", "shadow_type",
    "upper", "lower", "body", "upper_ratio", "lower_ratio", "body_ratio",
)
SHADOW_TYPES = ("upper", "lower", "both", "none")


@dataclass(frozen=True)
class ShadowConfig:
    """显著影线阈值。影线相对实体的最小倍数、相对全幅的最小占比。"""

    min_body_mult: float = 1.0
    min_range_ratio: float = 0.6

    def __post_init__(self) -> None:
        if not np.isfinite(self.min_body_mult) or self.min_body_mult < 0:
            raise ValueError("min_body_mult 必须为非负有限数")
        if not np.isfinite(self.min_range_ratio) or not (0 <= self.min_range_ratio <= 1):
            raise ValueError("min_range_ratio 必须在 [0, 1] 内")


@dataclass(frozen=True)
class ShadowResult:
    """单根 K 线的影线判定与几何量。"""

    has_upper: bool = False
    has_lower: bool = False
    shadow_type: str = "none"
    upper: float | None = None
    lower: float | None = None
    body: float | None = None
    upper_ratio: float | None = None
    lower_ratio: float | None = None
    body_ratio: float | None = None
    as_of: pd.Timestamp | None = None
    period: str = "m60"

    def to_dict(self) -> dict:
        return {
            "time": self.as_of,
            "has_upper": self.has_upper,
            "has_lower": self.has_lower,
            "shadow_type": self.shadow_type,
            "upper": self.upper,
            "lower": self.lower,
            "body": self.body,
            "upper_ratio": self.upper_ratio,
            "lower_ratio": self.lower_ratio,
            "body_ratio": self.body_ratio,
            "period": self.period,
        }


def _arrays(work: pd.DataFrame) -> tuple[np.ndarray, ...]:
    """取 OHLC 有效掩码与几何量；缺数/非有限行以 NaN 占位。"""
    ohlc = work[["open", "high", "low", "close"]].to_numpy(dtype=float)
    valid = np.isfinite(ohlc).all(axis=1)
    o, h, l, c = (np.where(valid, ohlc[:, i], np.nan) for i in range(4))

    upper = np.maximum(h - np.maximum(o, c), 0.0)
    lower = np.maximum(np.minimum(o, c) - l, 0.0)
    body = np.abs(c - o)
    total = np.maximum(h - l, 0.0)

    safe_total = np.where(total > EPS, total, 1.0)
    upper_ratio = np.where(total > EPS, upper / safe_total, 0.0)
    lower_ratio = np.where(total > EPS, lower / safe_total, 0.0)
    body_ratio = np.where(total > EPS, body / safe_total, 0.0)

    for arr in (upper, lower, body, total, upper_ratio, lower_ratio, body_ratio):
        arr[~valid] = np.nan
    return valid, upper, lower, body, total, upper_ratio, lower_ratio, body_ratio


def shadow_metrics(df: pd.DataFrame) -> pd.DataFrame:
    """逐根输出几何量，不做阈值判定（time/upper/lower/body/total/三项 ratio）。"""
    work = normalize_columns(df)
    if work.empty:
        return pd.DataFrame(columns=list(METRIC_COLUMNS))
    _, upper, lower, body, total, ur, lr, br = _arrays(work)
    return pd.DataFrame({
        "time": work["time"].to_numpy(),
        "upper": upper,
        "lower": lower,
        "body": body,
        "total": total,
        "upper_ratio": ur,
        "lower_ratio": lr,
        "body_ratio": br,
    }).loc[:, list(METRIC_COLUMNS)]


def classify(df: pd.DataFrame, cfg: ShadowConfig | None = None,
             period: str = "m60") -> pd.DataFrame:
    """逐根判定是否上影线 / 下影线，返回 time/has_upper/has_lower/shadow_type + 几何量。"""
    cfg = cfg or ShadowConfig()
    metrics = shadow_metrics(df)
    if metrics.empty:
        return pd.DataFrame(columns=list(RESULT_COLUMNS))

    upper = metrics["upper"].to_numpy(dtype=float)
    lower = metrics["lower"].to_numpy(dtype=float)
    body = metrics["body"].to_numpy(dtype=float)
    total = metrics["total"].to_numpy(dtype=float)
    ur = metrics["upper_ratio"].to_numpy(dtype=float)
    lr = metrics["lower_ratio"].to_numpy(dtype=float)
    valid = (np.isfinite(upper) & np.isfinite(lower)
             & np.isfinite(body) & (total > EPS))  # 一字线无影线

    body_gate = body * cfg.min_body_mult - EPS
    has_upper = valid & (upper >= body_gate) & (ur >= cfg.min_range_ratio - EPS)
    has_lower = valid & (lower >= body_gate) & (lr >= cfg.min_range_ratio - EPS)

    shadow_type = np.full(len(metrics), "none", dtype=object)
    shadow_type[has_upper] = "upper"
    shadow_type[has_lower] = "lower"
    shadow_type[has_upper & has_lower] = "both"

    out = metrics.copy()
    out["has_upper"] = has_upper
    out["has_lower"] = has_lower
    out["shadow_type"] = shadow_type
    return out.loc[:, list(RESULT_COLUMNS)]


def shadow_at_index(df: pd.DataFrame, idx: int, cfg: ShadowConfig | None = None,
                    period: str = "m60") -> ShadowResult:
    """按位置取影线结果；idx 为归一化后（时间升序）的下标。"""
    series = classify(df, cfg, period)
    if idx < 0 or idx >= len(series):
        return ShadowResult(period=period)
    row = series.iloc[int(idx)]
    return ShadowResult(
        has_upper=bool(row["has_upper"]),
        has_lower=bool(row["has_lower"]),
        shadow_type=str(row["shadow_type"]),
        upper=float(row["upper"]),
        lower=float(row["lower"]),
        body=float(row["body"]),
        upper_ratio=float(row["upper_ratio"]),
        lower_ratio=float(row["lower_ratio"]),
        body_ratio=float(row["body_ratio"]),
        as_of=row["time"],
        period=period,
    )

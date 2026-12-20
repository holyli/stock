"""抛物线 SAR（Wilder Parabolic SAR）：纯函数，无 IO、无配置读取。

回答「给定级别（m60 / daily）的一段 OHLC 上，每根 / 某个时间点的 SAR 是多少、
处于上升还是下降趋势」。本模块不取数、不判断周期、不混算两种周期样本；
调用方传入已按周期隔离的行情，`period` 只用于选择 AF 参数分档与结果标注。

算法（J. W. Wilder 原始口径）：
    SAR_t = SAR_{t-1} + AF * (EP - SAR_{t-1})
    上升趋势：SAR 不得高于前两根 low；价格跌破 SAR 则反转，SAR 取前 EP、AF 复位。
    下降趋势：SAR 不得低于前两根 high；价格升破 SAR 则反转，SAR 取前 EP、AF 复位。
    EP 创新高/新低时 AF += step，封顶 af_max。
    上升（SAR 在价下方）记红，下降（SAR 在价上方）记绿。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from domains.signals.api import normalize_columns

RESULT_COLUMNS = ("time", "sar", "trend", "color", "af", "ep")


@dataclass(frozen=True)
class SarAf:
    """单一级别的 AF 参数。"""

    af_start: float = 0.02
    af_step: float = 0.02
    af_max: float = 0.2


@dataclass(frozen=True)
class SarConfig:
    """SAR 参数。全局默认 + 按周期覆盖；周期只影响 AF 分档，不改算法。"""

    af_start: float = 0.02
    af_step: float = 0.02
    af_max: float = 0.2
    # 显式按级别覆盖；为空（默认）时一律用上面的全局参数。
    by_period: dict[str, SarAf] = field(default_factory=dict)

    def af_for(self, period: str) -> SarAf:
        return self.by_period.get(period) or SarAf(
            self.af_start, self.af_step, self.af_max)


@dataclass(frozen=True)
class SarResult:
    sar: float | None = None
    trend: str | None = None          # "up" / "down"
    color: str | None = None          # "红" / "绿"
    af: float | None = None
    ep: float | None = None
    as_of: pd.Timestamp | None = None
    period: str = "m60"

    def to_dict(self) -> dict:
        return {
            "time": self.as_of,
            "sar": self.sar,
            "trend": self.trend,
            "color": self.color,
            "af": self.af,
            "ep": self.ep,
            "period": self.period,
        }


def _finite(work: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """取 high/low/close，缺失值前向/后向填充，保证递推不中断。"""
    cols = []
    for name in ("high", "low", "close"):
        s = pd.to_numeric(work[name], errors="coerce")
        s = s.ffill().bfill()
        cols.append(s.to_numpy(dtype=float))
    high, low, close = cols
    if len(close) and not np.isfinite(close).all():
        # 整列缺数（极端情况）时用 0 兜底，只求不抛异常
        high, low, close = (np.nan_to_num(a) for a in (high, low, close))
    return high, low, close


def sar_series(df: pd.DataFrame, cfg: SarConfig | None = None,
               period: str = "m60") -> pd.DataFrame:
    """对整段行情逐根计算 SAR，返回 time/sar/trend/color/af/ep 明细表。"""
    cfg = cfg or SarConfig()
    work = normalize_columns(df)
    n = len(work)
    empty = pd.DataFrame(columns=list(RESULT_COLUMNS))
    if n == 0:
        return empty

    high, low, close = _finite(work)
    afp = cfg.af_for(period)
    start, step, cap = afp.af_start, afp.af_step, afp.af_max

    sar_arr = np.zeros(n, dtype=float)
    ep_arr = np.zeros(n, dtype=float)
    af_arr = np.zeros(n, dtype=float)
    trend_arr = np.empty(n, dtype=object)

    # 首根定初始趋势：收阳（含平）为上升，否则下降。
    up = bool(close[0] >= 0) if n == 1 else bool(close[1] >= close[0])
    trend = "up" if up else "down"
    sar = float(low[0]) if up else float(high[0])
    ep = float(high[0]) if up else float(low[0])
    af = start
    sar_arr[0], ep_arr[0], af_arr[0], trend_arr[0] = sar, ep, af, trend

    for i in range(1, n):
        prev_sar = sar_arr[i - 1]
        prev_ep = ep_arr[i - 1]
        prev_af = af_arr[i - 1]
        new_sar = prev_sar + prev_af * (prev_ep - prev_sar)

        if trend == "up":
            new_sar = min(new_sar, low[i - 1])
            if i >= 2:
                new_sar = min(new_sar, low[i - 2])
            if low[i] < new_sar:                       # 跌破 → 反转为下降
                new_sar = prev_ep
                trend = "down"
                ep = float(low[i])
                af = start
            else:
                if high[i] > prev_ep:
                    ep = float(high[i])
                    af = min(prev_af + step, cap)
                else:
                    ep, af = prev_ep, prev_af
        else:
            new_sar = max(new_sar, high[i - 1])
            if i >= 2:
                new_sar = max(new_sar, high[i - 2])
            if high[i] > new_sar:                      # 升破 → 反转为上升
                new_sar = prev_ep
                trend = "up"
                ep = float(high[i])
                af = start
            else:
                if low[i] < prev_ep:
                    ep = float(low[i])
                    af = min(prev_af + step, cap)
                else:
                    ep, af = prev_ep, prev_af

        sar_arr[i], ep_arr[i], af_arr[i], trend_arr[i] = new_sar, ep, af, trend

    out = pd.DataFrame({
        "time": work["time"].to_numpy(),
        "sar": sar_arr,
        "trend": trend_arr,
        "color": np.where(trend_arr == "up", "红", "绿"),
        "af": af_arr,
        "ep": ep_arr,
    })
    return out.loc[:, list(RESULT_COLUMNS)]


def sar_at_index(df: pd.DataFrame, idx: int, cfg: SarConfig | None = None,
                 period: str = "m60") -> SarResult:
    """按位置取 SAR 结果；idx 为归一化后（时间升序）的下标。"""
    series = sar_series(df, cfg, period)
    if idx < 0 or idx >= len(series):
        return SarResult(period=period)
    row = series.iloc[int(idx)]
    return SarResult(
        sar=float(row["sar"]),
        trend=str(row["trend"]),
        color=str(row["color"]),
        af=float(row["af"]),
        ep=float(row["ep"]),
        as_of=row["time"],
        period=period,
    )

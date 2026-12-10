"""kdj_score 域公共接口。

对外只暴露打分入口与配置加载；域内实现细节不对外。
其他域 / tools / tests 一律 import 本模块，禁止直接 import scorer.py。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from domains.common.api import load_config
from domains.kdj_score.scorer import (
    RESULT_COLUMNS,
    KdjScoreConfig,
    PeriodBars,
    ScoreResult,
    score_at_index,
    score_series as _score_series,
)
from domains.signals.api import normalize_columns

__all__ = [
    "KdjScoreConfig",
    "PeriodBars",
    "ScoreResult",
    "load_score_config",
    "score_at",
    "score_series",
]


def load_score_config(path=None) -> KdjScoreConfig:
    """从 config.yaml 的 kdj_score 段构建配置；缺段/缺键回退到默认值。"""
    raw = load_config(path).get("kdj_score") or {}

    def num(key: str, default, cast):
        try:
            return cast(raw.get(key, default))
        except (TypeError, ValueError):
            return default

    by_period: dict[str, PeriodBars] = {}
    raw_periods = raw.get("by_period") or {}
    for period, fresh, far in (("m60", 2, 8), ("daily", 1, 5)):
        item = raw_periods.get(period) or {}
        by_period[period] = PeriodBars(
            fresh_bars=int(item.get("fresh_bars", fresh)),
            far_bars=int(item.get("far_bars", far)),
        )

    return KdjScoreConfig(
        n=num("n", 9, int),
        m1=num("m1", 3, int),
        m2=num("m2", 3, int),
        near_band=num("near_band", 3.0, float),
        rise_bars=num("rise_bars", 2, int),
        wide_gap=num("wide_gap", 12.0, float),
        far_sep=num("far_sep", 10.0, float),
        by_period=by_period,
    )


def score_at(df: pd.DataFrame, at, period: str = "m60",
             cfg: KdjScoreConfig | None = None) -> ScoreResult:
    """在指定时间点打分，只使用 time <= at 的最后一根 K 线。

    at 支持字符串 / datetime / Timestamp；带时区的时间先转北京时间再去掉时区。
    at 早于首根 K 线时返回 insufficient（score=0），不抛异常。
    period 只用于选择根数门槛，不触发任何取数；m60/daily 由调用方保证隔离。
    """
    cfg = cfg or load_score_config()
    ts = pd.Timestamp(at)
    if ts is pd.NaT:
        raise ValueError("at 不是可解析的时间")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("Asia/Shanghai").tz_localize(None)

    work = normalize_columns(df)
    mask = (work["time"] <= ts).to_numpy()
    if not bool(mask.any()):
        return ScoreResult(score=0, state="insufficient",
                           reason="at 早于首根 K 线", as_of=None)
    idx = int(np.flatnonzero(mask)[-1])
    return score_at_index(work, idx, cfg, period)


def score_series(df: pd.DataFrame, period: str = "m60",
                 cfg: KdjScoreConfig | None = None) -> pd.DataFrame:
    """逐根打分，返回 time/score/state/reason/k/d/j/gap/age/cross_type。"""
    cfg = cfg or load_score_config()
    return _score_series(df, cfg, period).loc[:, list(RESULT_COLUMNS)]

"""KDJ 金叉临近度打分：纯函数，无 IO、无配置读取。

回答「给定时间点是否即将 / 刚过 KDJ 金叉」，输出 [-10, 10] 的整数分。
所有判据只使用 time <= at 的 K 线：kdj_series 的 rolling / ewm(adjust=False)
都是因果计算，因此在整段序列上算完再截取，不会引入未来信息。
本模块不取数、不判断周期，由调用方传入已按周期隔离的行情。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from domains.signals.api import kdj_series, normalize_columns

STATES = ("insufficient", "imminent_golden", "just_golden", "aged_golden",
          "death_cross", "neutral", "far_from_golden")
RESULT_COLUMNS = ("time", "score", "state", "reason", "k", "d", "j",
                  "gap", "age", "cross_type")


@dataclass(frozen=True)
class PeriodBars:
    """按周期区分的根数门槛（KDJ 点数阈值跨周期共用）。"""

    fresh_bars: int = 2
    far_bars: int = 8


@dataclass(frozen=True)
class KdjScoreConfig:
    n: int = 9
    m1: int = 3
    m2: int = 3
    near_band: float = 3.0
    rise_bars: int = 2
    wide_gap: float = 12.0
    far_sep: float = 10.0
    by_period: dict[str, PeriodBars] = field(default_factory=lambda: {
        "m60": PeriodBars(2, 8),
        "daily": PeriodBars(1, 5),
    })

    def bars_for(self, period: str) -> PeriodBars:
        return self.by_period.get(period, self.by_period["m60"])


@dataclass(frozen=True)
class ScoreResult:
    score: int
    state: str
    reason: str
    as_of: pd.Timestamp | None = None
    k: float | None = None
    d: float | None = None
    j: float | None = None
    gap: float | None = None
    age: int | None = None
    cross_type: str | None = None

    def to_dict(self) -> dict:
        return {
            "time": self.as_of,
            "score": self.score,
            "state": self.state,
            "reason": self.reason,
            "k": self.k,
            "d": self.d,
            "j": self.j,
            "gap": self.gap,
            "age": self.age,
            "cross_type": self.cross_type,
        }


@dataclass(frozen=True)
class _Prepared:
    work: pd.DataFrame
    k: np.ndarray
    d: np.ndarray
    j: np.ndarray
    valid: np.ndarray
    cross_idx: np.ndarray
    cross_kind: np.ndarray


def _prepare(df: pd.DataFrame, cfg: KdjScoreConfig) -> _Prepared:
    work = normalize_columns(df)
    k_s, d_s, j_s = kdj_series(work, n=cfg.n, m1=cfg.m1, m2=cfg.m2)
    k = k_s.to_numpy(dtype=float)
    d = d_s.to_numpy(dtype=float)
    j = j_s.to_numpy(dtype=float)
    valid = np.isfinite(k) & np.isfinite(d)

    golden = np.zeros(len(work), dtype=bool)
    death = np.zeros(len(work), dtype=bool)
    if len(work) > 1:
        golden[1:] = (valid[1:] & valid[:-1]
                      & (k[1:] > d[1:]) & (k[:-1] <= d[:-1]))
        death[1:] = (valid[1:] & valid[:-1]
                     & (k[1:] < d[1:]) & (k[:-1] >= d[:-1]))
    cross_idx = np.flatnonzero(golden | death)
    cross_kind = np.where(golden[cross_idx], "golden", "death")
    return _Prepared(work, k, d, j, valid, cross_idx, cross_kind)


def _insufficient(work: pd.DataFrame, pos: int | None = None) -> ScoreResult:
    as_of = work["time"].iloc[pos] if pos is not None and 0 <= pos < len(work) else None
    return ScoreResult(score=0, state="insufficient", reason="有效 K/D 不足", as_of=as_of)


def _rising(prep: _Prepared, pos: int, bars: int) -> bool:
    """K 连续 bars 根上行（含当根）。"""
    for off in range(max(1, bars)):
        cur, prev = pos - off, pos - off - 1
        if (prev < 0 or not np.isfinite(prep.k[cur])
                or not np.isfinite(prep.k[prev]) or prep.k[cur] <= prep.k[prev]):
            return False
    return True


def _result(score: int, state: str, reason: str, prep: _Prepared,
            pos: int, age: int | None, cross_type: str | None) -> ScoreResult:
    return ScoreResult(
        score=int(np.clip(score, -10, 10)),
        state=state,
        reason=reason,
        as_of=prep.work["time"].iloc[pos],
        k=float(prep.k[pos]),
        d=float(prep.d[pos]),
        j=float(prep.j[pos]),
        gap=float(prep.k[pos] - prep.d[pos]),
        age=age,
        cross_type=cross_type,
    )


def _score_at(pos: int, prep: _Prepared, cfg: KdjScoreConfig,
              period: str) -> ScoreResult:
    n = len(prep.work)
    if pos < 0 or pos >= n or n < cfg.n + 2 or not prep.valid[pos]:
        return _insufficient(prep.work, pos if 0 <= pos < n else None)

    k, d = prep.k[pos], prep.d[pos]
    gap = k - d
    dk = k - prep.k[pos - 1] if pos > 0 and np.isfinite(prep.k[pos - 1]) else 0.0
    rise = _rising(prep, pos, cfg.rise_bars)

    ci = int(np.searchsorted(prep.cross_idx, pos, side="right")) - 1
    if ci >= 0:
        cross_type = str(prep.cross_kind[ci])
        age = pos - int(prep.cross_idx[ci])
    else:
        cross_type, age = None, None
    pb = cfg.bars_for(period)

    # 1. 即将金叉：K 在 D 下方贴近且连续上行。优先于旧死叉（新形态优先）。
    if gap < 0 and abs(gap) <= cfg.near_band and rise:
        score = round(6 + 4 * (1 - abs(gap) / cfg.near_band))
        return _result(score, "imminent_golden", "K 自下方贴近 D 且连续上行",
                       prep, pos, age, cross_type)

    # 2. 刚过金叉：最近一次为金叉且在新鲜窗口内，分数随根数衰减。
    if cross_type == "golden" and age is not None and age <= pb.fresh_bars:
        score = 10 - 2 * age
        if gap > cfg.wide_gap:
            score -= 2
        return _result(score, "just_golden", "最近一次为金叉，处于新鲜窗口",
                       prep, pos, age, cross_type)

    # 3. 金叉老化：过渡带，分数由正线性衰减到负，避免断崖。
    if cross_type == "golden" and age is not None and age <= pb.far_bars:
        span = max(1, pb.far_bars - pb.fresh_bars)
        score = round(4 - 8 * (age - pb.fresh_bars) / span)
        return _result(score, "aged_golden", "金叉已过新鲜窗口但未远离",
                       prep, pos, age, cross_type)

    # 4. 最近一次为死叉：整档为负；K 掉头回升只做小幅修复。
    if cross_type == "death":
        score = -10 + min(4, age)
        if dk > 0:
            score += 2
        return _result(score, "death_cross", "最近一次交叉为死叉",
                       prep, pos, age, cross_type)

    # 5. 贴近 D 但方向未确认：不表态。
    if abs(gap) <= cfg.near_band:
        return _result(0, "neutral", "贴近 D 但 K 未连续上行",
                       prep, pos, age, cross_type)

    # 6. 明显偏离金叉形态：金叉过远或全序列无交叉。
    score = -5 - min(5, int(abs(gap) / cfg.far_sep))
    if dk < 0:
        score -= 1
    return _result(score, "far_from_golden", "金叉已远离或全序列无交叉",
                   prep, pos, age, cross_type)


def score_at_index(df: pd.DataFrame, idx: int, cfg: KdjScoreConfig | None = None,
                   period: str = "m60") -> ScoreResult:
    """按位置打分。idx 为归一化后（时间升序）的下标。"""
    cfg = cfg or KdjScoreConfig()
    return _score_at(int(idx), _prepare(df, cfg), cfg, period)


def score_series(df: pd.DataFrame, cfg: KdjScoreConfig | None = None,
                 period: str = "m60") -> pd.DataFrame:
    """对整段行情逐根打分，返回 time/score/state/... 明细表。"""
    cfg = cfg or KdjScoreConfig()
    prep = _prepare(df, cfg)
    rows = [_score_at(i, prep, cfg, period).to_dict() for i in range(len(prep.work))]
    return pd.DataFrame(rows, columns=list(RESULT_COLUMNS))

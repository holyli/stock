"""行业/主题五维强弱评分与状态标签（方案 1.5 / 1.7 / 2 / 3 条件打分口径）。"""
from __future__ import annotations

import numpy as np
import pandas as pd

DEFAULT_THEMES = [
    {"name": "半导体", "code": "pt01801081", "chain": "设备/材料/制造/设计/封测"},
    {"name": "地产", "code": "pt02311023", "chain": "开发/商业地产/地产服务"},
    {"name": "保险", "code": "pt01801194", "chain": "五大保险权重"},
    {"name": "创新药", "code": "pt02131362", "chain": "创新药/CXO/器械"},
    {"name": "人形机器人", "code": "pt02GN2238", "chain": "整机/减速器/丝杠/执行器/传感器"},
    {"name": "鸿蒙", "code": "pt02101423", "chain": "软件/安全/硬件/算力/终端"},
]

WEIGHTS = {
    "relative_score": 0.25,
    "trend_score": 0.25,
    "volume_score": 0.15,
    "breadth_score": 0.20,
    "capital_score": 0.15,
}
MIN_VALID_WEIGHT = 0.60  # 方案 1.4 / 2.7


def load_config(cfg: dict | None = None) -> dict:
    c = (cfg or {}).get("industry_trend", {}) or {}
    return {
        "enabled": bool(c.get("enabled", True)),
        "daily_bars": int(c.get("daily_bars", 300)),
        "benchmark": str(c.get("benchmark", "sh000001")),
        "top_industries": int(c.get("top_industries", 6)),
        "themes": c.get("themes") or DEFAULT_THEMES,
    }


def add_indicators(df: pd.DataFrame, bench: pd.DataFrame | None,
                   breadth: dict | None = None) -> pd.DataFrame:
    """计算方案 1.7 的基础指标；breadth 提供当日上涨家数占比与主力资金。"""
    d = df.sort_values("time").copy().reset_index(drop=True)
    d["pct_chg"] = d["close"].pct_change() * 100
    for n in (5, 10, 20):
        d[f"ret_{n}d"] = d["close"].pct_change(n) * 100
    for n in (5, 10, 20, 60):
        d[f"ma{n}"] = d["close"].rolling(n).mean()

    if bench is not None and not bench.empty:
        bm = bench[["time", "close"]].rename(columns={"close": "bm_close"})
        d = d.merge(bm, on="time", how="left")
        d["bm_close"] = d["bm_close"].ffill()
        for n in (5, 10, 20):
            d[f"bm_ret_{n}d"] = d["bm_close"].pct_change(n) * 100
            d[f"excess_{n}d"] = d[f"ret_{n}d"] - d[f"bm_ret_{n}d"]
        d["rs"] = d["close"] / d["bm_close"]
    else:
        for n in (5, 10, 20):
            d[f"bm_ret_{n}d"] = np.nan
            d[f"excess_{n}d"] = np.nan
        d["rs"] = np.nan
    for n in (10, 20, 60):
        d[f"rs_ma{n}"] = d["rs"].rolling(n).mean()
    d["rs_ma20_prev"] = d["rs_ma20"].shift(1)

    d["amount_ma5"] = d["amount"].rolling(5).mean()
    d["amount_ma20"] = d["amount"].rolling(20).mean()
    d["amount_ratio_5d"] = d["amount"] / d["amount_ma5"]
    d["amount_ratio_20d"] = d["amount"] / d["amount_ma20"]
    d["high_20d"] = d["high"].rolling(20).max()
    d["breakout_20d"] = d["close"] > d["high_20d"].shift(1)

    # 广度与资金只有当日行情榜可得，写入最后一行（历史行保持 NaN）
    if breadth and len(d):
        last = len(d) - 1
        if breadth.get("advance_ratio") is not None:
            d.loc[last, "advance_ratio"] = float(breadth["advance_ratio"])
        if breadth.get("main_net_inflow_5d") is not None:
            d.loc[last, "main_net_5d"] = float(breadth["main_net_inflow_5d"])
        if breadth.get("main_net_inflow_20d") is not None:
            d.loc[last, "main_net_10d"] = float(breadth["main_net_inflow_20d"])
    else:
        d["advance_ratio"] = np.nan
        d["main_net_5d"] = np.nan
        d["main_net_10d"] = np.nan
    return d


def _f(v) -> float | None:
    try:
        return None if pd.isna(v) else float(v)
    except (TypeError, ValueError):
        return None


def score_row(row: pd.Series) -> dict:
    """方案 1.7 五维条件打分 + 有效权重归一化。"""
    rs, rs_ma20 = _f(row.get("rs")), _f(row.get("rs_ma20"))
    rs_ma20_prev = _f(row.get("rs_ma20_prev"))
    ex20, ex5 = _f(row.get("excess_20d")), _f(row.get("excess_5d"))
    if rs is None or rs_ma20 is None:
        relative = np.nan
    elif (rs > rs_ma20 and ex20 is not None and ex20 > 0
          and rs_ma20_prev is not None and rs_ma20 > rs_ma20_prev):
        relative = 100.0
    elif rs > rs_ma20 and ex20 is not None and ex20 > 0:
        relative = 75.0
    elif abs(rs - rs_ma20) <= 0.02 * rs_ma20 and ex5 is not None and ex5 > 0:
        relative = 55.0
    elif rs < rs_ma20 and ex20 is not None and ex20 > 0:
        relative = 35.0
    else:
        relative = 15.0

    close, ma5, ma20, ma60 = (_f(row.get(k)) for k in
                              ("close", "ma5", "ma20", "ma60"))
    if ma20 is None or ma60 is None:
        trend = np.nan
    elif close is not None and close > ma20 > ma60 and (ma5 is None or close > ma5):
        trend = 100.0
    elif close is not None and close > ma20 > ma60:
        trend = 75.0
    elif close is not None and close < ma20 < ma60:
        trend = 15.0
    else:
        trend = 45.0

    ar20, pchg = _f(row.get("amount_ratio_20d")), _f(row.get("pct_chg"))
    if ar20 is None:
        volume = np.nan
    elif ar20 >= 1.2 and pchg is not None and pchg > 0:
        volume = 100.0
    elif ar20 >= 1.0:
        volume = 65.0
    elif pchg is not None and pchg < 0 and ar20 > 1.2:
        volume = 15.0
    else:
        volume = 40.0

    adv = _f(row.get("advance_ratio"))
    if adv is None:
        breadth = np.nan
    elif adv >= 0.70:
        breadth = 95.0
    elif adv >= 0.60:
        breadth = 75.0
    elif adv >= 0.45:
        breadth = 55.0
    elif adv >= 0.30:
        breadth = 30.0
    else:
        breadth = 10.0

    m5, m10 = _f(row.get("main_net_5d")), _f(row.get("main_net_10d"))
    if m5 is None:
        capital = np.nan
    elif m5 > 0 and m10 is not None and m10 > 0:
        capital = 90.0
    elif m5 > 0:
        capital = 65.0
    else:
        capital = 20.0

    dims = {"relative_score": relative, "trend_score": trend, "volume_score": volume,
            "breadth_score": breadth, "capital_score": capital}
    total, valid_w = 0.0, 0.0
    for k, w in WEIGHTS.items():
        v = dims[k]
        if v is not None and not pd.isna(v):
            total += float(v) * w
            valid_w += w
    strength = round(total / valid_w, 2) if valid_w > 0 else np.nan
    return {**dims, "strength_score": strength, "data_complete_ratio": round(valid_w, 2)}


def generate_status(row: dict, prev_scores: list[float] | None = None) -> str:
    """方案 3 状态标签；连续确认在有历史得分时启用。"""
    score = row.get("strength_score")
    if score is None or pd.isna(score):
        return "数据不足"
    if (row.get("data_complete_ratio") or 0) < MIN_VALID_WEIGHT:
        return "数据不足"
    close, ma20, ma60 = row.get("close"), row.get("ma20"), row.get("ma60")
    rs, rs_ma20 = row.get("rs"), row.get("rs_ma20")
    adv = row.get("advance_ratio")
    ar5 = row.get("amount_ratio_5d")

    def _ok(a, b, op):
        return a is not None and b is not None and op(a, b)

    strong_cont = (all(s >= 65 for s in prev_scores) if prev_scores and len(prev_scores) >= 3
                   else True)
    if (score >= 80 and strong_cont
            and _ok(close, ma20, lambda a, b: a > b)
            and _ok(ma20, ma60, lambda a, b: a > b)
            and _ok(rs, rs_ma20, lambda a, b: a > b)
            and _ok(adv, 0.55, lambda a, b: a >= b)
            and _ok(ar5, 1.0, lambda a, b: a >= b)):
        return "强势确认"
    if score >= 65:
        return "转强观察"
    if score >= 45:
        return "震荡"
    if score >= 25:
        return "弱势反弹"
    if (_ok(close, ma20, lambda a, b: a < b)
            and _ok(ma20, ma60, lambda a, b: a < b)
            and _ok(rs, rs_ma20, lambda a, b: a < b)
            and _ok(adv, 0.40, lambda a, b: a < b)):
        return "走弱确认"
    return "弱势反弹"


def rs_label(rs, rs_ma20) -> str:
    if rs is None or rs_ma20 is None:
        return "—"
    if rs > rs_ma20:
        return "RS>MA20"
    return "RS<MA20"


def ma_label(close, ma20, ma60) -> str:
    vals = [close, ma20, ma60]
    if any(v is None for v in vals):
        return "—"
    if close > ma20 and ma20 > ma60:
        return "多头排列"
    if close < ma20 and ma20 < ma60:
        return "空头排列"
    if close > ma20:
        return "站上MA20"
    return "MA20下方"

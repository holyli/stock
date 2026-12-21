"""四大指数纯技术观察 · 纯规则计算引擎。

对应《四大指数纯技术观察方案（最终版）》第 3~13、15 章。
全部为纯函数：输入 DataFrame + 配置，输出普通 dict / DataFrame，不取数、不写盘、不用模型打分。
所有突破/跌破/翻色均以收盘确认（方案 1.2）；指数不复权（方案 2.2）。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

# 四指数常量（方案 2.1）；基准用于相对强弱（方案 10.1）
INDICES = [
    {"code": "sh000001", "name": "上证指数", "market": "cn", "benchmark": "sh000001"},
    {"code": "sz399006", "name": "创业板指", "market": "cn", "benchmark": "sh000001"},
    {"code": "hkHSI", "name": "恒生指数", "market": "hk", "benchmark": "hkHSI"},
    {"code": "hkHSTECH", "name": "恒生科技指数", "market": "hk", "benchmark": "hkHSI"},
]

DEFAULTS = {
    "daily_bars": 750,
    "weekly_bars": 520,
    "ma": [5, 20, 60, 120, 250],
    "macd": {"fast": 12, "slow": 26, "signal": 9},
    "boll": {"n": 20, "k": 2.0},
    "atr_period": 14,
    "sar": {"af_start": 0.02, "af_step": 0.02, "af_max": 0.2},
    "swing": {"short": 5, "mid": 12},          # 方案 4.1 短线/中线窗口
    "swing_atr_mult": 1.5,                      # 波段幅度至少 1.5×ATR（方案 4.3）
    "pivot": {"min_segments": 3, "min_bars": 15},  # 方案 5.2
    "key_level_atr_mult": 5.0,                  # 关键位距现价 ≤5×ATR（方案 8.1）
    "key_level_merge_atr": 1.0,                 # 相邻关键点合并阈值（方案 8.2）
    "mid_resonance_atr": 0.5,                   # 与中线锚点(MA60/120/250+中枢沿)共振阈值（方案 8.2）
    "point_cluster_atr": 0.15,                  # 取点密度容差：多来源「相近价」视为重合（方案 8.1-5）
    "env_bullish_ma": 60,                       # 环境分类主均线（方案 11）
}


def load_config(cfg: dict | None = None) -> dict:
    """读取 market_trend 配置段；缺段/缺键用 DEFAULTS 回退。"""
    raw = ((cfg or {}).get("market_trend") or {})
    out = {k: (v.copy() if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    for k, v in raw.items():
        if k in ("ma", "enabled", "daily_bars", "weekly_bars"):
            out[k] = v
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        elif k in out:
            out[k] = v
    return out


# ---------------------------------------------------------------- 数据归一

def normalize(df: pd.DataFrame) -> pd.DataFrame:
    """把行情表归一为含 trade_date/open/high/low/close/volume/amount 的升序表。

    兼容 westock 原始列（date/last/...）与 KlineCache 缓存列（time/close/...）。
    """
    out = df.copy()
    if out.empty:
        for col in ("trade_date", "open", "high", "low", "close", "volume", "amount"):
            if col not in out.columns:
                out[col] = pd.Series(dtype="float64")
        return out
    if "trade_date" not in out.columns:
        if "date" in out.columns:
            out = out.rename(columns={"date": "trade_date"})
        elif "time" in out.columns:
            out = out.rename(columns={"time": "trade_date"})
    if "trade_date" not in out.columns:
        out["trade_date"] = pd.NaT
    if "close" not in out.columns and "last" in out.columns:
        out = out.rename(columns={"last": "close"})
    out["trade_date"] = pd.to_datetime(out["trade_date"], errors="coerce")
    out = out.dropna(subset=["trade_date"]).sort_values("trade_date").reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col not in out.columns:
            out[col] = 0.0
        out[col] = pd.to_numeric(out[col], errors="coerce").fillna(0.0)
    return out


# ---------------------------------------------------------------- 3. 衍生指标

def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def macd(close: pd.Series, cfg: dict) -> pd.DataFrame:
    """MACD(12,26,9)：DIF=EMA12-EMA26，DEA=EMA9(DIF)，柱=2*(DIF-DEA)。"""
    fast, slow, sig = int(cfg["fast"]), int(cfg["slow"]), int(cfg["signal"])
    dif = ema(close, fast) - ema(close, slow)
    dea = ema(dif, sig)
    hist = 2.0 * (dif - dea)
    return pd.DataFrame({"dif": dif, "dea": dea, "hist": hist})


def boll(close: pd.Series, cfg: dict) -> pd.DataFrame:
    n, k = int(cfg["n"]), float(cfg["k"])
    mid = sma(close, n)
    std = close.rolling(n, min_periods=n).std()
    return pd.DataFrame({"mid": mid, "upper": mid + k * std, "lower": mid - k * std,
                         "width": (2 * k * std)})


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder ATR14：TR=max(H-L, |H-Cprev|, |L-Cprev|)，首值均值后平滑。"""
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - prev).abs(),
                    (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def indicators(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """在归一表上追加 MA/MACD/BOLL/ATR/成交额均线列，返回新表。"""
    out = normalize(df).copy()
    close, amount = out["close"], out["amount"]
    for n in cfg["ma"]:
        out[f"ma{n}"] = sma(close, int(n))
    m = macd(close, cfg["macd"])
    out = pd.concat([out, m.add_prefix("macd_")], axis=1)
    b = boll(close, cfg["boll"])
    out = pd.concat([out, b.add_prefix("boll_")], axis=1)
    out["atr"] = atr(out, int(cfg["atr_period"]))
    out["amt_ma5"] = sma(amount, 5)
    out["amt_ma20"] = sma(amount, 20)
    return out


def ma_direction(series: pd.Series, i: int, atr_val: float) -> str:
    """均线方向：当日 vs 前 5 根；变化幅度低于 ATR 记走平（方案 3.1）。"""
    if i < 5 or pd.isna(series.iloc[i]) or pd.isna(series.iloc[i - 5]):
        return "NA"
    delta = float(series.iloc[i] - series.iloc[i - 5])
    thresh = atr_val if (atr_val and not np.isnan(atr_val)) else 0.0
    if abs(delta) <= thresh:
        return "flat"
    return "up" if delta > 0 else "down"


# ---------------------------------------------------------------- 4. 波段高低点

def find_swings(df: pd.DataFrame, window: int, atr_mult: float = 1.5) -> pd.DataFrame:
    """局部极值 + 过滤：相邻间隔≥window、幅度>atr_mult×ATR、形成后留 2 根（方案 4.2/4.3）。

    返回列：kind(high/low)、idx、trade_date、price。
    """
    n = len(df)
    rows = []
    atr_col = df["atr"] if "atr" in df.columns else pd.Series([np.nan] * n)
    for i in range(window, n - 2):  # 形成后至少观察 2 根
        w = df.iloc[i - window:i + window + 1]
        a = atr_col.iloc[i]
        a = float(a) if not pd.isna(a) else 0.0
        if df["high"].iloc[i] >= w["high"].max():
            # 幅度过滤：与前 window 根最低点的差 > atr_mult×ATR
            base = df["low"].iloc[i - window:i].min()
            if a <= 0 or (df["high"].iloc[i] - base) > atr_mult * a:
                rows.append((i, "high", float(df["high"].iloc[i])))
        if df["low"].iloc[i] <= w["low"].min():
            base = df["high"].iloc[i - window:i].max()
            if a <= 0 or (base - df["low"].iloc[i]) > atr_mult * a:
                rows.append((i, "low", float(df["low"].iloc[i])))
    rows.sort(key=lambda r: r[0])
    date_col = "trade_date" if "trade_date" in df.columns else (
        "time" if "time" in df.columns else "date")
    dates = df[date_col] if date_col in df.columns else pd.Series([pd.NaT] * n)
    return pd.DataFrame(
        [{"idx": i, "kind": kind, "price": price,
          "trade_date": dates.iloc[i]} for i, kind, price in rows],
        columns=["idx", "kind", "price", "trade_date"])


def swing_structure(swings: pd.DataFrame, kind: str, last_n: int = 3) -> str:
    """结构方向：比较最近若干个同类摆动点是否持续抬高/降低（方案 4.4）。"""
    pts = swings[swings["kind"] == kind].tail(last_n)
    if len(pts) < 2:
        return "NA"
    vals = pts["price"].tolist()
    if all(vals[j] > vals[j - 1] for j in range(1, len(vals))):
        return "higher"
    if all(vals[j] < vals[j - 1] for j in range(1, len(vals))):
        return "lower"
    return "flat"


# ---------------------------------------------------------------- 5. 中枢

def find_pivot(df: pd.DataFrame, cfg: dict) -> dict | None:
    """简化中枢：取最近至少 3 个连续重叠摆动段，ZG=min(段高)、ZD=max(段低)。

    无重叠或不足 min_segments 个段 → 返回 None（方案 5.1/5.2）。
    """
    swings = find_swings(df, int(cfg["swing"]["mid"]), float(cfg["swing_atr_mult"]))
    mins = int(cfg["pivot"]["min_segments"])
    if len(swings) < mins:
        return None
    # 用最近的摆动点构造段：相邻 high/low 之间为一个段
    recent = swings.tail(mins + 2).reset_index(drop=True)
    best = None
    for start in range(0, max(1, len(recent) - mins + 1)):
        seg = recent.iloc[start:start + mins]
        highs, lows = seg[seg["kind"] == "high"], seg[seg["kind"] == "low"]
        if len(highs) == 0 or len(lows) == 0:
            continue
        zg = float(highs["price"].min())
        zd = float(lows["price"].max())
        span = int(seg["idx"].max() - seg["idx"].min())
        if zg > zd and span >= int(cfg["pivot"]["min_bars"]):
            best = {"zg": zg, "zd": zd, "zz": (zg + zd) / 2.0,
                    "bars": span, "segments": len(seg)}
    return best


def pivot_state(close: float, pivot: dict | None) -> str:
    """中枢状态（方案 5.3）：区间内=震荡，上破=向上离开，下破=向下离开。"""
    if pivot is None:
        return "无中枢"
    if close > pivot["zg"]:
        return "向上离开"
    if close < pivot["zd"]:
        return "向下离开"
    return "中枢震荡"


# ---------------------------------------------------------------- 6. 缺口与成交平台

def find_gaps(df: pd.DataFrame, lookback: int = 250) -> list[dict]:
    """未回补缺口：up_gap=low>prev_high，down_gap=high<prev_low（方案 6.1）。"""
    d = normalize(df).tail(lookback).reset_index(drop=True)
    gaps = []
    for i in range(1, len(d)):
        ph, pl = d["high"].iloc[i - 1], d["low"].iloc[i - 1]
        lo, hi = d["low"].iloc[i], d["high"].iloc[i]
        kind = None
        if lo > ph:
            kind, lower, upper = "up", ph, lo
        elif hi < pl:
            kind, lower, upper = "down", hi, pl
        if kind:
            # 回补判定：之后任一根收盘进入缺口区间
            filled = bool(((d["close"].iloc[i + 1:] >= lower) &
                           (d["close"].iloc[i + 1:] <= upper)).any())
            if not filled:
                gaps.append({"date": str(d["trade_date"].iloc[i])[:10], "kind": kind,
                             "lower": float(lower), "upper": float(upper)})
    return gaps


def volume_profile(df: pd.DataFrame, bins: int = 40, period: int = 750) -> list[dict]:
    """成交活跃区：typical=(H+L+C)/3 分箱按成交量求和取前 5（方案 6.2）。"""
    d = normalize(df).tail(period).copy()
    if d.empty:
        return []
    typical = (d["high"] + d["low"] + d["close"]) / 3.0
    edges = np.linspace(d["low"].min(), d["high"].max(), bins + 1)
    if edges[-1] <= edges[0]:
        return []
    idx = np.clip(np.digitize(typical, edges) - 1, 0, bins - 1)
    tmp = pd.DataFrame({"bin": idx, "vol": d["volume"].values})
    agg = tmp.groupby("bin")["vol"].sum().sort_values(ascending=False).head(5)
    out = []
    for b, vol in agg.items():
        out.append({"lower": float(edges[b]), "upper": float(edges[b + 1]),
                    "volume": float(vol)})
    return out


# ---------------------------------------------------------------- 7/15. 方向判定

def _higher_lows(swings: pd.DataFrame) -> bool:
    return swing_structure(swings, "low") == "higher"


def _lower_highs(swings: pd.DataFrame) -> bool:
    return swing_structure(swings, "high") == "lower"


def direction(df: pd.DataFrame, cfg: dict, weekly: pd.DataFrame | None = None) -> dict:
    """中线方向 + 内部阶段（方案 7.1~7.5、15.1~15.5）。纯规则，不打分。"""
    d = indicators(df, cfg)
    if len(d) < 20:
        return {"mid": "数据不足", "phase": "NA", "ma60_dir": "NA",
                "macd_state": "NA", "ma60_above120": None, "close_above_ma60": None}
    i = len(d) - 1
    row = d.iloc[i]
    close = float(row["close"])
    ma60 = row["ma60"]
    ma120 = row["ma120"]
    atr_v = float(row["atr"]) if not pd.isna(row["atr"]) else 0.0
    ma60_dir = ma_direction(d["ma60"], i, atr_v)
    piv = find_pivot(d, cfg)
    swings = find_swings(d, int(cfg["swing"]["mid"]), float(cfg["swing_atr_mult"]))
    above60 = close > ma60 if not pd.isna(ma60) else None
    above120 = (ma60 > ma120) if (not pd.isna(ma60) and not pd.isna(ma120)) else None
    dif, dea, hist = row["macd_dif"], row["macd_dea"], row["macd_hist"]
    macd_zero = "零轴上" if (not pd.isna(dif) and dif > 0) else (
        "零轴下" if not pd.isna(dif) else "NA")
    vol_up = row["amount"] > row["amt_ma20"] if row["amt_ma20"] else None

    # 中线方向：主要条件（收盘 vs MA60、MA60 vs MA120、MA60 方向、结构、MACD）
    bull_major = sum([bool(above60), bool(above120), ma60_dir == "up",
                      _higher_lows(swings) and swing_structure(swings, "high") == "higher",
                      macd_zero == "零轴上"]) if above60 is not None else 0
    bear_major = sum([bool(not above60), bool(above120 is False), ma60_dir == "down",
                      _lower_highs(swings) and swing_structure(swings, "low") == "lower",
                      macd_zero == "零轴下"]) if above60 is not None else 0

    if bull_major >= 3:
        mid = "中期多头"
    elif bear_major >= 3:
        mid = "中期空头"
    else:
        mid = "震荡"

    # 内部阶段（先把布尔量算清楚，避免三元表达式嵌套歧义）
    hist_prev = d["macd_hist"].iloc[-2] if len(d) > 1 else np.nan
    hist_fading = bool(not pd.isna(hist) and not pd.isna(hist_prev) and
                       ((hist > 0 and hist < hist_prev) or (hist < 0 and hist > hist_prev)))
    ma20_val = row["ma20"]
    above20 = bool(not pd.isna(ma20_val) and close > ma20_val)
    high_struct = swing_structure(swings, "high")
    low_struct = swing_structure(swings, "low")

    if mid == "中期多头":
        broken = bool((piv and close < piv["zd"]) or
                      (not pd.isna(ma60) and close < ma60))
        if broken or ma60_dir == "down":
            phase = "多头破坏"
        elif high_struct == "lower" or hist_fading:
            phase = "多头衰减"
        elif (not above20) or (piv and piv["zd"] < close < piv["zg"]):
            phase = "多头回调"
        else:
            phase = "多头延续"
    elif mid == "中期空头":
        no_new_low = low_struct != "lower"
        if no_new_low and bool(above60) and bool(vol_up):
            phase = "反转候选"
        elif hist_fading:
            phase = "空头衰减"
        elif above20:
            phase = "空头反弹"
        else:
            phase = "空头延续"
    else:
        phase = "中枢震荡" if piv and piv["zd"] <= close <= piv["zg"] else "震荡"

    # 量价（方案 9.1）
    if vol_up is None:
        vp = "NA"
    elif close > d["close"].iloc[-2]:
        vp = "放量上涨" if vol_up else "缩量上涨"
    else:
        vp = "放量下跌" if vol_up else "缩量下跌"

    return {"mid": mid, "phase": phase, "ma60_dir": ma60_dir,
            "macd_state": f"{macd_zero}/{'红柱' if not pd.isna(hist) and hist>0 else '绿柱'}",
            "ma60_above120": above120, "close_above_ma60": above60,
            "pivot_state": pivot_state(close, piv), "vol_price": vp,
            "bull_major": bull_major, "bear_major": bear_major}


# ---------------------------------------------------------------- 9.3 短线条件计数

def short_count(d: pd.DataFrame, breadth: dict | None, cfg: dict) -> dict:
    """S1~S10 固定条件计数（方案 9.3）。宽度不可得项记 N/A，不伪造。"""
    if "atr" not in d.columns:
        d = indicators(d, cfg)
    if len(d) < 20:
        return {"score": None, "env": "数据不足", "flags": {},
                "note": "K线不足", "breadth_flag": "NA"}
    i = len(d) - 1
    r = d.iloc[i]
    prev = d.iloc[i - 1]
    c = float(r["close"])
    a = float(r["atr"]) if not pd.isna(r["atr"]) else 0.0
    ma5d = ma_direction(d["ma5"], i, a)
    ma20d = ma_direction(d["ma20"], i, a)
    up_close = c > float(prev["close"])
    amt = float(r["amount"])
    vol_up_short = amt > (float(r["amt_ma5"]) if r["amt_ma5"] else amt + 1)
    dif, hist = r["macd_dif"], r["macd_hist"]
    hist_prev = d["macd_hist"].iloc[i - 1] if i > 0 else np.nan
    sar_up = bool(r.get("sar_bull", False))

    flags = {
        "S1": bool(not pd.isna(r["ma5"]) and c > r["ma5"] and ma5d == "up"),
        "S2": bool(not pd.isna(r["ma20"]) and c > r["ma20"] and ma20d in ("up", "flat")),
        "S3": bool(up_close and vol_up_short),
        "S4": bool((not pd.isna(hist) and hist > hist_prev) or
                   (not pd.isna(dif) and dif > 0)),
        "S5": bool((not pd.isna(r["boll_mid"]) and c > r["boll_mid"]) or
                   ma20d == "up"),
        "S6": sar_up,                     # SAR 多头（红），引擎侧注入
        "S7": False,                      # 由 swing 注入
    }
    swings = find_swings(d, 3, float(cfg["swing_atr_mult"]))
    flags["S7"] = bool(swing_structure(swings, "high", 3) == "higher" or
                       swing_structure(swings, "low", 3) == "higher")

    # S8/S9 宽度项：无数据记 N/A，不计分
    if breadth and breadth.get("up_ratio") is not None:
        ratio = float(breadth["up_ratio"])
        flags["S8"] = ratio > 0.50
        new_high = breadth.get("new_high")
        new_low = breadth.get("new_low")
        net_limit = breadth.get("limit_net")
        if new_high is not None and new_low is not None and net_limit is not None:
            flags["S9"] = bool(new_high > new_low and net_limit > 0)
        else:
            flags["S9"] = bool(net_limit > 0) if net_limit is not None else None
    else:
        flags["S8"] = None
        flags["S9"] = None

    # S10：收盘站上最近压力区（用 MA20/中枢上沿近似，细节由 key_levels 覆盖）
    piv = find_pivot(d, cfg)
    resist = piv["zg"] if piv else (r["ma20"] if not pd.isna(r["ma20"]) else None)
    flags["S10"] = bool(resist is not None and c >= resist)

    scored = [v for v in flags.values() if v is True]
    na = [k for k, v in flags.items() if v is None]
    score = len(scored)
    if score >= 8:
        env = "短线强势确认"
    elif score >= 5:
        env = "短线偏强或修复"
    elif score >= 3:
        env = "短线震荡、信号分化"
    else:
        env = "短线弱势确认"
    note = ""
    if na:
        note = "宽度项不可得（" + ",".join(na) + "）不计分"
    return {"score": score, "env": env, "flags": flags,
            "note": note, "breadth_flag": "N/A" if na else "OK"}


# ---------------------------------------------------------------- 8. 关键点位

def zone_strength(group: dict, mid_anchors: list[float] | None = None,
                  resonance_atr: float | None = None) -> tuple[str, int]:
    """关键位强度三档（强/中等/一般），纯规则。

    档位由「该组点位是否与中线锚点共振」决定（用户 2026-12-21 定）：
    - 强   = 点位与任一中线锚点(MA60/120/250 + 中枢上下沿)距离 ≤ 共振阈值(默认0.5×ATR)；
    - 中等 = 不共振，但该组自身质量达标(≥2 个不同来源 或 含重要来源)；
    - 一般 = 不共振且组内质量弱(单一普通来源)。

    中线锚点由调用方传入（已换算成价格）；不传时退化为旧口径（按组自身分档），
    保证旧单测 / 老调用仍可用。返回 (档位, 基础质量分) —— 基础分用于选最强组。
    """
    important = {"pivot_zg", "pivot_zd", "gap", "volume_profile",
                 "weekly_high", "weekly_low"}
    sources = set(group.get("sources") or [])
    score = min(max(len(sources), 1), 3)
    if sources & important:
        score += 1
    if group.get("hits", 1) >= 2 or group.get("vol"):
        score += 1

    if mid_anchors:
        point = group.get("point")
        if point is not None:
            thr = float(resonance_atr) if resonance_atr is not None else 0.5
            # 阈值单位是 ATR：由调用方传入时 mid_anchors 已带 ATR 语义，thr 也按价格传入
            if any(abs(float(point) - float(a)) <= thr for a in mid_anchors):
                return "强", score
            # 不共振：质量达标→中等，否则一般
            quality = (len(sources) >= 2) or bool(sources & important)
            return ("中等", score) if quality else ("一般", score)

    level = "强" if score >= 4 else ("中等" if score == 3 else "一般")
    return level, score


def zone_point(group: dict, lower: float, upper: float,
               tolerance: float = 0.0) -> tuple[float, str]:
    """从合并组取代表点位：拟合到「不同来源最密集重合的价位」（用户 2026-12-21 定）。

    做法：以每个候选价为中心，统计容差 tolerance 内出现多少个「不同来源」；
    取重合来源数最多的价位（密度峰值），点位 = 该簇内原始价的均值。
    —— 这样两个渠道精确同价（如摆动低点+中枢下沿都在 3574）就会被选中，
       不会被组内较远的单来源候选（如 3526 缺口下沿）用全体均值拉偏。

    并列时取价更集中（簇内价更少）的一簇。若没有任何两个来源在容差内重合
    （每个价仅 1 个来源），退回全体原始价均值；单来源/无原始价退回区间中值。

    :param tolerance: 密度聚类容差（价格单位，由调用方按 ATR 传入）；默认 0=仅精确同价重合
    :return: (点位, 依据) —— 依据为 "resonance"（多来源密集）或 "mid"
    """
    prices = [float(x) for x in (group.get("prices") or [])]
    raw_sources = list(group.get("sources") or [])
    if not prices:
        return round((lower + upper) / 2, 2), "mid"
    if len(raw_sources) != len(prices):
        raw_sources = [group.get("source", "?")] * len(prices)
    distinct = set(raw_sources)
    if len(distinct) < 2:
        return round((lower + upper) / 2, 2), "mid"

    best = None  # ((来源数, -簇内价数), 簇内价列表)
    for p in prices:
        in_cluster = [(pp, ss) for pp, ss in zip(prices, raw_sources)
                      if abs(pp - p) <= tolerance]
        n_src = len(set(ss for _, ss in in_cluster))
        key = (n_src, -len(in_cluster))
        if best is None or key > best[0]:
            best = (key, [pp for pp, _ in in_cluster])

    if best[0][0] <= 1:  # 无重合：全体均值
        return round(sum(prices) / len(prices), 2), "resonance"
    dense = best[1]       # 最密集簇的均值
    return round(sum(dense) / len(dense), 2), "resonance"


def merge_by_side(cands: list[dict], merge_thr: float, close: float) -> list[dict]:
    """合并相邻候选（价差 < merge_thr），但严格按现价分侧后再合并。

    修复跨现价吞并：若不分组，收盘下方的密集候选会与上方候选因间距<阈值被连成
    一条链，滚动平均把组心逐次抬高到现价上方，整组被判为压力、支撑侧一组不剩
    （恒生指数 2026-12-18 实测：下方 21714/21928 被吞，support=None）。
    分侧后同侧均值必仍在同侧，支撑/压力各自成组。

    :param cands: [{"price":float,"source":str,"hits":int,"vol":bool}, ...]
    :param merge_thr: 合并阈值（价格单位，= key_level_merge_atr × ATR）
    :param close: 现价（分侧基准）
    :return: 合并后的组列表，每组含 sources/hits/vol/price
    """
    def _one_side(items: list[dict]) -> list[dict]:
        out: list[dict] = []
        for cd in sorted(items, key=lambda x: x["price"]):
            if out and abs(cd["price"] - out[-1]["price"]) < merge_thr:
                m = out[-1]
                m["sources"].append(cd["source"])
                m["hits"] += cd["hits"]
                m["vol"] = m["vol"] or cd["vol"]
                m["prices"].append(cd["price"])       # 保留原始价，供共振点位求均值
                m["price"] = (m["price"] + cd["price"]) / 2.0
            else:
                out.append({**cd, "sources": [cd["source"]], "prices": [float(cd["price"])]})
        return out

    below = _one_side([cd for cd in cands if cd["price"] <= close])
    above = _one_side([cd for cd in cands if cd["price"] > close])
    return below + above


def key_levels(df: pd.DataFrame, cfg: dict, weekly: pd.DataFrame | None = None) -> dict:
    """核心压力区/支撑区/结构防守区（方案 8.x）。

    候选来源：摆动高低点、中枢边界、未回补缺口、成交平台、MA20/60、周线高低。
    保留条件：满足≥2 项（重要来源/测试≥2次或角色转换/放量/距现价≤5ATR/多源重合）。
    区间化宽度 ≤1.5×ATR，相邻 <1×ATR 合并。
    """
    d = indicators(df, cfg)
    if d.empty:
        return {"pressure": None, "support": None, "defense": None, "info": "无数据"}
    i = len(d) - 1
    c = float(d["close"].iloc[i])
    a = float(d["atr"].iloc[i]) if not pd.isna(d["atr"].iloc[i]) else 0.0
    atr = a if a > 0 else max(c * 0.01, 1.0)
    piv = find_pivot(d, cfg)
    gaps = find_gaps(d)
    profile = volume_profile(d)
    swings = find_swings(d, int(cfg["swing"]["mid"]), float(cfg["swing_atr_mult"]))
    amt20 = float(d["amt_ma20"].iloc[i]) if not pd.isna(d["amt_ma20"].iloc[i]) else 0.0
    vol_hot = bool(amt20 and d["amount"].iloc[i] > amt20)

    cands: list[dict] = []
    def add(price: float, source: str):
        if price is None or np.isnan(price):
            return
        if abs(float(price) - c) > float(cfg["key_level_atr_mult"]) * atr:
            return
        cands.append({"price": float(price), "source": source,
                      "hits": 1, "vol": vol_hot})

    for _, s in swings.tail(8).iterrows():
        add(s["price"], "swing_high" if s["kind"] == "high" else "swing_low")
    if piv:
        add(piv["zg"], "pivot_zg")
        add(piv["zd"], "pivot_zd")
    for g in gaps:
        add(g["lower"], "gap")
        add(g["upper"], "gap")
    for p in profile:
        add((p["lower"] + p["upper"]) / 2.0, "volume_profile")
    for n in (20, 60):
        col = f"ma{n}"
        if col in d.columns:
            add(float(d[col].iloc[i]), f"ma{n}")
    if weekly is not None and len(weekly) >= 2:
        wd = normalize(weekly)
        add(float(wd["high"].tail(60).max()), "weekly_high")
        add(float(wd["low"].tail(60).min()), "weekly_low")

    # 合并相邻（<1×ATR），按现价分侧杜绝跨现价吞并（详见 merge_by_side 说明）
    merge_thr = float(cfg["key_level_merge_atr"]) * atr
    merged = merge_by_side(cands, merge_thr, c)

    # 质量过滤：≥2 项条件（多源 or (测试≥2/放量) or 重要来源）
    def qualify(cd: dict) -> bool:
        strong = any(s in ("pivot_zg", "pivot_zd", "gap", "volume_profile", "weekly_high",
                           "weekly_low") for s in cd["sources"])
        multi = len(set(cd["sources"])) >= 2
        tested = cd["hits"] >= 2 or cd["vol"]
        return sum([strong, multi, tested]) >= 2

    kept = [cd for cd in merged if qualify(cd)]
    pressures = [cd for cd in kept if cd["price"] > c]
    supports = [cd for cd in kept if cd["price"] <= c]

    # 中线锚点：MA60/120/250 + 中枢上下沿（用户点名的中线级别关口）。
    # 用于判定关键点位是否与中线共振 —— 共振才判「强」。
    mid_anchors: list[float] = []
    for n in (60, 120, 250):
        col = f"ma{n}"
        if col in d.columns and not pd.isna(d[col].iloc[i]):
            mid_anchors.append(float(d[col].iloc[i]))
    if piv:
        mid_anchors += [float(piv["zg"]), float(piv["zd"])]
    resonance_thr = float(cfg["mid_resonance_atr"]) * atr
    cluster_tol = float(cfg["point_cluster_atr"]) * atr  # 取点密度容差（价格单位）

    def to_zone(items: list[dict]) -> dict | None:
        if not items:
            return None
        # 选点规则（用户 2026-12-21 定）：优先取「最强的一组」，不再取离现价最近。
        # 先按基础质量分降序；同分组内再按共振优先、最终按离现价近者优先。
        def _rank(g: dict):
            q = zone_strength(g)[1]
            gp = zone_point(g, g["price"] - atr / 2, g["price"] + atr / 2, cluster_tol)[0]
            reson = any(abs(gp - a) <= resonance_thr for a in mid_anchors)
            return (-q, 0 if reson else 1, abs(g["price"] - c))
        g = sorted(items, key=_rank)[0]

        p = g["price"]
        width = min(1.5 * atr, max(0.5 * atr, atr))
        lower, upper = round(p - width / 2, 2), round(p + width / 2, 2)
        point, basis = zone_point(g, lower, upper, cluster_tol)
        # 把点位写回 group 供 zone_strength 做共振判定
        g = {**g, "point": point}
        strength, score = zone_strength(g, mid_anchors, resonance_thr)
        return {"lower": lower, "upper": upper, "point": point, "basis": basis,
                "strength": strength, "strength_score": score,
                "mid_resonance": any(abs(point - a) <= resonance_thr for a in mid_anchors),
                "sources": g["sources"]}

    pressure = to_zone(pressures)
    support = to_zone(supports)
    # 结构防守区：趋势已形成（多头/空头）时用最近中线低点/中枢下沿
    defense = None
    if piv and abs(float(piv["zd"] - c)) <= float(cfg["key_level_atr_mult"]) * atr:
        defense = {"lower": round(piv["zd"] - 0.25 * atr, 2),
                   "upper": round(piv["zd"] + 0.25 * atr, 2), "sources": ["pivot_zd"]}

    return {"pressure": pressure, "support": support, "defense": defense,
            "info": f"候选{len(cands)}→保留{len(kept)}，ATR={atr:.2f}"}


# ---------------------------------------------------------------- 10/11. 环境与跨市场

def classify_environment(results: list[dict]) -> str:
    """综合环境六档（方案 11）。按多数指数状态归类，不打分。"""
    if not results:
        return "数据不足"
    bullish = sum(1 for r in results if r.get("mid") == "中期多头")
    bearish = sum(1 for r in results if r.get("mid") == "中期空头")
    above = sum(1 for r in results if r.get("close_above_ma60") is True)
    n = len(results)
    if bearish >= 3 and above == 0:
        return "系统性弱势" if all(r.get("vol_price", "").startswith("放量下")
                                for r in results) else "弱势"
    if bearish >= 2:
        return "弱势"
    if bullish >= 3 and above >= 3:
        return "强势"
    if bullish >= 2:
        return "偏强震荡"
    if above <= 1:
        return "偏弱震荡"
    return "震荡"


def relative_strength(series: dict[str, pd.Series], benchmark: str, window: int = 20) -> dict:
    """RS20/RS60 = 指数区间涨跌 − 基准区间涨跌（方案 10.1）。"""
    if benchmark not in series:
        return {}
    base = series[benchmark]
    out = {}
    for code, s in series.items():
        if code == benchmark:
            out[code] = {"rs20": 0.0, "rs60": 0.0}
            continue
        if len(s) <= window or len(base) <= window:
            continue
        r20 = float(s.iloc[-1] / s.iloc[-1 - window] - 1) * 100
        b20 = float(base.iloc[-1] / base.iloc[-1 - window] - 1) * 100
        r60 = (float(s.iloc[-1] / s.iloc[-61] - 1) * 100) if len(s) > 60 else 0.0
        b60 = (float(base.iloc[-1] / base.iloc[-61] - 1) * 100) if len(base) > 60 else 0.0
        out[code] = {"rs20": round(r20 - b20, 2), "rs60": round(r60 - b60, 2)}
    return out


def cross_market(results: list[dict], rs: dict) -> dict:
    """风格、一致性、跨市场结论（方案 10.2/10.3、14.6）。"""
    by = {r["code"]: r for r in results}
    def strong(code: str) -> bool:
        r = by.get(code, {})
        return r.get("mid") == "中期多头" or (rs.get(code, {}).get("rs20", 0) > 0)
    def weak(code: str) -> bool:
        r = by.get(code, {})
        return r.get("mid") == "中期空头" or (rs.get(code, {}).get("rs20", 0) < 0)

    def style(a: str, b: str, a_name: str, b_name: str) -> str:
        if strong(a) and weak(b):
            return f"{a_name}占优"
        if strong(b) and weak(a):
            return f"{b_name}占优"
        if strong(a) and strong(b) or weak(a) and weak(b):
            return "均衡"
        return "背离"

    a_style = style("sz399006", "sh000001", "成长", "权重")
    hk_style = style("hkHSTECH", "hkHSI", "科技", "价值")
    n_bull = sum(1 for r in results if r.get("mid") == "中期多头")
    n_bear = sum(1 for r in results if r.get("mid") == "中期空头")
    if n_bull >= 3:
        consistency = "一致多头"
    elif n_bear >= 3:
        consistency = "一致空头"
    elif n_bull and n_bear:
        consistency = "结构分化"
    else:
        consistency = "震荡"
    return {"a_style": a_style, "hk_style": hk_style,
            "consistency": consistency,
            "cross": "A股强港股弱" if n_bull >= 2 and weak("hkHSI") else (
                "港股强A股弱" if strong("hkHSI") and n_bear >= 1 else "同步或待确认")}


# ---------------------------------------------------------------- 12. 转强/转弱条件（文字）

def switch_conditions(direction_info: dict) -> dict:
    """由当前状态生成转强/转弱观察条件（方案 12），纯文字，不预测。"""
    mid = direction_info.get("mid")
    if mid == "中期多头":
        return {"strong_to": "维持多头延续：高点低点继续抬高、站稳 MA20/BOLL 中轨",
                "weak_to": "跌破最近中线低点/MA60/中枢下沿且反抽不回 → 多头破坏"}
    if mid == "中期空头":
        return {"strong_to": "不再创新低 + 放量突破前高/中枢上沿 + 收盘站上 MA60 + 回踩不破 → 反转候选",
                "weak_to": "延续低点降低、MACD 绿柱放大 → 空头延续"}
    return {"strong_to": "放量突破中枢上沿/箱体上边 + MA60 转上行 + 宽度改善 → 偏强",
            "weak_to": "跌破中枢下沿 + 放量 + MACD 死叉 → 转弱"}

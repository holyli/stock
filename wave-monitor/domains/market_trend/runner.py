"""收盘市场总结编排：取数（带缓存）→ 逐指数计算 → 落盘快照。

只在 18:30 日线轮由 main.py 调用；异常只告警，不影响主扫描。
快照只写 data/market_trend/，不碰运行时账本。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

import pandas as pd

from domains.common.utils import sh_now
from domains.market_trend import engine
from domains.market_trend.source import fetch_indices, fetch_breadth

PROJECT_DIR = Path(__file__).resolve().parents[2]
SNAPSHOT_DIR = PROJECT_DIR / "data" / "market_trend"


def _sar_column(df: pd.DataFrame, cfg: dict) -> pd.Series:
    """给归一表追加 sar_bull 列（收盘在 SAR 上方=多头/红）。SAR 复用 domains/sar 域。"""
    try:
        from domains.sar.api import sar_series, load_sar_config, SarConfig
        scfg = load_sar_config() or SarConfig()
        sdf = sar_series(df.rename(columns={"trade_date": "time"}), "daily", scfg)
        vals = list(sdf["sar"]) if sdf is not None and "sar" in sdf.columns else []
    except Exception:  # noqa: BLE001 - SAR 不可得不阻断
        vals = []
    n = len(df)
    close = df["close"].reset_index(drop=True)
    flag = [False] * n
    if len(vals) == n:
        for i in range(n):
            try:
                flag[i] = bool(float(close.iloc[i]) > float(vals[i]))
            except (TypeError, ValueError):
                flag[i] = False
    return pd.Series(flag, index=df.index)


def build_index_result(code: str, name: str, market: str, benchmark: str,
                       daily: pd.DataFrame | None, weekly: pd.DataFrame | None,
                       breadth: dict, cfg: dict) -> dict:
    """单指数结论：中线方向/阶段/短线计数/关键点位/转强转弱/收盘。"""
    empty = {"code": code, "name": name, "market": market,
             "close": None, "pct_chg": None, "date": None,
             "mid": "数据不足", "phase": "NA", "short_score": None,
             "short_env": "数据不足", "pressure": None, "support": None,
             "defense": None, "pivot": None, "vol_price": "NA",
             "switch": engine.switch_conditions({"mid": "数据不足"})}
    if daily is None or daily.empty:
        return empty
    # 注意：direction/short_count/key_levels 内部会各自调用 indicators()，
    # 因此这里必须传「原始 daily 表 + 附加列」，不能传已 indicators 过的表，
    # 否则 macd_* 等列被重复 concat 成 Series，取标量时报错。
    d = daily.copy() if daily is not None else pd.DataFrame()
    if d.empty or "close" not in d.columns:
        return empty
    # SAR 多头标记（S6）：基于原始表算，indicators 会保留该附加列
    d["sar_bull"] = _sar_column(d, cfg)
    i = len(d) - 1
    close = float(d["close"].iloc[i])
    prev = float(d["close"].iloc[i - 1]) if i > 0 else close
    pct = round((close / prev - 1) * 100, 2) if prev else 0.0
    row_cols = engine.indicators(d, cfg).iloc[-1]

    # 港股无宽度数据 → 传 None，避免出现假的 S8/S9
    idx_breadth = breadth if market == "cn" else None
    direc = engine.direction(d, cfg, weekly)
    short = engine.short_count(d, idx_breadth, cfg)
    levels = engine.key_levels(d, cfg, weekly)
    piv = engine.find_pivot(d, cfg)
    pressure = _with_distance(levels["pressure"], close)
    support = _with_distance(levels["support"], close)

    res = {
        "code": code, "name": name, "market": market, "benchmark": benchmark,
        "date": str(row_cols["trade_date"])[:10],
        "close": round(close, 2), "pct_chg": pct,
        "amount": float(row_cols["amount"]),
        "ma20": _r(row_cols.get("ma20")), "ma60": _r(row_cols.get("ma60")),
        "mid": direc["mid"], "phase": direc["phase"],
        "ma60_dir": direc["ma60_dir"], "macd_state": direc["macd_state"],
        "close_above_ma60": direc["close_above_ma60"],
        "pivot_state": direc["pivot_state"], "vol_price": direc["vol_price"],
        "short_score": short["score"], "short_env": short["env"],
        "short_note": short["note"], "breadth_flag": short["breadth_flag"],
        "pressure": pressure, "support": support,
        "defense": levels["defense"], "pivot": piv,
        "switch": engine.switch_conditions(direc),
    }
    return res


def _r(v) -> float | None:
    try:
        return None if pd.isna(v) else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _with_distance(zone: dict | None, close: float) -> dict | None:
    """给关键位区间补上代表点位与「现价距该点」百分比（纯展示字段）。"""
    if not zone:
        return zone
    out = dict(zone)
    point = out.get("point")
    out["distance_pct"] = (round(abs(point - close) / close * 100, 2)
                           if point is not None and close else None)
    return out


def _slice_to_day(frames: dict[str, pd.DataFrame], trade_date: str | None) -> dict[str, pd.DataFrame]:
    """复跑历史某日时把 K 线截到该日（含），保证末行就是目标交易日。

    正跑（trade_date=None）原样返回；指向未来/缓存无覆盖时返回空表走「数据不足」，
    绝不用最新一根冒充目标日结论。这是「每天的结论必须用当天数据」的核心约束。
    """
    if not trade_date:
        return frames
    out: dict[str, pd.DataFrame] = {}
    for code, df in frames.items():
        if df is None or df.empty or "time" not in df.columns:
            out[code] = df
            continue
        day = pd.to_datetime(df["time"]).dt.strftime("%Y-%m-%d")
        sub = df.loc[day <= trade_date].reset_index(drop=True)
        out[code] = sub  # 可能为空 → build_index_result 走「数据不足」
    return out


def run_daily(cfg: dict, logger: logging.Logger, trade_date: str | None = None) -> dict:
    """18:30 日线轮调用：生成四指数当日收盘市场总结结论并落盘。返回结论 dict。"""
    mcfg = engine.load_config(cfg)
    indices = cfg.get("market_trend", {}).get("indices") or engine.INDICES
    codes = [i["code"] for i in indices]

    daily = fetch_indices(codes, "daily", int(mcfg["daily_bars"]), cfg, logger)
    weekly = fetch_indices(codes, "week", int(mcfg["weekly_bars"]), cfg, logger)
    # 每天的结论只用当天数据：复跑历史日时按 trade_date 截断 K 线与宽度
    daily = _slice_to_day(daily, trade_date)
    weekly = _slice_to_day(weekly, trade_date)
    # 正跑时宽度按 K 线实际截止日落盘（而非墙上时钟），避免数据延迟时日期错配
    save_day = None
    if not trade_date:
        ends = [str(df["time"].iloc[-1])[:10] for df in daily.values()
                if df is not None and not df.empty and "time" in df.columns]
        save_day = max(ends) if ends else None
    breadth = fetch_breadth(cfg, logger, trade_date, save_day=save_day)
    if breadth:
        logger.info("收盘市场总结 A股宽度：上涨 %d / 下跌 %d，上涨占比 %.0f%%",
                    breadth.get("up", 0), breadth.get("down", 0),
                    (breadth.get("up_ratio") or 0) * 100)

    results = []
    for meta in indices:
        try:
            results.append(build_index_result(
                meta["code"], meta.get("name", meta["code"]),
                meta.get("market", "cn"), meta.get("benchmark", meta["code"]),
                daily.get(meta["code"]), weekly.get(meta["code"]), breadth, mcfg))
        except Exception as exc:  # noqa: BLE001 - 单指数失败不影响其余
            logger.warning("收盘市场总结 %s 计算失败：%s", meta["code"], exc)
            results.append({"code": meta["code"], "name": meta.get("name", meta["code"]),
                            "mid": "计算失败", "phase": "NA", "short_score": None,
                            "short_env": "NA", "close": None, "pct_chg": None,
                            "pressure": None, "support": None, "defense": None,
                            "switch": {"strong_to": "NA", "weak_to": "NA"}})

    # 相对强弱（收盘序列）
    close_series = {}
    for meta in indices:
        df = daily.get(meta["code"])
        if df is not None and not df.empty and "close" in df.columns:
            close_series[meta["code"]] = df["close"].reset_index(drop=True)
    rs = engine.relative_strength(close_series, engine.INDICES[0]["code"])
    cross = engine.cross_market(results, rs)
    env = engine.classify_environment(results)
    as_of = max((r.get("date") for r in results if r.get("date")), default=None) or (
        (sh_now()).strftime("%Y-%m-%d"))

    payload = {
        "as_of": as_of,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "environment": env,
        "consistency": cross["consistency"],
        "a_style": cross["a_style"], "hk_style": cross["hk_style"],
        "cross": cross["cross"],
        "breadth": breadth or {"up_ratio": None, "note": "N/A"},
        "indices": results,
        "rs": rs,
        "method": "纯规则；收盘确认；指数不复权；宽度不可得项记 N/A",
    }
    _save(payload, trade_date or as_of)
    env_short = "/".join(f"{r['name']}:{r['mid']}" for r in results)
    logger.info("收盘市场总结：综合环境=%s，一致性=%s，四指数=%s", env, cross["consistency"], env_short)
    return payload


def _json_default(o):
    """numpy / pandas 标量兜底序列化。"""
    import numpy as _np
    if isinstance(o, (_np.bool_,)):
        return bool(o)
    if isinstance(o, (_np.integer,)):
        return int(o)
    if isinstance(o, (_np.floating,)):
        return float(o)
    if isinstance(o, (_np.datetime64,)):
        return str(o)
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return str(o)


def _save(payload: dict, day: str) -> None:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default)
    (SNAPSHOT_DIR / f"{day}.json").write_text(text, encoding="utf-8")
    (SNAPSHOT_DIR / "latest.json").write_text(text, encoding="utf-8")

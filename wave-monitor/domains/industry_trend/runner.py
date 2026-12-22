"""行业强弱每日编排：按交易日取数（本地增量缓存）→ 五维评分 → 按日落盘。

铁律（2026-12-22 用户强调）：股票/板块数据全部本地缓存，避免每次全量取数；
每天结论只用当天数据，历史复跑只读当日行情榜缓存，不使用实时数据冒充。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

from domains.common.utils import sh_now
from domains.industry_trend import engine
from domains.industry_trend.source import fetch_klines, fetch_ranking

PROJECT_DIR = Path(__file__).resolve().parents[2]
SNAPSHOT_DIR = PROJECT_DIR / "data" / "industry_trend"
LATEST = SNAPSHOT_DIR / "latest.json"


def _r(v) -> float | None:
    try:
        return None if pd.isna(v) else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _slice_to_day(frames: dict, day: str | None) -> dict:
    """历史复跑时把每只板块 K 线切到 <= day，末行即目标交易日。"""
    if not day:
        return frames
    ts = pd.Timestamp(day)
    return {c: df[df["time"] <= ts].reset_index(drop=True) for c, df in frames.items()}


def _build_row(name: str, code: str, df: pd.DataFrame, bench: pd.DataFrame | None,
               breadth: dict | None, chain: str = "") -> dict:
    """对单只板块算指标 + 五维分 + 状态。"""
    d = engine.add_indicators(df, bench, breadth)
    if d.empty:
        return {"name": name, "code": code, "chain": chain, "strength_score": None,
                "status": "数据不足", "data_complete_ratio": 0}
    last = d.iloc[-1]
    scores = engine.score_row(last)
    # 用同一评分函数回算近 5 日得分，提供给连续确认（强势确认近 3 日 ≥65）
    hist = [engine.score_row(d.iloc[j])["strength_score"] for j in range(max(0, len(d) - 4), len(d) - 1)]
    hist = [s for s in hist if s is not None and not pd.isna(s)]
    row = {
        "name": name, "code": code, "chain": chain,
        "date": str(pd.Timestamp(last["time"]).date()),
        "close": _r(last.get("close")),
        "pct_chg": _r(last.get("pct_chg")),
        "ret_5d": _r(last.get("ret_5d")),
        "ret_20d": _r(last.get("ret_20d")),
        "excess_5d": _r(last.get("excess_5d")),
        "excess_20d": _r(last.get("excess_20d")),
        "rs": _r(last.get("rs")),
        "rs_ma20": _r(last.get("rs_ma20")),
        "rs_status": engine.rs_label(_r(last.get("rs")), _r(last.get("rs_ma20"))),
        "ma20": _r(last.get("ma20")),
        "ma60": _r(last.get("ma60")),
        "ma_status": engine.ma_label(_r(last.get("close")), _r(last.get("ma20")),
                                     _r(last.get("ma60"))),
        "amount_ratio_5d": _r(last.get("amount_ratio_5d")),
        "amount_ratio_20d": _r(last.get("amount_ratio_20d")),
        "advance_ratio": _r(last.get("advance_ratio")),
        "main_net_5d": _r(last.get("main_net_5d")),
        "main_net_10d": _r(last.get("main_net_10d")),
        "breakout_20d": bool(last.get("breakout_20d")),
        **{k: _r(v) for k, v in scores.items()},
    }
    row["status"] = engine.generate_status(row, hist)
    return row


def _save(day: str, payload: dict, is_replay: bool) -> None:
    try:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        (SNAPSHOT_DIR / f"{day}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        # 历史复跑只写日期快照，不覆盖 latest（指向最新正式快照）
        if not is_replay:
            LATEST.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except OSError as exc:  # pragma: no cover
        logging.getLogger(__name__).warning("行业强弱：快照落盘失败：%s", exc)


def run_daily(cfg: dict, logger: logging.Logger, trade_date: str | None = None) -> dict:
    """18:30 日线轮调用：生成当日六大主题 + 最强行业 Top6 快照。"""
    mcfg = engine.load_config(cfg)
    benchmark = mcfg["benchmark"]
    themes = mcfg["themes"]

    # 1) 先以基准+主题 K 线确定实际截止日（本地增量缓存，命中 0 请求）
    theme_codes = [t["code"] for t in themes]
    frames = fetch_klines(sorted(set([benchmark] + theme_codes)),
                          mcfg["daily_bars"], cfg, logger)
    ends = [str(pd.Timestamp(df["time"].max()).date()) for df in frames.values()
            if df is not None and not df.empty]
    as_of = trade_date or (max(ends) if ends else sh_now().strftime("%Y-%m-%d"))

    # 板块榜按 K 线实际截止日落盘/复用（历史复跑只读当日缓存，0 请求）
    ranking = fetch_ranking(cfg, logger, trade_date, save_day=as_of)
    ind_rank = ranking.get("industry", {})
    con_rank = ranking.get("concept", {})
    industry_codes = list(ind_rank.keys())

    # 2) 补齐全部行业日 K（已缓存部分 0 请求）
    all_codes = sorted(set([benchmark] + theme_codes + industry_codes))
    frames = fetch_klines(all_codes, mcfg["daily_bars"], cfg, logger)
    frames = _slice_to_day(frames, trade_date)

    bench = frames.get(benchmark)
    rank_all = {**ind_rank, **con_rank}

    # 2) 六大主题
    theme_rows = []
    for t in themes:
        df = frames.get(t["code"])
        if df is None or df.empty:
            continue
        theme_rows.append(_build_row(t["name"], t["code"], df, bench,
                                     rank_all.get(t["code"]), t.get("chain", "")))

    # 3) 申万行业全量评分 → 按强弱分降序取 Top6
    ind_rows = []
    for code in industry_codes:
        df = frames.get(code)
        if df is None or df.empty:
            continue
        r = _build_row(ind_rank[code].get("name", code), code, df, bench, ind_rank.get(code))
        if r.get("strength_score") is not None:
            ind_rows.append(r)
    ind_rows.sort(key=lambda x: -x["strength_score"])
    top = ind_rows[:mcfg["top_industries"]]
    for i, r in enumerate(top, 1):
        r["rank"] = i

    payload = {
        "as_of": as_of,
        "trade_date": trade_date or as_of,
        "benchmark": benchmark,
        "themes": theme_rows,
        "top_industries": top,
        "industry_count": len(ind_rows),
        "ranking_date": trade_date or as_of if (ind_rank or con_rank) else None,
    }
    _save(as_of, payload, is_replay=bool(trade_date))
    logger.info("行业强弱：%s 主题 %d 行 / 行业 %d 选 %d 行（缓存取数，不重复全量）",
                as_of, len(theme_rows), len(ind_rows), len(top))
    return payload

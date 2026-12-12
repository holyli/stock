#!/usr/bin/env python3
"""MA7 卖出模式评测：下穿即卖（旧）vs 确认一根（新）。

目的
----
全历史评测两种 MA7 卖出模式的差异：
  模式 immediate  下穿当根即卖（cross_down 当根 close 作为卖出价）
  模式 confirm    下穿后次根 close < MA7 才确认卖出；次根收复则信号取消

同根优先级（与 sell_rules.py 最新一致）：
  R4 回撤 > R2 止损 > R3 时间退出 > MA7 退出

同一批买点，只切换 MA7 模式，其余规则完全一致，是干净的单变量对照。

输出指标：
  - 胜率、平均每笔收益、大赢家数、平均持有 K 线数
  - 退出原因分布（R4/R2/R3/MA7 各占多少笔）
  - 逐标的差异明细

用法
----
    .venv/bin/python tools/wave_ma7_eval.py
    .venv/bin/python tools/wave_ma7_eval.py --codes 688017,002460
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import yaml  # noqa: E402

from domains.signals.api import   compute_indicators  # noqa: E402
from domains.data_feed.api import   KlineCache  # noqa: E402
from domains.common.api import   PROJECT_DIR, load_config  # noqa: E402


# ---------------------------------------------------------------- 平仓模拟

def simulate_exit_v2(cl, lo, hi, i, n, *, stop_pct, trail_pct,
                     time_bars, time_min_profit, cap, ma7_exit_k):
    """逐根模拟一个买点的平仓（完整优先级链）。

    优先级：R4回撤 > R2止损 > R3时间退出 > MA7退出（最低）> 上限。
    ma7_exit_k 由调用方预先算好（None 表示无 MA7 卖点）。
    """
    entry = float(cl[i])
    stop_px = entry * (1 - stop_pct / 100)
    peak = entry
    k_end = min(i + cap, n - 1)

    for k in range(i + 1, k_end + 1):
        if hi[k] > peak:
            peak = hi[k]

        # R4 回撤
        trail_line = peak * (1 - trail_pct / 100)
        if cl[k] <= trail_line:
            return (float(cl[k]) / entry - 1) * 100, k - i, "R4回撤"

        # R2 止损
        if lo[k] <= stop_px:
            return (stop_px / entry - 1) * 100, k - i, "R2止损"

        # R3 时间退出
        if (k - i) >= time_bars and (cl[k] / entry - 1) * 100 < time_min_profit:
            return (float(cl[k]) / entry - 1) * 100, k - i, "R3时间退出"

        # MA7 退出（最低优先级，前面都没命中才走这里）
        if ma7_exit_k is not None and k == ma7_exit_k:
            return (float(cl[k]) / entry - 1) * 100, k - i, "MA7退出"

        # 上限
        if k == k_end:
            return (float(cl[k]) / entry - 1) * 100, k - i, \
                "上限" if k == i + cap else "数据末端"

    return 0.0, 0, "none"


def find_ma7_exit_k(cd_arr, ma7_arr, cl, i, n, ma7_mode):
    """找买点之后的 MA7 退出下标（immediate 或 confirm）。"""
    if ma7_mode == "immediate":
        for k in range(i + 1, n):
            if cd_arr[k]:
                return k
        return None

    elif ma7_mode == "confirm":
        k = i + 1
        while k < n - 1:
            if cd_arr[k]:
                # 检查 k+1
                next_k = k + 1
                if next_k < n:
                    ma7_next = ma7_arr[next_k]
                    if pd.notna(ma7_next) and cl[next_k] < ma7_next:
                        return next_k
                    else:
                        # 次根收复，信号取消，继续找下一个 cross_down
                        k = next_k + 1
                        continue
                else:
                    return None
            k += 1
        return None

    return None


# ---------------------------------------------------------------- 数据收集

def collect_and_eval(cfg: dict, codes: list[str] | None = None,
                     data_dir: str | None = None,
                     period_filter: str | None = None,
                     start: str | None = None, end: str | None = None) -> pd.DataFrame:
    """对每个买点用两种 MA7 模式跑模拟，返回长格式结果表。

    data_dir: 深度历史目录。指定时 daily 从该目录读长历史（m60 仍用日常缓存）。
    period_filter: 只跑该周期（m60/daily），None=两个都跑。
    start/end: 只取买点时间在此窗口内（YYYY-MM-DD），None=不限。
    """
    ind = cfg.get("buy_filter") or cfg.get("indicator") or {}
    risk = (cfg.get("sell_rules") or ((cfg.get("trade") or {}).get("risk") or {}))
    stop_pct = float(risk.get("stop_loss_pct", 6.0))
    trail_pct = float(risk.get("trail_drawdown_pct", 8.0))
    time_min_profit = float(risk.get("time_exit_min_profit_pct", 3.0))

    def bars_per_day(p):
        return 4 if p == "m60" else 1

    cache = KlineCache()
    deep = KlineCache(root=Path(data_dir)) if data_dir else None
    if codes is None:
        codes = [str(s["code"]) for s in (cfg.get("symbols") or [])
                 if isinstance(s, dict) and s.get("code")]

    rows: list[dict] = []
    periods = (period_filter,) if period_filter else ("m60", "daily")
    for period in periods:
        time_bars = int(risk.get("time_exit_days", 5)) * bars_per_day(period)
        cap = time_bars * 4
        c2 = dict(
            rho=float((ind.get("rho_by_period") or {}).get(period, ind.get("rho", 1.0))),
            rho_sell=float((ind.get("rho_sell_by_period") or {}).get(
                period, ind.get("rho", 1.0))),
            turnover_threshold=float((ind.get("hold_rule") or {}).get(
                "turnover_threshold_60m" if period == "m60" else "turnover_threshold_daily",
                1.0 if period == "m60" else 0.5)),
            require_bullish=bool((ind.get("hold_rule") or {}).get(
                "require_bullish_candle", True)),
            signal_mode=str((ind.get("signal_mode_by_period") or {}).get(
                period, ind.get("signal_mode", "ma7"))),
            ma7_lead_pct=float(ind.get("ma7_lead_pct", 0.0)) / 100.0,
            turnover_rel_min=float(ind.get("turnover_rel_min", 0.0)),
            signal_shift=int(ind.get("signal_shift", 0) or 0),
            skip_buy_after_sell=bool(ind.get("skip_buy_after_sell", False)),
            kdj_d_max=float(ind.get("kdj_d_max", 0.0) or 0.0),
            buy_close_pos_min=float(ind.get("buy_close_pos_min", 0.0) or 0.0),
            ma7_max_dev_pct=float(ind.get("ma7_max_dev_pct", 0.0) or 0.0),
            sell_turnover_rel_min=float(ind.get("sell_turnover_rel_min", 0.0) or 0.0),
        )

        for code in codes:
            df = None
            if deep is not None and period == "daily":
                df = deep.load(code, period)
            if df is None or len(df) < 40:
                df = cache.load(code, period)
            if df is None or len(df) < 40:
                continue
            res = compute_indicators(df, **c2)
            cl = df["close"].values.astype(float)
            lo = df["low"].values.astype(float) if "low" in df else cl
            hi = df["high"].values.astype(float) if "high" in df else cl
            ma7_arr = res["ma7"].values.astype(float)
            cd_arr = res["cross_down"].fillna(False).values.astype(bool)
            buy_arr = res["buy"].fillna(False).values.astype(bool)
            buys = np.where(buy_arr)[0]
            n = len(df)

            for i in buys:
                if i < 30 or i >= n - 3:
                    continue

                # 时间窗口过滤（按买点时间）
                if start or end:
                    buy_time = str(df["time"].iloc[i])[:10]
                    if start and buy_time < start:
                        continue
                    if end and buy_time > end:
                        continue

                # 两种 MA7 模式
                for ma7_mode in ("immediate", "confirm"):
                    ma7_exit_k = find_ma7_exit_k(
                        cd_arr, ma7_arr, cl, i, n, ma7_mode)
                    ret, hold, why = simulate_exit_v2(
                        cl, lo, hi, i, n,
                        stop_pct=stop_pct, trail_pct=trail_pct,
                        time_bars=time_bars, time_min_profit=time_min_profit,
                        cap=cap, ma7_exit_k=ma7_exit_k)
                    rows.append({
                        "code": code, "period": period, "buy_i": i,
                        "ma7_mode": ma7_mode,
                        "ret": ret, "hold": hold, "why": why,
                    })

    return pd.DataFrame(rows)


# ---------------------------------------------------------------- 汇总对比

def summarize(df: pd.DataFrame) -> dict:
    """按模式汇总对比指标。"""
    out = {}
    for mode in ("immediate", "confirm"):
        s = df[df["ma7_mode"] == mode].copy()
        n = len(s)
        if n == 0:
            continue
        wins = (s["ret"] > 0).sum()
        big = (s["ret"] > 10).sum()
        avg = s["ret"].mean()
        out[mode] = {
            "n": n,
            "win_rate": wins / n * 100,
            "avg_ret": avg,
            "big_winners": big,
            "avg_hold": s["hold"].mean(),
            "exit_dist": s["why"].value_counts().to_dict(),
        }
    return out


def print_summary(summary: dict):
    """打印对比表。"""
    labels = {
        "n": "买点数",
        "win_rate": "胜率%",
        "avg_ret": "平均每笔收益%",
        "big_winners": "大赢家数(>10%)",
        "avg_hold": "平均持有K线数",
    }
    print("\n" + "=" * 60)
    print("MA7 卖出模式全历史评测")
    print("=" * 60)

    print(f"\n{'指标':<20} {'下穿即卖':>15} {'确认一根':>15} {'差异':>10}")
    print("-" * 60)

    # 简单指标
    for key, label in labels.items():
        a = summary.get("immediate", {}).get(key, 0)
        b = summary.get("confirm", {}).get(key, 0)
        diff = b - a
        if isinstance(a, float) and "ret" in key or "rate" in key or "hold" in key:
            print(f"{label:<20} {a:>15.2f} {b:>15.2f} {diff:>+10.2f}")
        else:
            print(f"{label:<20} {a:>15} {b:>15} {diff:>+10}")

    # 退出原因分布
    print("\n退出原因分布：")
    print(f"{'原因':<15} {'下穿即卖':>12} {'确认一根':>12} {'差异':>8}")
    print("-" * 50)
    a_dist = summary.get("immediate", {}).get("exit_dist", {})
    b_dist = summary.get("confirm", {}).get("exit_dist", {})
    reasons = ["R4回撤", "R2止损", "R3时间退出", "MA7退出", "上限", "数据末端"]
    for reason in reasons:
        a_cnt = a_dist.get(reason, 0)
        b_cnt = b_dist.get(reason, 0)
        diff = b_cnt - a_cnt
        if a_cnt > 0 or b_cnt > 0:
            print(f"{reason:<15} {a_cnt:>12} {b_cnt:>12} {diff:>+8}")


def print_by_symbol(df: pd.DataFrame, top_n: int = 10):
    """按标的拆解，找差异最大的标的。"""
    print(f"\n{'=' * 60}")
    print(f"逐标的差异明细（按收益差异降序，前 {top_n}）")
    print("=" * 60)

    # 按标的和模式聚合
    pivot = df.pivot_table(
        index=["code", "period"], columns="ma7_mode",
        values="ret", aggfunc="mean").reset_index()
    if "immediate" not in pivot.columns or "confirm" not in pivot.columns:
        print("数据不足，跳过")
        return
    pivot["差异"] = pivot["confirm"] - pivot["immediate"]
    pivot = pivot.sort_values("差异", key=abs, ascending=False)

    print(f"\n{'代码':<8} {'周期':<6} {'下穿即卖':>10} {'确认一根':>10} {'差异':>10}")
    print("-" * 50)
    for _, row in pivot.head(top_n).iterrows():
        print(f"{row['code']:<8} {row['period']:<6} "
              f"{row['immediate']:>10.2f} {row['confirm']:>10.2f} "
              f"{row['差异']:>+10.2f}")


# ---------------------------------------------------------------- 主函数

def main() -> int:
    ap = argparse.ArgumentParser(description="MA7 卖出模式全历史评测")
    ap.add_argument("--codes", default=None, help="只测指定标的（逗号分隔），默认全池")
    ap.add_argument("--config", default=str(PROJECT_DIR / "config.yaml"))
    ap.add_argument("--data-dir", default=str(PROJECT_DIR / "data" / "deep_history"),
                    help="深度历史目录（可选）")
    ap.add_argument("--period", default=None, choices=["m60", "daily"],
                    help="只跑该周期，默认两个都跑")
    ap.add_argument("--start", default=None, help="买点起始时间 YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="买点结束时间 YYYY-MM-DD")
    args = ap.parse_args()

    cfg = load_config(args.config)
    codes = args.codes.split(",") if args.codes else None

    print("开始评测...")
    data_dir = args.data_dir if Path(args.data_dir).exists() else None
    if data_dir:
        print(f"使用深度历史：{data_dir}")
    df = collect_and_eval(cfg, codes, data_dir=data_dir,
                          period_filter=args.period,
                          start=args.start, end=args.end)

    if df.empty:
        print("无数据")
        return 1

    # 基本统计
    print(f"\n共 {len(df) // 2} 个买点，两种模式各 {len(df) // 2} 笔")
    print(f"数据范围：{sorted(df['period'].unique())}")

    summary = summarize(df)
    print_summary(summary)

    print_by_symbol(df)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

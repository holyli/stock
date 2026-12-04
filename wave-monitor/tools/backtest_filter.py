#!/usr/bin/env python3
"""过滤器回测：对某个维度做阈值扫描，输出「保留组 vs 砍掉组」的胜率对比。

为什么要有这个脚本：每次给买点加/调过滤条件时，都要重写一遍
「取缓存 → 算买点 → 算特征 → 分桶 → 统计胜率」的代码，写一次六七十行，
还容易在索引/切片上出错。这里把维度抽成注册表，加新维度只需在 DIMS 里
补一条 getter。

用法：
    # 看有哪些维度
    python tools/backtest_filter.py --list

    # 单阈值：评估「偏离 MA7 > 2% 就剔除」
    python tools/backtest_filter.py --dim ma7_dev --at 2.0

    # 阈值扫描
    python tools/backtest_filter.py --dim macd_shrink --range 0.10,0.40,0.05

    # 关掉现有过滤看原始信号
    python tools/backtest_filter.py --dim kdj_d --at 36 --no-base-filter

口径说明：
    - 基础买点默认用 config.yaml 的现有过滤（kdj_d_max / macd_green_shrink / ...）
    - 前向收益默认看后 5 根（--fwd 可调），数据不足的样本直接排除
    - higher_is_bad=True 表示「值越大越该剔除」，即保留 value <= 阈值
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import yaml  # noqa: E402

from indicator import compute_indicators, kdj_series, macd_hist_series  # noqa: E402
from kline_cache import KlineCache  # noqa: E402

PROJECT_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- 维度注册表
def _ma7_dev(df: pd.DataFrame) -> pd.Series:
    ma7 = df["close"].rolling(7, min_periods=7).mean()
    return (df["close"] - ma7) / ma7 * 100


def _close_pos(df: pd.DataFrame) -> pd.Series:
    rng = (df["high"] - df["low"]).replace(0, np.nan)
    return (df["close"] - df["low"]) / rng


def _macd_shrink(df: pd.DataFrame, lookback: int = 9) -> pd.Series:
    hist = macd_hist_series(df)
    abs_h = hist.abs()
    green = hist < 0
    gmax = abs_h.where(green).rolling(lookback, min_periods=1).max()
    return (abs_h / gmax).where(gmax > 0)


def _turnover_rel(df: pd.DataFrame) -> pd.Series:
    med = df["turnover"].rolling(20, min_periods=5).median().shift(1)
    return df["turnover"] / med.replace(0, np.nan)


DIMS = {
    "kdj_d": dict(label="KDJ 的 D 值", fn=lambda df: kdj_series(df)[1],
                  higher_is_bad=True, unit=""),
    "kdj_j": dict(label="KDJ 的 J 值", fn=lambda df: kdj_series(df)[2],
                  higher_is_bad=True, unit=""),
    "ma7_dev": dict(label="偏离 MA7 (%)", fn=_ma7_dev,
                    higher_is_bad=True, unit="%"),
    "macd_shrink": dict(label="MACD 绿柱收缩比", fn=_macd_shrink,
                        higher_is_bad=True, unit=""),
    "close_pos": dict(label="收盘位置 (0~1)", fn=_close_pos,
                      higher_is_bad=False, unit=""),
    "turnover_rel": dict(label="量能倍数", fn=_turnover_rel,
                         higher_is_bad=False, unit="x"),
}


# ---------------------------------------------------------------- 取样本
def load_samples(periods: list[str], base_cfg: dict, fwd: int,
                 use_base_filter: bool) -> tuple[pd.DataFrame, int]:
    cache = KlineCache()
    kw = dict(
        rho=float(base_cfg.get("rho", 1.0)),
        rho_sell=float(base_cfg.get("rho_sell", 1.0)),
        signal_mode="ma7",
        ma7_lead_pct=float(base_cfg.get("ma7_lead_pct", 0.0)),
        turnover_rel_min=float(base_cfg.get("turnover_rel_min", 1.0)),
        signal_shift=int(base_cfg.get("signal_shift", 0)),
        skip_buy_after_sell=bool(base_cfg.get("skip_buy_after_sell", True)),
        kdj_d_max=float(base_cfg.get("kdj_d_max", 0.0)) if use_base_filter else 0.0,
        ma7_max_dev_pct=float(base_cfg.get("ma7_max_dev_pct", 0.0)) if use_base_filter else 0.0,
        macd_green_shrink=float(base_cfg.get("macd_green_shrink", 0.0)) if use_base_filter else 0.0,
    )

    rows = []
    files = []
    for p in sorted(cache.root.glob("*_daily.csv")) + sorted(cache.root.glob("*_m60.csv")):
        period = "daily" if p.stem.endswith("_daily") else "m60"
        if period not in periods:
            continue
        files.append(p)

    for p in files:
        period = "daily" if p.stem.endswith("_daily") else "m60"
        code = p.stem.rsplit("_", 1)[0]
        df = cache.load(code, period)
        if df is None or len(df) < 40:
            continue
        out = compute_indicators(df, **kw)
        c = df["close"].values
        n = len(df)
        idx = np.where(out["buy"].fillna(False).values)[0]
        for i in idx:
            if i < 30 or n - 1 - i < fwd:
                continue
            rows.append({"code": code, "period": period, "i": i,
                         "fwd": (c[i + fwd] / c[i] - 1) * 100,
                         "_df": (code, period)})   # 占位，特征另行按序列算
    return pd.DataFrame(rows), len(files)


def attach_feature(samples: pd.DataFrame, dim: str) -> pd.DataFrame:
    """按序列批量算特征，再按索引回填。"""
    cache = KlineCache()
    fn = DIMS[dim]["fn"]
    cache_by = {}
    vals = []
    for _, r in samples.iterrows():
        key = r["_df"]
        if key not in cache_by:
            df = cache.load(key[0], key[1])
            cache_by[key] = fn(df).reset_index(drop=True)
        vals.append(float(cache_by[key].iloc[int(r["i"])]))
    out = samples.copy()
    out["value"] = vals
    return out.drop(columns=["_df", "i"])


# ---------------------------------------------------------------- 统计
def summarize(samples: pd.DataFrame, th: float, higher_is_bad: bool) -> dict:
    if higher_is_bad:
        keep = samples[samples["value"] <= th]
        cut = samples[samples["value"] > th]
    else:
        keep = samples[samples["value"] >= th]
        cut = samples[samples["value"] < th]
    f = lambda s: (len(s), s["fwd"].mean() if len(s) else float("nan"),
                   100 * (s["fwd"] > 0).mean() if len(s) else float("nan"))
    return {"keep": f(keep), "cut": f(cut)}


def fmt_row(label: str, n_keep, ret_keep, win_keep, n_cut, ret_cut, win_cut) -> str:
    return ("%-10s %6d %+11.2f%% %8.0f%% %7d %+11.2f%% %8.0f%%"
            % (label, n_keep, ret_keep, win_keep, n_cut, ret_cut, win_cut))


def main() -> int:
    ap = argparse.ArgumentParser(description="过滤器回测：阈值扫描")
    ap.add_argument("--dim", help="维度名，见 --list")
    ap.add_argument("--list", action="store_true", help="列出可用维度")
    ap.add_argument("--at", type=float, help="单阈值评估")
    ap.add_argument("--range", help="扫描区间，格式 start,end,step")
    ap.add_argument("--period", default="both", choices=["both", "daily", "m60"])
    ap.add_argument("--fwd", type=int, default=5, help="前向根数，默认 5")
    ap.add_argument("--no-base-filter", action="store_true",
                    help="忽略 config 现有过滤，回测原始买点")
    ap.add_argument("--config", default=str(PROJECT_DIR / "config.yaml"))
    args = ap.parse_args()

    if args.list or not args.dim:
        print("可用维度：")
        for k, v in DIMS.items():
            print(f"  {k:<14}{v['label']}  （{'越小越好' if v['higher_is_bad'] else '越大越好'}）")
        return 0

    if args.dim not in DIMS:
        print(f"未知维度 {args.dim}，用 --list 查看", file=sys.stderr)
        return 2

    cfg = yaml.safe_load(open(args.config, encoding="utf-8")) or {}
    ind = cfg.get("indicator") or {}
    periods = ["daily", "m60"] if args.period == "both" else [args.period]

    # 正在评估的维度必须从基础配置里摘掉，否则就是在「已被它过滤过的样本」上
    # 再扫一遍，结论会完全失真（第一次跑就踩了这个坑）
    EXCLUDE = {"macd_shrink": "macd_green_shrink",
               "ma7_dev": "ma7_max_dev_pct",
               "kdj_d": "kdj_d_max"}
    if not args.no_base_filter:
        drop_key = EXCLUDE.get(args.dim)
        if drop_key and float(ind.get(drop_key, 0) or 0) > 0:
            ind = {**ind, drop_key: 0.0}
            print(f"（已自动关闭基础配置里的 {drop_key}，避免自我过滤）\n")

    base_desc = ("原始买点（不过滤）" if args.no_base_filter else
                 f"kdj_d_max={ind.get('kdj_d_max', 0)} "
                 f"ma7_max_dev_pct={ind.get('ma7_max_dev_pct', 0)} "
                 f"macd_green_shrink={ind.get('macd_green_shrink', 0)}")

    samples, n_files = load_samples(periods, ind, args.fwd, not args.no_base_filter)
    if samples.empty:
        print("没有可统计的买点样本")
        return 1
    samples = attach_feature(samples, args.dim)
    samples = samples.dropna(subset=["value"])

    meta = DIMS[args.dim]
    n, ret, win = len(samples), samples["fwd"].mean(), 100 * (samples["fwd"] > 0).mean()
    print(f"维度：{meta['label']}   基础：{base_desc}")
    print(f"序列：{n_files} 条   样本：{n} 个（要求后 {args.fwd} 根数据完整）")
    print(f"基线：后{args.fwd}根 {ret:+.2f}%   胜率 {win:.0f}%\n")

    if args.at is not None:
        ths = [args.at]
    elif args.range:
        try:
            lo, hi, step = (float(x) for x in args.range.split(","))
        except ValueError:
            print("--range 格式应为 start,end,step", file=sys.stderr)
            return 2
        ths = [round(lo + i * step, 4) for i in range(int((hi - lo) / step) + 1)]
    else:
        print("需要 --at 或 --range（或 --list 查看维度）", file=sys.stderr)
        return 2

    print("%-10s %6s %12s %9s %7s %12s %9s"
          % ("阈值", "保留", "保留后X根", "保留胜率", "砍掉", "砍掉后X根", "砍掉胜率"))
    print("-" * 74)
    best = None
    for th in ths:
        s = summarize(samples, th, meta["higher_is_bad"])
        (nk, rk, wk), (nc, rc, wc) = s["keep"], s["cut"]
        if nk < 5:
            print("%-10s %6d   （保留样本不足，跳过）" % (f"{th:.2f}", nk))
            continue
        print(fmt_row(f"{th:.2f}", nk, rk, wk, nc, rc, wc))
        if best is None or wk > best[1]:
            best = (th, wk, nk, rk)

    if best:
        print("-" * 74)
        print(f"胜率最优：{best[0]:.2f}（保留 {best[2]} 个，胜率 {best[1]:.0f}%，"
              f"后{args.fwd}根 {best[3]:+.2f}%）")
        if best[2] < 15:
            print(f"⚠ 保留样本仅 {best[2]} 个，统计意义弱，建议只作为参考")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

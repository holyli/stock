"""指数日线/周线取数 + 本地增量缓存。

用户要求（2026-12-20）：日线/周线必须本地缓存，不每天重复拉全量。
设计：
- 缓存路径 data/market_trend/cache/<code>_<period>.csv（本域自有，与个股 kline_cache 隔离）。
- 命中「已覆盖最新收线」→ 0 请求；否则只拉「缓存最后日期 - LOOKBACK」到今天的增量。
- 日线：盘中写入的当日 K 不算收盘，收盘后 mtime 早于收盘时点则重取一次（当日唯一一次）。
- 周线：只按是否覆盖最新周线判断，周中始终缓存命中，新周收线后拉一次。
- 指数一律不复权（--fq nofq），方案 2.2。
- A股/港股分批（<=10 码、不混批），限频/失败用缓存兜底，不写运行时账本。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from domains.common.utils import DAILY_CLOSE, sh_now

PROJECT_DIR = Path(__file__).resolve().parents[2]
CACHE_DIR = PROJECT_DIR / "data" / "market_trend" / "cache"
BREADTH_DIR = PROJECT_DIR / "data" / "market_trend" / "breadth"
WESTOCK = os.path.expanduser("~/.local/bin/westock")

LOOKBACK_DAYS = {"daily": 12, "week": 60}     # 增量回看，覆盖缺口与回调
DAILY_CLOSE_CN = DAILY_CLOSE.get("cn", "15:00")
DAILY_CLOSE_HK = DAILY_CLOSE.get("hk", "16:00")


class IndexCache:
    """指数 K 线 CSV 缓存（同构 KlineCache，支持 week、不复权）。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else CACHE_DIR
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, code: str, period: str) -> Path:
        return self.root / f"{code}_{period}.csv"

    def load(self, code: str, period: str) -> pd.DataFrame | None:
        p = self._path(code, period)
        if not p.exists():
            return None
        try:
            df = pd.read_csv(p)
        except (OSError, ValueError):
            return None
        if df.empty or "time" not in df.columns:
            return None
        df["time"] = pd.to_datetime(df["time"], errors="coerce")
        df = df.dropna(subset=["time"]).sort_values("time").reset_index(drop=True)
        return df if len(df) > 0 else None

    def last_date(self, code: str, period: str) -> date | None:
        df = self.load(code, period)
        return df["time"].max().date() if df is not None else None

    def is_fresh(self, code: str, period: str, now: datetime | None = None) -> bool:
        """缓存是否已覆盖「本应已收线的最后一根」。

        - daily：覆盖当日收盘（收盘后写入 mtime >= 收盘时点）才算 fresh；
          盘中或昨日缓存会触发当日收盘后的一次重取。
        - week：覆盖到本周末最后一根即 fresh；周中每天都不重取。
        """
        df = self.load(code, period)
        if df is None or df.empty:
            return False
        last = pd.Timestamp(df["time"].max()).date()
        now = (now or sh_now()).replace(tzinfo=None)
        today = now.date()
        is_hk = str(code).lower().startswith("hk")

        if period == "week":
            # 本周最后一个交易日（周五）之前，缓存到上周五即算 fresh
            expected = _last_week_close_date(today)
            return last >= expected

        close_hhmm = DAILY_CLOSE_HK if is_hk else DAILY_CLOSE_CN
        if today.weekday() < 5 and now.strftime("%H:%M") >= close_hhmm:
            expected = today
        else:
            expected = _prev_weekday(today)
        if last < expected:
            return False
        if last != today:
            return True
        # 当日已覆盖：校验写入时间是否在收盘之后（避免盘中包被当作收盘）
        try:
            written = datetime.fromtimestamp(self._path(code, period).stat().st_mtime)
        except OSError:
            return False
        close_at = datetime.combine(today, datetime.strptime(close_hhmm, "%H:%M").time())
        return written.replace(tzinfo=None) >= close_at

    def merge(self, code: str, period: str, fresh: pd.DataFrame,
              bars: int, cached: pd.DataFrame | None = None) -> pd.DataFrame:
        if cached is None:
            cached = self.load(code, period)
        merged = fresh.copy() if cached is None else pd.concat([cached, fresh], ignore_index=True)
        merged = (merged.drop_duplicates(subset=["time"], keep="last")
                        .sort_values("time").reset_index(drop=True))
        merged = merged.tail(max(bars * 2, 300)).reset_index(drop=True)
        tmp = self._path(code, period).with_suffix(".csv.tmp")
        try:
            merged.to_csv(tmp, index=False)
            tmp.replace(self._path(code, period))
        except OSError:
            pass
        return merged.tail(bars).reset_index(drop=True)


def _prev_weekday(day: date) -> date:
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _last_week_close_date(day: date) -> date:
    """本周五（若今天是周末则取刚过去那个周五）。"""
    d = day
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d - timedelta(days=d.weekday() - 4) if d.weekday() < 4 else d


def _parse_kline(stdout: str) -> dict[str, pd.DataFrame]:
    """解析 westock kline 的 Markdown 表，按 code 拆回。"""
    out: dict[str, pd.DataFrame] = {}
    rows = []
    header = None
    for line in stdout.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            continue
        if header is None:
            header = cells
            continue
        if len(cells) != len(header):
            continue
        rows.append(dict(zip(header, cells)))
    if not rows:
        return out
    df = pd.DataFrame(rows)
    for col in ("code", "date", "open", "last", "high", "low", "volume", "amount"):
        if col not in df.columns:
            df[col] = None
    df = df.rename(columns={"date": "time", "last": "close"})
    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    for c in ("open", "high", "low", "close", "volume", "amount"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["time", "close"])
    for code, g in df.groupby("code"):
        out[str(code)] = g[["time", "open", "high", "low", "close", "volume", "amount"]] \
            .sort_values("time").reset_index(drop=True)
    return out


def fetch_indices(codes: list[str], period: str, bars: int, cfg: dict,
                  logger: logging.Logger, now: datetime | None = None) -> dict[str, pd.DataFrame]:
    """取指数 K 线（带缓存）。返回 {code: DataFrame}，命中缓存不发请求。"""
    cache = IndexCache()
    now = (now or sh_now()).replace(tzinfo=None)
    today = now.date()
    out: dict[str, pd.DataFrame] = {}
    pending: dict[str, tuple[date, date, pd.DataFrame | None]] = {}

    for code in codes:
        cached = cache.load(code, period)
        if cached is not None and cache.is_fresh(code, period, now):
            out[code] = cached.tail(bars).reset_index(drop=True)
            continue
        start = ((cached["time"].max().date() - timedelta(days=LOOKBACK_DAYS.get(period, 12)))
                 if cached is not None else (today - timedelta(days=int(bars * 0.6 + 400))))
        pending[code] = (start, today, cached)

    if not pending:
        logger.info("收盘市场总结 %s：%d 只指数均已覆盖最新收线，本轮 0 请求", period, len(codes))
        return out

    # A股/港股分批（不混批、<=10 码）
    groups: dict[str, list[str]] = {"cn": [], "hk": []}
    for code in pending:
        groups["hk" if str(code).lower().startswith("hk") else "cn"].append(code)

    frames: dict[str, pd.DataFrame] = {}
    wcfg = cfg.get("fetch", {}) or {}
    cli = os.path.expanduser(str(wcfg.get("westock_cli", WESTOCK)))
    interval = float(wcfg.get("interval_seconds", 0.8))
    last_call = [0.0]
    import time as _time
    for market, batch in groups.items():
        for i in range(0, len(batch), 10):
            chunk = batch[i:i + 10]
            start = min(pending[c][0] for c in chunk)
            end = max(pending[c][1] for c in chunk)
            args = [cli, "kline", ",".join(chunk),
                    "--period", "day" if period == "daily" else "week",
                    "--start", start.isoformat(), "--end", end.isoformat(),
                    "--fq", "nofq", "--limit", str(max(bars, 1000))]
            try:
                wait = interval - (_time.monotonic() - last_call[0])
                if wait > 0:
                    _time.sleep(wait)
                proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
                last_call[0] = _time.monotonic()
                if proc.returncode != 0:
                    raise RuntimeError(f"westock 退出码 {proc.returncode}: {proc.stderr[:120]}")
                if "服务限频" in proc.stdout or "error_type=2" in proc.stdout:
                    logger.warning("收盘市场总结 %s 取数限频，改用缓存", period)
                    break
                frames.update(_parse_kline(proc.stdout))
            except Exception as exc:  # noqa: BLE001
                logger.warning("收盘市场总结 %s 取数失败(%s)，用缓存兜底", period, exc)

    for code, (_s, _e, cached) in pending.items():
        fresh = frames.get(code)
        if fresh is None or fresh.empty:
            if cached is not None:
                out[code] = cached.tail(bars).reset_index(drop=True)
            continue
        out[code] = cache.merge(code, period, fresh, bars, cached)
    logger.info("收盘市场总结 %s：%d 只待取 / %d 次请求，取得 %d 只",
                period, len(pending), sum(len(v) for v in groups.values()), len(frames))
    return out


def _breadth_path(day: str) -> Path:
    return BREADTH_DIR / f"{day}.json"


def _load_breadth_cache(day: str) -> dict:
    """读某交易日已落盘的宽度；无文件/坏文件返回空（调用方记 N/A）。"""
    p = _breadth_path(day)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("up_ratio") is not None else {}


def _save_breadth_cache(day: str, data: dict) -> None:
    """把当日收盘宽度落盘，供历史复跑复用；写失败不中断主流程。"""
    try:
        BREADTH_DIR.mkdir(parents=True, exist_ok=True)
        payload = dict(data)
        payload["as_of"] = day
        payload["fetched_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _breadth_path(day).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 磁盘异常兜底
        logging.getLogger(__name__).warning("收盘市场总结 宽度缓存写入失败：%s", exc)


def _fetch_breadth_live(cfg: dict, logger: logging.Logger) -> dict:
    """取当前实时宽度（不传 --date，因为该参数实测无效）。"""
    wcfg = cfg.get("fetch", {}) or {}
    cli = os.path.expanduser(str(wcfg.get("westock_cli", WESTOCK)))
    try:
        proc = subprocess.run([cli, "changedist"], capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return {}
        text = proc.stdout
        # 主表：| downCount | downLimitCount | flatCount | suspensionCount | upCount | upLimitCount | upRatio |
        for line in text.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 7 and cells[0].isdigit() and cells[4].isdigit():
                up, down = int(cells[4]), int(cells[0])
                up_limit, down_limit = int(cells[5]), int(cells[1])
                ratio = cells[6].replace("%", "").strip()
                try:
                    up_ratio = float(ratio) / 100.0
                except ValueError:
                    up_ratio = (up / (up + down)) if (up + down) else None
                return {"up": up, "down": down, "up_limit": up_limit,
                        "down_limit": down_limit, "limit_net": up_limit - down_limit,
                        "up_ratio": up_ratio, "new_high": None, "new_low": None}
        return {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("收盘市场总结 A股宽度取数失败，记 N/A：%s", exc)
        return {}


def fetch_breadth(cfg: dict, logger: logging.Logger, trade_date: str | None = None,
                  save_day: str | None = None) -> dict:
    """A 股宽度，按日隔离——每天的结论只用当天落盘的宽度。

    ★ 2026-12-21 实测：`changedist --date YYYY-MM-DD` 参数无效——
      带 `--date 2026-12-18` 与不带日期的返回几乎一致（1239/4161 vs 1237/4171），
      后端忽略该参数始终返回当前实时宽度。历史复跑若用它，等于把今天的实时宽度
      冒充历史某日结论，污染当日快照。故改为：

      - 正跑（trade_date=None，18:30）：取实时宽度 → 以 save_day（K 线实际截止日，
        缺省用当天）落盘；
      - 历史复跑（trade_date 指定）：**只读当日落盘缓存**，无缓存返回空（记 N/A），
        绝不用实时数据冒充，也不发请求。
    """
    if trade_date:
        cached = _load_breadth_cache(trade_date)
        if not cached:
            logger.warning("收盘市场总结 %s：宽度无当日缓存，记 N/A"
                           "（changedist --date 实测无效，不取实时冒充）", trade_date)
        return cached

    data = _fetch_breadth_live(cfg, logger)
    if data:
        _save_breadth_cache(save_day or sh_now().strftime("%Y-%m-%d"), data)
    return data

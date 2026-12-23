"""行业/主题板块取数 + 本地增量缓存 + 当日行情榜按日落盘。

设计约束：
- 板块日 K 用 westock kline（不复权），按 code 建独立 CSV 缓存，命中 0 请求；
- 板块行情榜（上涨家数占比、主力资金）只有实时榜，按 K 线实际截止日落盘到
  ranking/<day>.json；历史复跑只读当日缓存，无缓存记缺失，绝不用实时冒充。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from domains.common.utils import DAILY_CLOSE, sh_now

PROJECT_DIR = Path(__file__).resolve().parents[2]
CACHE_DIR = PROJECT_DIR / "data" / "industry_trend" / "cache"
RANKING_DIR = PROJECT_DIR / "data" / "industry_trend" / "ranking"
WESTOCK = os.path.expanduser("~/.local/bin/westock")
LOOKBACK_DAYS = 12
CLOSE_CN = DAILY_CLOSE.get("cn", "15:00")


class SectorCache:
    """板块日 K CSV 缓存（独立目录，与个股/指数缓存隔离）。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else CACHE_DIR
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, code: str) -> Path:
        return self.root / f"{code}_daily.csv"

    def load(self, code: str) -> pd.DataFrame | None:
        p = self._path(code)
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

    def is_fresh(self, code: str, now: datetime) -> bool:
        df = self.load(code)
        if df is None:
            return False
        last = pd.Timestamp(df["time"].max()).date()
        today = now.date()
        expected = today if (today.weekday() < 5 and now.strftime("%H:%M") >= CLOSE_CN) \
            else _prev_weekday(today)
        if last < expected:
            return False
        if last != today:
            return True
        try:
            written = datetime.fromtimestamp(self._path(code).stat().st_mtime)
        except OSError:
            return False
        close_at = datetime.combine(today, datetime.strptime(CLOSE_CN, "%H:%M").time())
        return written.replace(tzinfo=None) >= close_at

    def merge(self, code: str, fresh: pd.DataFrame, bars: int,
              cached: pd.DataFrame | None = None) -> pd.DataFrame:
        if cached is None:
            cached = self.load(code)
        merged = fresh.copy() if cached is None else pd.concat([cached, fresh], ignore_index=True)
        merged = (merged.drop_duplicates(subset=["time"], keep="last")
                        .sort_values("time").reset_index(drop=True))
        merged = merged.tail(max(bars * 2, 300)).reset_index(drop=True)
        tmp = self._path(code).with_suffix(".csv.tmp")
        try:
            merged.to_csv(tmp, index=False)
            tmp.replace(self._path(code))
        except OSError:
            pass
        return merged.tail(bars).reset_index(drop=True)


def _prev_weekday(day: date) -> date:
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _parse_kline(stdout: str, fallback_code: str | None = None) -> dict[str, pd.DataFrame]:
    """解析 westock kline Markdown 表，按 code 拆回。

    ★ 实测：多码批量返回带 `code` 列，但**单码查询不带 `code` 列**。
      增量缓存常出现「仅 1 只待取」，此时须用 fallback_code 补齐，
      否则单码刷新永远解析为空、该板块缓存永不更新。
    """
    rows, header = [], None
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
        if len(cells) == len(header):
            rows.append(dict(zip(header, cells)))
    if not rows:
        return {}
    df = pd.DataFrame(rows)
    for col in ("code", "date", "open", "last", "high", "low", "volume", "amount",
                "exchange", "change_pct"):
        if col not in df.columns:
            df[col] = fallback_code if col == "code" else None
    if fallback_code and df["code"].isna().any():
        df["code"] = df["code"].fillna(fallback_code)
    df = df.rename(columns={"date": "time", "last": "close"})
    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    for c in ("open", "high", "low", "close", "volume", "amount", "exchange", "change_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["time", "close"])
    out: dict[str, pd.DataFrame] = {}
    for code, g in df.groupby("code"):
        out[str(code)] = g[["time", "open", "high", "low", "close", "volume", "amount",
                            "exchange", "change_pct"]].sort_values("time").reset_index(drop=True)
    return out


def _cli(cfg: dict) -> tuple[str, float]:
    wcfg = cfg.get("fetch", {}) or {}
    return (os.path.expanduser(str(wcfg.get("westock_cli", WESTOCK))),
            float(wcfg.get("interval_seconds", 0.8)))


def fetch_klines(codes: list[str], bars: int, cfg: dict,
                 logger: logging.Logger, now: datetime | None = None) -> dict[str, pd.DataFrame]:
    """批量取板块/基准日 K（增量缓存，命中 0 请求）。"""
    cache = SectorCache()
    now = (now or sh_now()).replace(tzinfo=None)
    today = now.date()
    out: dict[str, pd.DataFrame] = {}
    pending: dict[str, tuple[date, date, pd.DataFrame | None]] = {}
    for code in codes:
        cached = cache.load(code)
        if cached is not None and cache.is_fresh(code, now):
            out[code] = cached.tail(bars).reset_index(drop=True)
            continue
        start = ((cached["time"].max().date() - timedelta(days=LOOKBACK_DAYS))
                 if cached is not None else (today - timedelta(days=int(bars * 0.6 + 400))))
        pending[code] = (start, today, cached)
    if not pending:
        logger.info("行业强弱：%d 只板块日线均命中缓存，0 请求", len(codes))
        return out

    cli, interval = _cli(cfg)
    keys = list(pending)
    requests = 0
    import time as _time
    for i in range(0, len(keys), 10):
        chunk = keys[i:i + 10]
        start = min(pending[c][0] for c in chunk)
        end = max(pending[c][1] for c in chunk)
        args = [cli, "kline", ",".join(chunk), "--period", "day",
                "--start", start.isoformat(), "--end", end.isoformat(),
                "--fq", "nofq", "--limit", str(max(bars, 1000))]
        try:
            _time.sleep(interval)
            proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
            requests += 1
            if proc.returncode != 0 or "error_type=2" in proc.stdout or "服务限频" in proc.stdout:
                logger.warning("行业强弱：取数限频/失败，改用缓存")
                break
            parsed = _parse_kline(proc.stdout,
                                  fallback_code=chunk[0] if len(chunk) == 1 else None)
            for code, frame in parsed.items():
                if code in pending:
                    c0, _e0, cached = pending[code]
                    out[code] = cache.merge(code, frame, bars, cached)
                    del pending[code]
        except Exception as exc:  # noqa: BLE001
            logger.warning("行业强弱：日线取数失败，用缓存兜底：%s", exc)
            break
    for code, (_s, _e, cached) in pending.items():
        if cached is not None:
            out[code] = cached.tail(bars).reset_index(drop=True)
    logger.info("行业强弱：%d 只待取 / %d 次请求，取得 %d 只",
                len(keys), requests, len(out))
    return out


def parse_ranking(stdout: str) -> dict[str, dict]:
    """解析 sector ranking 的 Markdown 表 → {code: {...}}。"""
    header, out = None, {}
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
        r = dict(zip(header, cells))
        code = r.get("code", "")
        if not (code.startswith("pt") or code.startswith("cs") or code.startswith("sz")):
            continue

        def _num(k):
            try:
                return float(r.get(k, ""))
            except (TypeError, ValueError):
                return None

        # upCount 口径为「上涨家数/总家数」（如 7/12），不是上涨/下跌
        up, total = None, None
        uc = r.get("upCount", "")
        if "/" in uc:
            a, b = uc.split("/", 1)
            try:
                up, total = int(a), int(b)
            except ValueError:
                pass
        down = (total - up) if (total is not None and up is not None) else None
        out[code] = {
            "name": r.get("name", ""),
            "change_pct": _num("changePct"),
            "main_net_inflow": _num("mainNetInflow"),
            "main_net_inflow_5d": _num("mainNetInflow5d"),
            "main_net_inflow_20d": _num("mainNetInflow20d"),
            "turnover": _num("turnover"),
            "turnover_rate": _num("turnoverRate"),
            "up": up, "down": down, "total": total,
            "advance_ratio": (up / total) if (up is not None and total and total > 0) else None,
            "leader": r.get("leader", ""),
        }
    return out


def _ranking_path(day: str) -> Path:
    return RANKING_DIR / f"{day}.json"


def load_ranking(day: str) -> dict:
    """读当日落盘板块榜；无文件/坏文件返回空。"""
    if not day:
        return {}
    try:
        data = json.loads(_ranking_path(day).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_ranking(day: str, data: dict) -> None:
    try:
        RANKING_DIR.mkdir(parents=True, exist_ok=True)
        payload = dict(data)
        payload["as_of"] = day
        payload["fetched_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _ranking_path(day).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:  # pragma: no cover
        logging.getLogger(__name__).warning("行业强弱：板块榜落盘失败：%s", exc)


def fetch_ranking(cfg: dict, logger: logging.Logger,
                  trade_date: str | None = None, save_day: str | None = None) -> dict:
    """板块行情榜：正跑取实时并落盘；历史复跑只读当日缓存。

    返回 {"industry": {code: ...}, "concept": {code: ...}}。
    """
    day = trade_date or save_day or sh_now().strftime("%Y-%m-%d")
    cached = load_ranking(day)
    if cached:
        logger.info("行业强弱 %s：板块榜命中当日缓存，0 请求", day)
        return {"industry": cached.get("industry", {}),
                "concept": cached.get("concept", {})}
    if trade_date:
        logger.warning("行业强弱 %s：板块榜无当日缓存，广度/资金维度记缺失", trade_date)
        return {"industry": {}, "concept": {}}

    cli, interval = _cli(cfg)
    out: dict[str, dict] = {}
    for kind in ("industry", "concept"):
        try:
            time.sleep(interval)
            proc = subprocess.run([cli, "sector", "ranking", "--kind", kind, "--limit", "0"],
                                  capture_output=True, text=True, timeout=60)
            if proc.returncode == 0 and "error_type=2" not in proc.stdout:
                out[kind] = parse_ranking(proc.stdout)
            else:
                logger.warning("行业强弱：%s 板块榜取数失败/限频", kind)
        except Exception as exc:  # noqa: BLE001
            logger.warning("行业强弱：%s 板块榜取数异常：%s", kind, exc)
    if out:
        save_ranking(save_day or sh_now().strftime("%Y-%m-%d"), out)
    return out

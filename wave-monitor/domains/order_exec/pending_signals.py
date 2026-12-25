"""补单信号存储：把「交易时段外产生的买卖点」落盘，次日开盘读文件补单。

背景（2026-12-09 用户改）：
- 交易时段内（A股 09:30-15:00 / 港股 09:30-16:00）的买卖点 → 立刻下单。
- 交易时段外的信号（如日线买卖点在收盘后产生，18:30 / 16:45 轮次）→
  写入本模块的文件，次日开盘补单任务读文件、逐笔补单。

★ 关键口径（2026-12-09 用户明确）：**只补上一交易日的单，补完即删文件**。
- 文件只承载「最近一批」交易时段外信号；9:35 补单读文件 → 执行 → 清空文件。
- 这样永远不会累积、不会跨日重复补单（比如上周五的信号不会在本周一之后又被补一次）。
- 过期信号（signal_date 早于上一交易日）在补单时直接丢弃、不执行。
- 幂等键（symbol|period|bar_time|signal）仍保留，防止「写入当日扫描已下单、
  次日补单又下单」的重复。

文件：data/pending_signals.jsonl，只追加、按 idem_key 去重。
原子写：追加 "a" + fsync；清空用 tmp + os.replace。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

from domains.common.utils import PROJECT_DIR

PENDING_PATH = PROJECT_DIR / "data" / "pending_signals.jsonl"


class PendingSignals:
    """交易时段外信号的暂存 + 读取 + 清空（按 idem_key 去重）。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else PENDING_PATH
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 写入

    def add(self, symbol: str, period: str, bar_time: str, signal: str,
            close: float, *, force_backfill: bool = False,
            reason: str = "") -> bool:
        """写入一条待补单信号。返回是否真正新增（重复则 False）。

        2026-12-25：`force_backfill=True`（收盘日K上影线补单）时，即使同
        idem_key 已有普通暂存记录，也追加一条同 key 的强制补单记录覆盖它
        （`load()` 按 idem_key 去重取最后一条）。次日补单据此绕过当日卖单
        的幂等拦截，确保「不管是否已有挂出卖单」都能执行。
        """
        idem = f"{symbol}|{period}|{bar_time}|{signal}"
        existing = {rec.get("idem_key"): rec for rec in self.load()}
        old = existing.get(idem)
        if old is not None:
            if not (force_backfill and not old.get("force_backfill")):
                return False
        # signal_date：信号所属交易日（bar_time 的日期部分），用于补单时过滤过期
        signal_date = str(bar_time)[:10]
        rec = {
            "idem_key": idem,
            "symbol": symbol,
            "period": period,
            "bar_time": str(bar_time),
            "signal": signal,
            "close": float(close),
            "signal_date": signal_date,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if force_backfill:
            rec["force_backfill"] = True
            rec["reason"] = reason or "upper_shadow"
            rec["base_idem"] = idem
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        return True

    # ------------------------------------------------------------ 读取

    def load(self) -> list[dict]:
        """读全部（按 idem_key 去重，取最后一条）。"""
        if not self.path.exists():
            return []
        latest: dict[str, dict] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            key = rec.get("idem_key") or ""
            if key:
                latest[key] = rec
        return list(latest.values())

    def pending(self) -> list[dict]:
        """全部待处理信号，按创建时间排序。"""
        return sorted(self.load(), key=lambda r: r.get("created_at", ""))

    # ------------------------------------------------------------ 清空

    def clear(self) -> int:
        """清空整个补单文件（补单完成后调用），返回清空前信号条数。"""
        if not self.path.exists():
            return 0
        count = len(self.load())
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        return count

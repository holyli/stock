"""backfill 域公共接口。

补单核心逻辑在 `order_exec` 域（`TradeEngine.backfill_pending` /
`refill_cancelled_sells` / `_stash_pending`），本域作为「补单编排」的
公共入口，导出补单相关方法供 `main.py --trade-only` 使用。
"""
from domains.order_exec.trade_engine import TradeEngine

__all__ = ["TradeEngine"]

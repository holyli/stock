# 域 · backfill（补单）

> 注：补单核心逻辑目前落在 `order_exec` 域的 `TradeEngine.backfill_pending` / `refill_cancelled_sells`（读补单文件、重挂撤单卖单）。本域保留为「补单编排」的扩展位，`main.py --trade-only` 走此入口。

## 业务逻辑
交易时段外产生的买卖点（如日线信号收盘后产生）不丢弃，写入补单文件，次日 9:35 由 `--trade-only` 读文件逐笔补单。规则：
- 只补上一交易日的信号；更早的判过期丢弃。
- 幂等键 `symbol|period|bar_time|signal` 挡住当日已下过的单。
- 无论成败/过期，最后清空文件（只承载最近一批，不累积跨日重复）。

## 代码位置
`domains/order_exec/trade_engine.py`（`backfill_pending`/`refill_cancelled_sells`/`_stash_pending`）+ `domains/order_exec/pending_signals.py`。

## 对外接口（api.py）
`TradeEngine.backfill_pending`、`TradeEngine.refill_cancelled_sells`。

## 变更记录
- 2026-12-09：补单文件暂存机制落地；业务域划分时归入 backfill 域（实现仍在 order_exec）。

# 域 · order_exec（下单）

## 业务逻辑
把买卖信号翻译成模拟盘委托，并负责补单暂存。核心：
- `on_signal(BUY/SELL)`：命中即下单（幂等键 `symbol|period|bar_time|signal`）；交易时段外信号写入补单文件。
- **★ 次日补单按周期区分（2026-12-10 用户口径）**：
  | 周期 | 买点 | 卖点 |
  |---|---|---|
  | m60 | **不补**（时段外直接丢弃，不写补单文件） | 补 |
  | 日线 | 补 | 补 |
  入口 `_on_buy_signal` 挡 m60 买点，`backfill_pending` 再挡历史遗留的 m60 买点（`skip_m60_buy`）；重放侧 `replay_recent.py` 同口径。
- **★ 收盘日K上影线强制补单（2026-12-25 用户口径）**：当日产生过 SELL 卖点 + 标的所属市场已收盘 + 当日日K为显著上影线（`domains/candle_shadow` 口径，读 `candle_shadow` 配置）+ 当前有持仓（T+1 冻结允许），**不管是否已有挂出卖单**，均在 `on_scan_end` 阶段写入补单文件（`force_backfill=True, reason="upper_shadow"`）。次日 `backfill_pending` 先撤销昨日在挂的 SELL 单，再以独立幂等键 `symbol|period|bar_time|SELL|UPPER_SHADOW` 挂补单，绕过当日卖单的幂等拦截。卖点来源为内存 `_today_sell_signals` 与当日 `logs/scan_history.jsonl` 的并集；当日日K未更新时留待后续收盘轮（如 18:30）再登记。
- **二次校验**：下单前重拉该根 K 线，收盘价偏离 >0.1% 视为数据未定稿，放弃信号。
- **买单三重封顶**、**卖单下浮限价**（挂单价规则在 `matching` 域，本域调用）。
- `backfill_pending`：补单（只补上一交易日，补完清空文件；按上表过滤周期）。
- `refill_cancelled_sells`：重挂昨日撤单的 m60 卖单。
- `buy_qty`：买入股数（一手金额>min_buy_amount 买一手，否则加码到不超过 min_buy_amount）——**实盘与重放共用**。

## 代码位置
| 文件 | 职责 |
|---|---|
| `trade_engine.py` | `TradeEngine`（下单入口、二次校验、挂单、补单）；`buy_qty` 纯函数 |
| `order_store.py` | `OrderStore`：jsonl 追加订单 + 状态覆盖账户，账本不可手改 |
| `pending_signals.py` | `PendingSignals`：交易时段外信号暂存（次日 9:35 补单） |

## 配置键
`trade.enabled`、`trade.order`（`min_buy_amount`/`limit_pct`/`max_slip_pct`/`chase_prev_close_pct`/`order_window`/`order_window_hk`）、`trade.verify`。

## 对外接口（api.py）
`TradeEngine`、`OrderStore`、`PendingSignals`、`buy_qty`。

## 变更记录
- 2026-12-25：新增「收盘日K上影线卖点强制补单」——`register_upper_shadow_backfills` + `PendingSignals.add(force_backfill=...)` + `backfill_pending` 撤旧单/独立幂等键，新增 `tests/test_upper_shadow_backfill.py` 12 例。
- 2026-12-10：次日补单按周期区分——m60 买点不补（时段外丢弃 + backfill 双重挡），m60 卖点 / 日线买卖点照常补；新增 `tests/test_backfill_period.py` 6 例。
- 2026-12-09：移除 max_units_per_symbol 手数上限；卖点出现立刻挂单；补单文件暂存；随业务域重构移入 `domains/order_exec/`。

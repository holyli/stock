# 域 · common（共享工具/状态/统计）

## 业务逻辑
各域共享的纯工具与状态，不含交易判定：
- `utils.py`：配置加载、交易日判断（A股/港股）、K线闭合校验（`validate_last_bar`）、换手倍数、市场归属（`market_of`）、时间窗口。
- `state_store.py`：去重水位（`StateStore.should_push`，按 bar_time 去重）。
- `scan_lock.py`：并发锁（`ScanLock`）。
- `paper_report.py`：模拟盘统计（投入/盈亏/持仓/区间收益/当前持仓时间/按日盈亏），**无胜率字段**；`current_holding_days` 重放当前持仓周期最早买入日，`daily_pnl` 汇总每日已实现与持仓浮盈亏；区间收益快照优先，缺失时由 `_replay_net_values` 按订单流+日线回算历史净值补齐。

## 代码位置
| 文件 | 职责 |
|---|---|
| `utils.py` | 配置/日志/交易日/闭合校验/换手/市场归属 |
| `state_store.py` | 去重水位 |
| `scan_lock.py` | 并发锁 |
| `paper_report.py` | 模拟盘统计 |

## 配置键
`general.lock_wait_seconds`、`notify` 等（读取集中在 utils.load_config）。

## 对外接口（api.py）
`load_config`、`market_of`、`is_trading_day`、`trading_day_status`、`validate_last_bar`、`StateStore`、`ScanLock`、`flows`/`realized`/`summary`/`current_holding_days`/`daily_pnl` 等。

## 变更记录
- 2026-12-13：`summary(store, closes=None)` 可选注入日线收盘；快照不足时按订单流回算历史净值补 `periods`（近一周/近一月，近一年仍数据不足）。不传 closes 时行为不变。
- 2026-12-10：新增 `daily_pnl(store=None, closes=None, today_prices=None, as_of=None)`，按卖出日汇总已实现盈亏，并按「当日结束持仓 ×（当日价−昨收）」算浮盈亏与合计；价格由调用方注入，common 不依赖行情域。
- 2026-12-10：新增 `current_holding_days(store, as_of=None)`，返回当前持仓周期最早买入日距今天数（清仓后重买重置起点，部分卖出不重置）；`summary().positions` 输出 `hold_days`。不改盈亏口径。
- 2026-12-10：`paper_report` 新增展示字段——`realized()` 输出 `avg_hold_days`（所有「买入→之后卖出」配对持有天数算术平均），`summary().positions` 输出 `last_buy`（持仓 buy_date，缺字段回退订单流最近成交买单）。不改盈亏口径。
- 2026-12-09：随业务域重构移入 `domains/common/`。

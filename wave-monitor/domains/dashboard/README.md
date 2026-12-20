# 域 · dashboard（生成看板）

## 业务逻辑
把扫描结果渲染成 `output/扫描看板.html`，并推送到腾讯文档云端。
- 扫描轮：`record_run` 自动调 `push_board()`（有买卖点必刷、不受防抖）。
- matcher 成交：`push_board_throttled()`（60s 防抖合并，扫描轮有买卖点不受防抖）。
- 纯展示，无判定逻辑；失败只记日志，无重试。

## 代码位置
| 文件 | 职责 |
|---|---|
| `scan_log.py` | `record_run`（留档）、`render_board`（生成 HTML 看板） |
| `board_push.py` | `push_board`/`push_board_throttled`（推腾讯文档，`update_board.sh`） |

## 配置键
`board_push_debounce_seconds`（默认 60s）。

## 对外接口（api.py）
`record_run`、`render_board`、`push_board`、`push_board_throttled`。

## 变更记录
- 2026-12-13：观察区扩为「当日/近一周/近一月涨跌 + 数据截止」（近一月按 30 自然日前最近收盘）；日线缓存只读一次，同时供区间收益回算与每日浮盈亏，零新增请求。
- 2026-12-10：每个交易日详情标题增加双口径盈亏：`已实现 +X（N 笔卖出） · 当日合计 +Y`（合计=已实现+持仓相对昨收的浮盈亏；历史用日线收盘、当日用账户 last_price），本地缓存读数、无网络请求。
- 2026-12-10：当前持仓表再加末列「持仓时间」（当前持仓周期最早买入日距今自然日，含首尾），表由 8 列扩为 9 列；历史表不变。
- 2026-12-10：当前持仓表末列加「最近买入时间」；历史持仓表原「最近卖出」拆为「最近卖出时间」「平均持仓时间」两列，均显示 `YYYY-MM-DD` / `X.X 天`。
- 2026-12-08：matcher 成交后刷看板（防抖）。
- 2026-12-09：随业务域重构移入 `domains/dashboard/`。

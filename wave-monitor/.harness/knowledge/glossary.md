# 知识库 · 专有名词

> 只收录本项目代码 / 配置 / 报告中出现的术语；一句话定义 + 出处，不展开推导。

## 一、信号与指标

| 术语 | 含义 | 出处 |
|---|---|---|
| MA7 / MA13 | 收盘价的 7 / 13 根简单移动均线 | `indicator.py` |
| rho / rho_sell | MA7/MA13 比值的金叉 / 死叉阈值；`cross`/`state` 模式才用 | `config.yaml indicator` |
| ratio | `MA7 / MA13`，`ma7` 模式下仅展示，不参与卖点 | `indicator.py` |
| cross_up / cross_down | 收盘价上穿 / 下穿 MA7（`ma7` 模式）或 ratio 金叉 / 死叉 | `indicator.py` |
| signal_mode | `ma7`（当前生效）/ `cross` / `state` 三套信号口径，可按周期覆盖 | `signal_mode_by_period` |
| hold / state | 持有（黄柱）/ 观望（蓝柱）状态机，`state` 模式用它产生二买二卖 | `indicator.py` |
| 买点 / 卖点 | `buy` / `sell` 布尔列，**信号层**概念；`latest_signal()` 取最新一根的 BUY/SELL（买点优先） | `indicator.py` |
| 卖单 | 执行层 `Order(side=SELL)`，来源可为信号卖点或风控，**不等于卖点** | `trade_engine.py` |
| turnover_rel_min | 买点相对换手门：当根换手 ≥ 近 20 根中位 × 倍数 | `config.yaml` |
| 绝对换手门 | 卖点专用：`turnover_threshold_60m: 0.1` / `daily: 0.5`；`sell_turnover_rel_min: 0.0` 表示相对门关闭 | `indicator.hold_rule` |
| require_bullish_candle | 买点要求收阳（close > open） | `config.yaml` |
| KDJ D | KDJ 指标 D 值，`kdj_d_max: 36` 买点过滤 | `indicator.py` |
| 胜率（信号质量） | 放行买点中 `fwd > 0` 的占比；**不是**策略交易胜率 | 见 `domain.md` |
| 复权 qfq | 前复权，截图对照与历史回测统一口径 | `CONTEXT.md` |
| 上影线 / 下影线 | `upper = high − max(open, close)`、`lower = min(open, close) − low`；显著影线需同时满足 ≥实体×`min_body_mult` 且占全幅≥`min_range_ratio`（默认 1.0 / 0.5）；纯计算不参与判定 | `domains/candle_shadow/` |

## 二、模拟盘与执行

| 术语 | 含义 |
|---|---|
| paper trading | 本地模拟撮合，不接券商；`trade.enabled` 开关 |
| 投入 / 盈亏 | 投入 = 累计买入 − 卖出回笼；盈亏 = 持仓市值 + 卖出回笼 − 投入 |
| available / T+1 | 当日买入 A 股不可当日卖出，风控只清历史持仓 |
| limit_pct / max_slip_pct | 挂单价相对实时价 ±0.2%；相对信号价 ±1% 封顶 |
| min_buy_amount | 单笔目标金额 40000：一手 > 4 万则买一手，否则按整手加码到 **不超过** 4 万（2026-12-09 改，向下取整） |
| max_units_per_symbol | ~~单标的最多持有手数~~ **2026-12-09 已移除**：无其他加仓限制，单笔股数只由 `_buy_qty` 的 min_buy_amount 约束 |
| 二次校验 drift | 下单前重拉 K 线，收盘价偏离 > 0.1% 视为未定稿，放弃信号 |
| 持仓退出（R1–R4） | 四条规则，优先级 R2 亏损≥6% ＞ R1 **所有股票**收盘前 30 分钟持仓亏损≥4%（2026-12-06 由仅港股+当日买入扩展，基准为摊薄成本）＞ R4 买点后高点回撤≥8% ＞ R3 满 5 个交易日收益<3%；只卖 `available`，判定见 `sell_rules.evaluate_risk` |
| send_risk_exit | 企微通知方法（`notifier.py`）：风控判定命中即推一条简短卖点原因（标的/来源/原因/可卖股数/限价），成交后另有 `send_trade` 成交通知 |
| buy_date / peak_price | `Position` 字段：最近成交买点日 / 该买点后最高价；买入加仓重置，缺值则 R3/R4 不触发 |
| held_trading_days | 买点日之后（不含）到今日（含）的交易日数，由 `trading_days_since()` 注入日历计算 |
| time_exit_days / trail_drawdown_pct | R3 持有天数与收益下限（5 日 / 3%）、R4 回撤阈值（8%）；均在 `trade.risk` |
| 幂等键 | 信号单 `symbol|period|bar_time|signal`；退出单 `symbol|RISK|date`（四条共用一槽，不加 source 后缀） |
| preclose_minutes | 收盘前窗口长度 30：港 15:30–16:00、A 14:30–15:00；`preclose_cn|hk` 仅在设为 0 时作回退 |
| timeout_bars | 挂 2 根 K 线未成交则撤单 |

## 三、调度、数据与评测工具

| 术语 | 含义 |
|---|---|
| m60 收线时点 | A 股每天 4 根 60 分钟 K 线：10:30 / 11:30 / 14:00 / 15:00 |
| 闭合校验 | `validate_last_bar`：末根须标准收线时点、量非 0、已过确认、行情不滞后 |
| is_today_bar | 非当日 K 线不推送 |
| should_push / ScanLock | 按 bar_time 去重 / 并发锁 |
| westock | 行情 CLI，有限频；长窗口须按 5 年分段、整月区间、批量 ≤10 码、A 股港股不混批 |
| deep_history | `data/deep_history/` 独立存放 3 年深度日线，供离线评测，不污染日常缓存 |
| warm_cache | 拉完行情后预热日常 K 线缓存 |
| replay_recent | `tools/replay_recent.py` 历史信号回放；`--dry` 用临时 `OrderStore` 真隔离 |
| 逐位一致性 | 重构验收方法：改前/改后同输入逐列逐格比对，要求零差异 |

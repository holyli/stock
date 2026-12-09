# 记忆 · 变更记录

> 倒序，一行一条，只记**改动 + 动机 + 影响/验收**，不复制代码。用于快速回答「为什么变成这样」。
> 分工：`.workbuddy/memory/` 是 WorkBuddy 会话日志（自动追加）；本目录是项目级人读记录，随 git 提交。

| 日期 | 改动与动机 | 影响 / 验收 |
|---|---|---|
| 2026-12-09 | **移除买点 MACD 过滤所有逻辑**（用户要求）：删 `indicator.py` 的 `macd_hist_series`/`_macd_green_ok` 及 `compute_indicators` 3 个 MACD 参数与两处调用块；`main.py` 删 `height_max_for`/`macd_tiers` 分层与传入参数；`config.yaml` 删 `macd_green_shrink`/`macd_peak_max_pct`/`macd_hist_height_max`/`macd_hist_height_max_by_period`/`macd_tiers` 整块；`tools/backtest_filter.py`、`tools/wave_ma7_eval.py` 清 MACD 引用；删 `tools/auto_tier.py`、`tools/fetch_deep.py`、`tests/test_auto_tier.py`；删 skill `wave-monitor-add-symbol`（承载「添加标的 + MACD 分类」） | 196 tests OK（215→196，删 19 个 MACD 用例）；项目内 `grep macd` 零残留；主链路/backtest_filter/wave_ma7_eval import 与信号计算正常；引擎一致性通过；备份 `/tmp/wave_monitor_macd_removal_backup_20261209` |
| 2026-12-08 | **更正**回放买单成交价口径：`replay_recent.py` 新增 `_fill_price()`，成交价 = **触及限价时的市场价**（对齐实盘 `_try_fill_live`，非限价）。`collect_signals` 信号记录加 `open`/`low`。动机：用户质疑「688836 11:30 后没有 722 价格怎么成交」——上一条「按封顶价 722.02 成交」混淆了挂单价与成交价；实盘限价单只有价格 ≤ 限价才以**当时市价**成交 | `_fill_price(open, low, limit)`：open≤limit→成交=open；open>limit且low≤limit→成交=limit；low>limit→**不成交**；buy 分支改用 `_fill_price`；210→**213** tests OK（新增 `ReplayFillPriceTests` 3 例）；`--dry` 验证 688836 成交 **703.00**（open≤limit），非 722.02/756.02；重跑账本已刷新推腾讯文档 version 18 |
| 2026-12-08 | 回放脚本买单加三重封顶（上一版，已由下条更正）：`replay_recent.py` `_buy_limit_price()` = min(信号价×1.002, 买点价×1.01, 昨收×1.03)；`_prev_close(cache, code)` 从日线缓存取昨收。动机：用户 review 发现重跑账本 688836 买在 756.02（昨收 700.99 上浮 7.85%，超 3% 上限），根因是回放脚本绕过了实盘三重封顶 | `replay_recent.py` 加 `_buy_limit_price`/`_prev_close`/`cache=KlineCache()`，buy 分支挂单价=封顶价；**挂单价语义正确，但成交价误用封顶价，已由下一条更正**；210 tests OK |
| 2026-12-08 | 修复 `test_no_trigger_when_buy_signal_same_scan` 时序脆弱：`RiskExitTests._engine()` 加 `_is_preclose=lambda symbol="": False`，避免真实时钟进入 14:30-15:00 窗口时（当前 14:34）R1 意外触发。动机：全量单测在下午时段随机失败 | `tests/test_trade.py` 一行修复；210 tests OK；与回放改动无关，顺手修复既有时序问题 |
| 2026-12-08 | 买单追高封顶改三重判断：挂单价 = min(实时价×1.002, 买点价×1.01, **昨收×1.03**)，`_prev_close()` 从日线缓存取昨收（缺失回退仅用前两项）；买点价上浮统一 1%（m60/daily 同，不再用 daily 2%）。动机：用户要求避免追高，以「上一交易日收盘价」为基准上浮≤3% 封顶 | `trade_engine` 加 `chase_prev_close_pct`/`_prev_close`，`config.yaml` 加 `chase_prev_close_pct:3.0`，`max_slip_pct_daily` 保留兼容；206 tests OK（新增 `test_trade.py` 4 例三重封顶）；`--match-only --dry` 不变 |
| 2026-12-08 | matcher 成交后刷看板（防抖）：`--match-only` 有真实成交时重渲染看板 + 推腾讯文档，`board_push` 加 `push_board_throttled` 防抖（默认 60s 内跳过、mtime 时间戳存 `data/.board_push_throttle`）；扫描轮有买卖点不受防抖、`push_board()` 原样。动机：matcher 成交后持仓变了但看板要等下轮扫描（最长 60 分钟）才更新，且短时多笔成交不能每 5 分钟都 reimport | `board_push.py` 加 `_throttle_ok`/`_mark_throttle`/`push_board_throttled`，`main.py` 加 `_refresh_board_for_match`（fills 非空且非 dry 触发），`config.yaml` 加 `board_push_debounce_seconds:60`；198 tests OK（新增 `test_board_push.py` 7 例）；`--match-only --dry` 不触发推送且不写时间戳；扫描轮路径行为不变 |
| 2026-12-08 | 撮合改「交易时间 + 有挂单」统一每 5 分钟：废弃「下单后 1/5 分钟分级 + 收盘前每分钟密集」，`_due_for_match` 简化为单一规则（未尝试→首 tick 到期；已尝试→距上次 ≥ `interval_seconds` 300s 到期），删 `_parse_schedule`/`schedule_seconds`/`preclose_interval`，`instant` 保留 | `_due_for_match`/`__init__`/`DEFAULTS` 改，`config.yaml` 删分级键加 `interval_seconds:300`，matcher plist `StartInterval` 60→300；191 tests OK（改写 3 条到期用例为统一口径）；`--match-only --dry` 账本 mtime 零变化；**沙箱无法 bootstrap launchd（报 5 Input/output error），装载须用户终端跑 `load_matcher.sh`** |
| 2026-12-08 | 分级撮合（方案 A+）：下单当下按实时价立即撮合 + `--match-only` 每分钟入口（下单后 1/5 分钟各一次、收盘前每分钟）。动机：m1 滞后 15 分钟，旧撮合只能在下轮扫描确认，止损单最长等 60 分钟（12-08 688347 挂 200.01 未成交） | `trade_engine` 新增 `run_matcher`/`_try_fill_live`/`_refill_sell`/`_due_for_match`，`Order` 增 4 字段，`config.yaml` 加 `trade.match`；191 tests OK（新增 `test_matcher.py` 12 例 + `InstantFillTests` 2 例）；`--match-only --dry` 账本 mtime 零变化；plist 模板未装载 |
| 2026-12-07 | 看板加周期标注：逐轮信号标签由「只有 ·日线」改为 m60 也标 `·m60`，持仓/历史标的旁加 `m60`/`日线` 小标，顶部加图例 | 纯展示，`scan_log.py`；177 tests OK；不改判定与调度 |
| 2026-12-07 | 账本清理（用户指令）：移除 601899 紫金矿业、513180 恒生科技ETF 持仓，清空历史持仓盈亏与净值曲线，保留当日新仓 601318/688347。新增 `tools/reset_paper.py`（预演默认，`--yes` 执行，先备份） | 持仓 4→2、订单 41→4 行、现金重算 -111,109.64→13,027.92；备份 `data/_reset_backup_20261207-151251/`；区间收益在新净值累积前显示「数据不足」 |
| 2026-12-07 | `config.yaml` 标的池全量显式标 `period`：24 只补 `m60`、保留 6 只 `daily`。动机：只有 6 只标了 daily，其余 24 只默认 `both`，导致日线轮实扫 30 只（12-07 07:53 补单轮一次列出 13 条日线卖点） | 纯配置，零代码改动；日线池 6 只 / m60 池 24 只；177 tests OK；港股 3 只随之为 m60-only，日线不再出信号 |
| 2026-12-06 | 强制流程第 3/4 步拆分：「更新测试用例」前置为独立步骤，明确**先按设计文档更新用例、再执行用例**，禁止先跑旧用例再修复；`03-unittest.md` 同步加顺序红线 | 纯流程约束，零代码/零配置值改动；下一步开发起生效 |
| 2026-12-06 | `auto_tier.py` 分类口径改「买点→卖点平仓结算」（四条退出，阈值读 `trade.risk`）+ 两轮择优（胜率≥35%，取均收益高者）；同步 skill 副本与文档 | 实测择优轮1 买点239/胜率48.1%/大赢家23/均收益+1.84%（基线全C 227/40.1%/14/+0.86%）；A5/B10/C15；172 tests OK（新增 `test_auto_tier.py` 11例）；skill diff 一致 |
| 2026-12-06 | R1 扩展到所有股票（含 A 股），基准改持仓摊薄成本；新增风控卖点企微通知 `send_risk_exit` | `preclose_hk_only` false、R1 不再要求当日买入；161 tests OK；R2/R3/R4 逐位不变 |
| 2026-12-06 | 落地四条非 MA7 退出规则（R2 6% / R1 港股收盘前 4% / R4 高点回撤 8% / R3 满 5 日收益<3%），替换旧 6%+盘前4%；用户选 ② 5日+8% | `sell_rules.evaluate_risk` 重构、`Position` 新增 buy_date/peak_price、`trade_engine` 组装上下文；159 tests OK；信号层 180 组 + 港股等价风控 3240 组零差异；A 股盘前 4% 停用属预期变化 |
| 2026-12-06 | 建立项目 harness：`AGENTS.md` + `.harness/` 四层（知识库/规则/技能/记忆）；README、CONTEXT 各加一行入口 | 纯文档，零代码与零配置值改动；不改历史文档正文 |
| 2026-12-06 | 步骤 2：新建 `sell_rules.py` 收拢卖出决策；`indicator.py` / `trade_engine.py` 改为调用 | 行为零变化；129 tests OK；180 组卖点列 + 3240 组风控判定逐位 0 差异 |
| 2026-12-06 | 步骤 1：8 条 automation prompt 统一为「只管执行」；`config.yaml` 加卖出规则索引注释 | 时点/命令/rrule 不变；非注释行 diff 为 0 |
| 2026-12-06 | 止盈（浮盈≥15% 或自买点后最高价回撤≥5%）仅加入 `/tmp` 离线评测模型并跑方案对比 | **运行时未落地**；四种结算口径对照见 `decisions.md` |
| 2026-12-06 | 宁德时代 / 寒武纪 / 阅文集团由 B 档改回 C 档（避免双过滤让老标的买点稀疏） | 17 只买点 108→118、大赢家 6→8；全池 246→256 / 胜率 59.8% |
| 2026-12-06 | MACD 三层 A/B/C 分类写回 + `tools/auto_tier.py` / `fetch_deep.py` + 用户级 skill `wave-monitor-add-symbol`；3 年深度数据重分类 | 全池 524 样本：基线 227 买点 → 分层 256（113%，红线 80% PASS） |
| 2026-12-05 | 标的池扩至 30 只；`min_buy_amount` 1 万 → 4 万 | 提高单笔仓位、减少小额试单；见 `config.yaml` 注释 |
| 2026-12-04 | 修复 `main.py` 的 `ind_cfg` 作用域 NameError（18:30 日线扫描暴露） | `--force` 验证产生 1 条真实推送记录，未动账本 |
| 2026-12-04 | 清理并重放 12-03/12-04：`tools/replay_recent.py`，按信号时点分轮、`--dry` 真隔离 | 25 信号全卖、0 成交、期末空仓；备份 `data/_replay_backup_20261204-173208/` |
| 2026-12-04 | 模拟盘风控定为 6% 止损 + 收盘前当日买入 4% 止损；账本与看板成型 | 见 `README.md` 第 2 节 |
| 2026-11-26 | 信号口径由 MA7/MA13 金叉改为「收盘上穿/跌破 MA7」；m60 与 daily 彻底分离 | 买点召回恢复正常；`merge_cross_period: false` |
| 2026-11-24 | 项目创建；`CONTEXT.md` / `PLAN.md` 固化需求起源与调研结论 | 部分结论（akshare 主数据源、launchd 优先）已过时，见 `issues.md` |

## 未落地 / 待办

- 双调度：4 个旧 launchd plist 仍加载，卸载需用户单独确认。
- 止盈落地：方案未选定（55% / 58% 下限、只 15% / 保护型 / 交易口径 38%）。

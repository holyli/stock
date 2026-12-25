# AGENTS.md — wave-monitor 开发约束入口

> **唯一约束入口**。在本仓库做任何开发（含 AI 辅助）先读本文件，再按索引进入对应层。细节只写一份，不在多处复制。
> 建立：2026-12-06 ｜ 环境：`.venv/bin/python`（Python 3.13）｜ 测试基线：`unittest` 280 例 ｜ 决策权：用户确认制

## 0. 项目一句话

A 股 / 港股波段信号监控 + 本地模拟盘。60 分钟与日线**彻底分离**，命中买卖点推企微并可选驱动模拟撮合；不接券商。
**代码按业务域组织**在 `domains/<域>/`（data_feed/signals/risk_exit/order_exec/matching/backfill/dashboard/notify/common/kdj_score/sar/candle_shadow/market_trend/config），跨域调用只走 `api.py`，根目录只留 `main.py` 编排。

**铁律：改代码先出设计文档并等用户确认 → 编码 → 自动跑单测 → 自测验收 → 提交 → 记变更。任何一步不可跳过。**

## 1. 四层索引（按需读，禁止通读全部代码找背景）

| 层 | 位置 | 何时读 |
|---|---|---|
| 知识库 | `.harness/knowledge/glossary.md`（专有名词）、`domain.md`（股票/交易业务与本系统口径） | 看不懂术语、要改指标或胜率口径时 |
| 规则 | `.harness/rules/architecture.md`（架构 + 工程结构 + 领域地图）、`coding.md`、`testing.md`、`schedule.md`（定时任务列表）、`constraints.md`（强约束 + **代码禁区**） | **每次开发必读 architecture / constraints**，其余按改动面选读 |
| 技能 | `.harness/skills/flow.md`（串联流程与输出物）、`01-requirement.md`、`02-development.md`（含 6 个业务领域详细编码步骤）、`03-unittest.md`、`04-commit.md` | 按当前所处流程阶段读对应一份 |
| 记忆/变更 | `.harness/memory/CHANGELOG.md`、`decisions.md`、`issues.md`、`designs/` | 任务开始先查，**优先从这里找修改背景，不要翻大量代码** |

根目录 `README.md`（使用说明）、`CONTEXT.md`（需求起源）、`PLAN.md`（早期实施计划）为历史文档；`CONTEXT.md`/`PLAN.md` 部分结论已过时，以代码和 `config.yaml` 为准，见 `memory/issues.md`。

## 2. 强制执行流程

| 步 | 动作 | 必须输出 | 门禁 |
|---|---|---|---|
| 0 | 读 `AGENTS.md` → `memory/` 查背景 → `rules/architecture.md` + `constraints.md` | 任务清单（≥3 步时建） | — |
| 1 | **需求理解**（`skills/01-requirement.md`） | 设计文档写到 `.harness/memory/designs/YYYY-MM-DD-主题.md`：目标 / 改动点逐文件 / 风险评估 / 验收标准 / 回滚方案 | **必须等用户明确确认才能编码** |
| 2 | **代码开发**（`skills/02-development.md`，按业务领域章节执行） | 改动清单（文件 + 函数 + 行为是否变化） | 不得越出设计文档范围；发现范围外问题先回报 |
| 3 | **更新测试用例**（`skills/03-unittest.md`） | 按设计文档「验收标准」新增/更新用例；改动面与 `02-development.md` 各领域「测试」步骤对齐 | **先更新用例再执行；禁止先跑旧用例再修复** |
| 4 | **执行测试**（`skills/03-unittest.md`） | `.venv/bin/python -m unittest discover -s tests -q` 结果；新增/更新用例数 | 全绿才可继续；**禁止改测试期望值凑绿** |
| 5 | **自测验证**（同上） | 验收结论：冒烟导入、逐位一致性/回放对比、配置值 diff | 行为不变类改动必须证明「零差异」 |
| 6 | **代码提交**（`skills/04-commit.md`） | diff 审阅 + 提交信息；不把历史未提交改动混入本任务 | 提交前再次确认范围 |
| 7 | **记录**（`memory/`） | 追加 CHANGELOG / decisions / issues；若 README 或 CONTEXT 描述失效则同步更新 | 文档更新须**总结、精简**，禁止堆冗余 |

纯只读任务（测算、排查、问答）不受步骤 1 门禁约束，但不得写盘；`--dry` 类脚本必须真隔离，不得污染账本。

## 3. 代码禁区速查（完整版 `rules/constraints.md`）

- **运行时产物禁手改**：`data/paper_account.json`、`paper_orders.jsonl`、`paper_equity.jsonl`、`state.json`、`logs/scan_history.jsonl`、`output/扫描看板.html`。清理/重放须用户明确指令 + 先备份 + 专用脚本。
- **密钥**：`WECOM_WEBHOOK_KEY` 只在 `~/.env`，禁止硬编码、入 git、打日志。
- **配置中心口令**：`CONFIG_WEB_PASSWORD_HASH`（PBKDF2 哈希）只在 `~/.env`，禁止硬编码、入 git、打日志；服务未设口令拒绝启动。配置服务+cloudflared 隧道由独立 launchd 常驻，改动这两个 plist 须用户确认。
- **买点过滤已简化**：买点 MACD 绿柱过滤及其 A/B/C 分层（2026-12-09 用户要求）已全部移除，`config.yaml` 无 `macd_*` 键；买点只剩 KDJ/收盘位置/换手/MA7 偏离等过滤。
- **标的池**：增删标的仍禁止手写，须走用户确认流程；`config.yaml` 的 `symbols[].mode`（trade/observe）可通过配置中心修改。observe 标的仍批量取数但不算信号/不推送/不下单，看板单列其近一周涨跌。新增标的后跑 `warm_cache.py` 预热并验证。
- **卖出规则唯一入口**：`sell_rules.py`（`signal_sell_mask` / `evaluate_risk`）。禁止在 `indicator.py`、`trade_engine.py`、`main.py` 或定时任务里散写卖出判定。
- **定时任务只管执行**：8 条 automation 的 prompt 不得回写阈值、时段、去重等业务说明；旧 launchd 卸载属系统级改动，须单独确认。
- **周期隔离**：`merge_cross_period: false`，禁止 m60 轮次取日线或反之，禁止混算两种周期样本而不标注。
- **15% 固定止盈未落地**：只在 `/tmp` 离线评测脚本模拟。运行时四条退出规则已落地（R2 亏损 6% / R1 港股收盘前 4% / R4 高点回撤 8% / R3 满 5 日收益<3%），判定只在 `sell_rules.evaluate_risk()`，阈值只在 `trade.risk`；R4 回撤退出不是止盈。
- **测试框架**：venv 无 pytest，统一 `unittest`；禁止为通过测试而改期望值。
- **业务域组织**：代码全部在 `domains/<域>/`，跨域调用只走 `api.py`，禁止 import 域内实现文件；新增代码必须进对应域。改域逻辑须同步该域 `README.md`。

## 4. 环境与常用命令

```bash
cd /Users/holyli/stock/wave-monitor
.venv/bin/python main.py --period m60|daily [--trade-only] [--force]
.venv/bin/python -m unittest discover -s tests -q     # 基线 280 例
.venv/bin/python tools/backtest_filter.py --list       # 过滤器调参
.venv/bin/python warm_cache.py --codes <codes>         # 新增标的预热缓存
```

数据源依赖 `~/.local/bin/westock` CLI（有限频，长窗口须分段 + 分批，批量上限 10 码、A 股港股不可混批）。

## 5. 文档同步规则

代码改动若使 `README.md` 或 `CONTEXT.md` 的描述失效，同步更新；只改受影响段落，**优先删冗余、压缩表述，禁止把设计文档全文搬进上下文文件**。每次变更在 `memory/CHANGELOG.md` 追加一行即可，长背景写进 `decisions.md` / `issues.md`。

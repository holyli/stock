# 规则 · 强约束与代码禁区

> 本文件是 `AGENTS.md` 第 3 节「代码禁区速查」的完整版。冲突时以本文件为准。

## 一、三条强约束（用户 2026-12-06 定）

### 1. 设计先行 · 确认后执行
任何**涉及代码修改**的任务，先产出设计文档（模板见 `skills/01-requirement.md`），至少包含：目标、**逐文件改动点**、风险评估、验收标准、回滚方案。**未获用户明确确认，不得改任何运行时代码**。确认后不得擅自扩大改动范围；发现范围外问题先回报。
纯只读任务（测算、排查、问答）不受此门禁，但不得写盘；`--dry` 必须真隔离。

### 2. 修改后自动跑单元测试
每次代码改动结束自动执行 `.venv/bin/python -m unittest discover -s tests -q`，把结果（用例数、新增数、PASS/FAIL）写进任务输出。全绿才允许提交与写变更记录；失败如实报告，禁止标记完成。详见 `testing.md`。

### 3. 文档同步 · 总结精简
改动若使 `README.md` 或 `CONTEXT.md` 的描述失效，同步更新**受影响段落**：先删过时与冗余内容，再压缩表述，**禁止把设计文档全文搬进上下文文件、禁止新增大段重复说明**。每次变更在 `CHANGELOG.md` 追加一行；长背景写 `decisions.md` / `issues.md`。

## 二、代码禁区

| # | 禁区 | 原因 / 例外 |
|---|---|---|
| 1 | `data/paper_account.json`、`paper_orders.jsonl`、`paper_equity.jsonl`、`state.json`、`logs/scan_history.jsonl`、`output/扫描看板.html` | 运行时产物，禁止手改/伪造/清空。例外：用户明确「清理+重放」→ 先备份 + 用 `tools/replay_recent.py` |
| 2 | `WECOM_WEBHOOK_KEY` | 只存 `~/.env`；禁止硬编码、入 git、打日志 |
| 3 | `config.yaml` 的 `symbols` | 标的池名单禁止手写；新增标的须走用户级 skill 全流程（核实代码 → 3 年深度数据 → 预热缓存 → 写回 → 验证） |
| 4 | 卖出判定散写 | 唯一入口 `sell_rules.py`：`signal_sell_mask()` / `evaluate_risk()`。`indicator.py`、`trade_engine.py`、`main.py`、定时任务里出现卖出判定表达式即为违规 |
| 5 | 定时任务 prompt | 只管执行 + 回报，禁止回写阈值、时段、去重/幂等、时段说明。时点与命令改动须用户确认，见 `schedule.md` |
| 6 | 旧 launchd | 4 个 plist 仍加载，卸载属系统级改动，须用户单独确认，禁止顺手清理 |
| 7 | 周期隔离 | `merge_cross_period: false`；禁止 m60 轮次取日线或反之；评测混算两个周期须分列标注 |
| 8 | 15% 固定止盈 | 运行时**无 15% 固定止盈**（仅 `/tmp` 离线模拟）。四条退出规则已落地，R4 是 8% 高点回撤退出、不是止盈；新增或改判定只能动 `sell_rules.evaluate_risk()`，阈值只能动 `trade.risk` |
| 9 | 测试 | venv 无 pytest，统一 `unittest`；禁止改期望值或删用例凑绿；基线 **280 例** |
| 10 | 评测脚本 | 只读测算放 `/tmp`，不得写进项目、不得落盘账本看板；未确认前不动 config / skill |
| 11 | git 提交 | 不得把会话累积的历史未提交改动混入本任务提交；提交前逐文件审阅 diff |
| 12 | **跨域 import 造成循环/散乱** | 跨域优先走 `domains/<域>/api.py`；因循环依赖需用完整路径的（如 order_exec→matching/common/notify/risk_exit 实现），必须保持依赖方向无环。编排层（main.py）/tools/tests 一律走 api。见 `rules/architecture.md` 三·补 |
| 13 | **域 README 未同步** | 改域逻辑必须同步该域 `domains/<域>/README.md` 的变更记录；提交前检查项，缺失即拒绝提交 |
| 14 | **sar 域不参与判定** | `domains/sar/` 只做离线 SAR 计算（供 `tools/sar_signal_table.py` 出交叉表），禁止接入 `compute_indicators` 的 buy/sell 或风控判定；`sar_signal_table.py` 只读缓存、只写 `output/` 新 HTML |
| 15 | **market_trend 域不参与判定** | `domains/market_trend/`（收盘市场总结）只做四指数纯规则技术观察，内置 18:30 日线轮、异常只告警；禁止接入 buy/sell 或风控、禁止改账本/推送水位；K 线必须走本地增量缓存（命中即 0 请求），不每天拉全量 |

## 三、违规处置

发现任一禁区被触碰 → **立即停止**，回报「哪一处、谁触发、影响范围、回滚方式」，等用户确认后再继续。禁止「先做了再补说明」。

## 四、已知待办（不要顺手做）

- 双调度：确认并卸载残留 launchd（需用户单独确认）。
- 15% 固定止盈与 V3 分类优化：仍只在 `/tmp` 只读测算，未经确认不得写进运行时。四条退出规则已落地（A-011），不属本待办。

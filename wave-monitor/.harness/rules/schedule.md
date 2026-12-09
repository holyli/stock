# 规则 · 定时任务列表

> 定时任务**只负责到点执行 `main.py` 一条命令**。任何阈值、市场时段、去重/幂等、下单规则都不写在 prompt 里；判定逻辑只在 `sell_rules.py` 与 `config.yaml`。

## 一、WorkBuddy automation（8 条，均 ACTIVE，工作日）

| 时点 | 命令 | 特有回报项 | id |
|---|---|---|---|
| 09:35 | `main.py --period daily --trade-only` | 补单：日线买卖点 + m60 撤单卖单重挂（无则「本轮无补单成交」） | `e90b4e02-cdba-4342-bbdf-ab1740f1c114` |
| 10:45 | `main.py --period m60` | 交易日判断行 | `4e3c47c0-a1e5-4ad0-b73a-8bef27fb89ee` |
| 11:45 | `main.py --period m60` | 交易日判断行 | `fb5f36c6-a19c-4c25-87ea-2f71efba8a35` |
| 14:15 | `main.py --period m60` | 交易日判断行 | `cfdd7265-12c9-43aa-bed1-b25b5af1ede8` |
| 14:50 | `main.py --period m60` | 风控卖出（无则「本轮无风控触发」） | `2e9cb951-7854-4190-b993-9d260e13777e` |
| 15:45 | `main.py --period m60` | 模拟成交（有则报） | `24806708-50d3-4d94-8227-4d5e59cf1066` |
| 16:45 | `main.py --period m60` | 无 | `9e39b2a3-4eae-47d4-b373-1eda50103089` |
| 18:30 | `main.py --period daily` | 交易日判断行 | `7543d985-c1bc-4cd9-9067-7fd9eff66b9d` |

**统一 prompt 模板**（8 条仅时点/命令/特有回报项不同）：执行一次扫描 → 原样回报指定日志行 → 休市只回「今日休市，已跳过」→ 报错或限频回报原文、不重试、不改代码配置、不运行其它脚本。所有条都含「扫描完成：推送 N 条，失败 M 项」。

> 2026-12-06 已清理：14:50 的「浮亏≥4%/≥6%」、15:45 的收盘时段说明、09:45 的补单/幂等解释、16:45/18:30 的去重说明等全部业务文字已删除。原始 8 条备份在 `/tmp/wave_automation_prompts_backup_20261206.md`。

另有 5 条 automation（`lynch-weekly` 系列、缠论全量决策）与**本仓库无关**，不要误改。

## 一·补 统一撮合心跳（launchd，每 5 分钟）

| Label | 命令 | 触发 | 状态 |
|---|---|---|---|
| `com.wave-monitor.matcher` | `main.py --match-only` | `StartInterval 300` | **plist 已就绪，沙箱无法 bootstrap，须用户终端执行** |

- 业务节奏在 `config.yaml` 的 `trade.match`：交易时间内、只要有未完成挂单，每 `interval_seconds`（默认 300s）撮一次。
- 撮合一律用实时价（`westock quote`）；**无挂单时进程立即退出、0 请求**。
- 它不取 K 线、不算指标、不推信号、不写净值快照——净值曲线仍只由扫描轮次产生。
- **成交后刷看板（防抖）**：本轮有真实成交时，重渲染看板并推腾讯文档；距上次推送不足 `board_push_debounce_seconds`（默认 60s）则跳过，合并极短时间内多笔成交。扫描轮有买卖点必刷、不受此防抖。详见 `board_push.push_board_throttled`。
- 装载命令：`bash /Users/holyli/stock/wave-monitor/load_matcher.sh`（脚本内含 provenance 清除重试 + bootstrap + 验证）。
- 卸载命令：`launchctl bootout gui/501/com.wave-monitor.matcher`。


## 二、残留 launchd（双调度隐患，未处理）

`config.yaml` 注释写「不使用 launchd」，但以下 4 个 plist 仍在 `~/Library/LaunchAgents/` 且 `launchctl print` 能查到服务定义：

| Label | 命令 | 触发时点（工作日） |
|---|---|---|
| `com.wave-monitor` | `main.py --once --period m60` | 10:33 / 11:33 / 14:03 / 15:05 / 15:10 |
| `com.wave-monitor.daily` | `main.py --once --period daily` | 18:30 |
| `.awake` / `.awake.pm` | `wake_guard.sh`（唤醒保活） | 09:25 / 18:25 |

日志实证 12-04 一天 34 次启动、两套时点并存（10:33 与 10:49、18:30:00 与 18:30:31）。服务当前 `runs=0 / not running` 属定时常态，是否仍按点触发需在下一交易日看 `logs/monitor.log` 确认。

**卸载属系统级改动，必须先经用户单独确认**：`launchctl bootout gui/501/<label>`。本仓库只用 `*.plist.template` 保留模板。

## 三、去重与并发（不在调度层）

| 机制 | 位置 |
|---|---|
| `StateStore.should_push`（按 bar_time 去重） | `state_store.py`，水位 `data/state.json` |
| `ScanLock` 并发锁 | `scan_lock.py` |
| 信号单幂等键 `symbol|period|bar_time|signal` | `trade_engine.on_signal` |
| 风控单幂等键 `symbol|RISK|date` | `trade_engine._risk_exits`（多轮会重复检查、撤单重挂；四条退出共用一槽） |

> 四条退出规则的时点：R2 / R3 / R4 **全时段**生效；R1 收盘前 30 分钟窗口为港股 15:30–16:00、A 股 14:30–15:00，实际落在 **14:50**（A 股）与 **15:45**（港股）两轮。R1 判定「所有股票持仓亏损≥4%」，A 股 T+1 冻结部分不可卖。定时时点未改。

## 四、改动纪律

- 改时点、rrule、命令或增删任务 → 属配置与调度领域，先出设计文档并等用户确认；改完核对 8 条列表与本文件一致。
- prompt 内**禁止**回写业务说明；需要说明规则时改 `config.yaml` 注释或 `sell_rules.py` 文档。
- 任何自动化触发的真实扫描会产生推送/看板/账本写入，验证请用 `--force` 或 `--dry` 并明确说明影响范围。

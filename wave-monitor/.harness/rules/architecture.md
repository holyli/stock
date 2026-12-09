# 规则 · 整体架构与工程结构

## 一、运行时数据流（单向）

```
调度（WorkBuddy automation / 残留 launchd）
  └─ main.py --period m60|daily [--trade-only]
       ├─ utils：交易日判断、配置加载、闭合校验
       ├─ fetcher.py + kline_cache.py：westock 批量取数 / 增量缓存（m60 与 daily 严格隔离）
       ├─ main.calculate(df, cfg, period, code=...)
       │    └─ indicator.compute_indicators(...)     纯指标列（ma7/ma13/KDJ/换手…）
       │         └─ sell_rules.signal_sell_mask(...) 唯一产出 sell 列的位置
       ├─ latest_signal() → BUY/SELL（买点优先）
       ├─ notifier.py（企微） / scan_log.py（扫描看板）/ state_store.py（去重水位）
       └─ trade_engine.TradeEngine
            ├─ on_signal(BUY/SELL) → 挂限价单（幂等、时段、二次校验）
            ├─ on_scan_end() → _risk_exits()
            │    └─ sell_rules.evaluate_risk(...) 唯一风控判定位置
            ├─ _match_open_orders() → broker/paper.py 撮合与费用
            └─ order_store.py → data/paper_*.jsonl 账本
```

**分层原则**：`indicator.py` 只产指标列；`sell_rules.py` 只回答「为什么卖」；`trade_engine.py` 只负责执行（取价、幂等、撤单重挂、提交）；`main.py` 只做编排。定时任务只负责「到点执行一条命令」，不含任何判定逻辑。

## 二、工程结构

| 路径 | 职责 | 备注 |
|---|---|---|
| `main.py` | 入口与编排，CLI `--period/--trade-only/--force/--backtest` | `calculate()` 签名含 `code=None`，改动需同步 mock |
| `indicator.py` | 纯指标计算 + 信号状态机 | 无 IO，便于单测复用 |
| `sell_rules.py` | **卖出规则唯一决策层**：`SellConfig` / `signal_sell_mask` / `SellDecision` / `evaluate_risk` | 新增卖点或止盈只改这里 |
| `trade_engine.py` | 模拟盘执行：下单、撮合、风控执行、报表驱动 | 判定已外移，本文件不再写 pnl 阈值 |
| `broker/base.py` | 券商抽象接口（`Broker` ABC）；`paper.py` 是唯一实现，将来接富途新增 `broker/futu.py` 同接口，`trade_engine`/`order_store` 不改 | |
| `broker/paper.py` | 撮合器、账户模型、费用（卖出印花税） | |
| `order_store.py` | jsonl 追加订单 + 状态覆盖账户 | 账本不可手改 |
| `fetcher.py` | westock 批量取数，akshare 降级 | 限频：分段、分批 ≤10 码、A/港不混批 |
| `kline_cache.py` / `warm_cache.py` | K 线缓存读写 / 新增标的预热 | 深度数据放 `data/deep_history/` 独立目录 |
| `utils.py` | 配置、日志、交易日、闭合校验、换手倍数、市场归属 | |
| `notifier.py` / `scan_log.py` / `state_store.py` / `scan_lock.py` | 推送 / 看板 / 去重 / 并发锁 | 都是纯展示或状态，不含判定 |
| `board_push.py` | 把看板刷上腾讯文档云端（`update_board.sh`）。两条路径：扫描轮由 `scan_log.record_run` 调 `push_board()`（有买卖点必刷、不受防抖）；matcher 成交由 `main._refresh_board_for_match` 调 `push_board_throttled()`（60s 防抖合并）。失败只记日志 | 纯展示，无重试 |
| `update_board.sh` / `launchd_fallback.sh` / `wake_guard.sh` | 看板上传脚本 / launchd 兜底（查 WorkBuddy 是否刚跑过）/ 唤醒保活 | launchd 兜底资产 |
| `paper_report.py` | 模拟盘统计（投入、盈亏、持仓），**无胜率字段** | |
| `backtest.py` | 历史回测导出 CSV，供截图对照 | |
| `tools/` | 离线评测与运维：`replay_recent.py`（回放）、`backtest_filter.py`（过滤器调参）、`warm_cache.py` 等 | 只读工具不得写账本；`--write` 只改 config 分类 |
| `tests/` | `unittest`，当前 **196 例** | `test_sell_rules.py` 逐位一致性基线；`test_exit_rules.py` 四条退出集成 |
| `config.yaml` / `config.example.yaml` | 生效配置 / 模板 | 分类名单是回测产物 |
| `*.plist.template` / `install.sh` / `wake_guard.sh` | 旧 launchd 调度资产（**残留，仍加载**） | 见 `schedule.md` |
| `data/` `logs/` `output/` | 运行时产物 | `.gitignore` 已排除 |

## 三、业务领域地图（代码开发技能按此分章节）

| # | 领域 | 主要文件 | 改动敏感点 |
|---|---|---|---|
| 1 | 信号与指标 | `indicator.py`、`sell_rules.py` | 逐位一致性、三种 signal_mode、买点/卖点不可混改 |
| 2 | 撮合与风控 | `trade_engine.py`、`broker/paper.py`、`order_store.py` | 幂等键、T+1、账本格式、费用 |
| 3 | 行情数据与缓存 | `fetcher.py`、`kline_cache.py`、`warm_cache.py` | 限频、分段、列名对齐、周期隔离 |
| 4 | 扫描编排与推送 | `main.py`、`notifier.py`、`scan_log.py`、`state_store.py`、`utils.py` | 去重水位、闭合校验、mock 签名 |
| 5 | 离线回测与评测 | `backtest.py`、`tools/*.py` | 只读、口径标注、`--dry` 隔离 |
| 6 | 配置与调度 | `config.yaml`、`config.example.yaml`、automation、plist | 阈值集中、prompt 只管执行 |

详细编码步骤见 `.harness/skills/02-development.md`。

## 四、依赖与边界

- Python 3.13，venv 内**没有 pytest**；第三方依赖见 `requirements.txt`，数据源 `~/.local/bin/westock`。
- `m60` 与 `daily` 两轮各自只取自己周期行情，`merge_cross_period: false`，禁止互相带取。
- 标的按 `symbols[].period` 单周期归属（2026-12-07 起全量显式）：`m60` 24 只 / `daily` 6 只；省略 `period` 仍按 `both` 兼容，但清单内不再使用。
- 所有阈值从 `config.yaml` 读取（经 `SellConfig` / `load_config`），禁止在运行时代码里写死数字。
- 代码禁区与强约束见 `constraints.md`。

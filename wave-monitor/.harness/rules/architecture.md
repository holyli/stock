# 规则 · 整体架构与工程结构

## 一、运行时数据流（单向）

```
调度（WorkBuddy automation / 残留 launchd）
  └─ main.py --period m60|daily [--trade-only]
       ├─ domains.common：交易日判断、配置加载、闭合校验
       ├─ domains.data_feed：westock 批量取数 / 增量缓存（m60 与 daily 严格隔离）
       ├─ main.calculate(df, cfg, period, code=...)
       │    └─ domains.signals.compute_indicators(...)     纯指标列（ma7/ma13/KDJ/换手…）
       │         └─ domains.risk_exit.signal_sell_mask(...) 唯一产出 sell 列的位置
       ├─ latest_signal() → BUY/SELL（买点优先）
       ├─ domains.notify（企微） / domains.dashboard（扫描看板）/ domains.common.state_store（去重水位）
       └─ domains.order_exec.TradeEngine
            ├─ on_signal(BUY/SELL) → 挂限价单（幂等、时段、二次校验）
            ├─ on_scan_end() → domains.risk_exit._risk_exits()
            │    └─ domains.risk_exit.evaluate_risk(...) 唯一风控判定位置
            ├─ _match_open_orders() → domains.matching（撮合与费用）
            └─ order_store.py → data/paper_*.jsonl 账本
```

**分层原则**：`signals.indicator` 只产指标列；`risk_exit.sell_rules` 只回答「为什么卖」；`order_exec.trade_engine` 只负责执行（取价、幂等、撤单重挂、提交）；`main.py` 只做编排。定时任务只负责「到点执行一条命令」，不含任何判定逻辑。

## 二、工程结构

**根目录只留**：`main.py`（编排）+ 配置文件 + 文档 + `domains/` + `tests/` + `tools/` + 运行时产物目录（`data/` `logs/` `output/`）。业务代码全部在 `domains/` 下按域组织。

| 路径 | 职责 | 备注 |
|---|---|---|
| `main.py` | 入口与编排，CLI `--period/--trade-only/--force/--backtest` | `calculate()` 签名含 `code=None`，改动需同步 mock |
| `domains/data_feed/` | ① 获取数据：`fetcher.py`、`kline_cache.py`、`warm_cache.py` | `api.py` 导出 `MarketFetcher`/`KlineCache` |
| `domains/signals/` | ②③ 买卖点生成 + 买点过滤：`indicator.py` | `api.py` 导出 `compute_indicators`/`latest_signal` |
| `domains/kdj_score/` | KDJ 金叉临近度打分（−10~+10，纯函数、只回溯；已接入买点过滤，分数由编排层传入） | `api.py` 导出 `score_at`/`score_series`/`load_score_config` |
| `domains/sar/` | 指定级别（m60/daily）的 Wilder 抛物线 SAR（纯函数、只回溯，不参与买卖点判定；供 `tools/sar_signal_table.py` 出交叉表） | `api.py` 导出 `sar_at`/`sar_series`/`load_sar_config` |
| `domains/candle_shadow/` | K 线上影线 / 下影线判定（显著影线口径，纯函数、只回溯，不参与买卖点判定） | `api.py` 导出 `shadow_at`/`shadow_series`/`load_shadow_config` |
| `domains/market_trend/` | 四大指数纯技术观察（收盘市场总结）：纯规则无打分，日线/周线本地增量缓存；内置 18:30 日线轮，不参与买卖点判定 | `api.py` 导出 `run_daily`/`board_block`/`load_config`/`INDICES` |
| `domains/risk_exit/` | ④ 风控卖点：`sell_rules.py`（判定）、`risk_engine.py`（执行） | `api.py` 导出 `evaluate_risk`/`signal_sell_mask` |
| `domains/order_exec/` | ⑤ 下单：`trade_engine.py`、`order_store.py`、`pending_signals.py` | `api.py` 导出 `TradeEngine`/`OrderStore`/`buy_qty` |
| `domains/matching/` | ⑥ 撮合交易：`fill_rules.py`、`matcher.py`、`broker/` | `api.py` 导出 `PaperBroker`/`judge_fill`/`run_matcher` |
| `domains/backfill/` | ⑦ 补单（实现仍在 order_exec，本域留扩展位） | |
| `domains/dashboard/` | ⑧ 生成看板：`scan_log.py`、`board_push.py` | `api.py` 导出 `render_board`/`push_board` |
| `domains/notify/` | 支撑·推送：`notifier.py` | `api.py` 导出 `Notifier` |
| `domains/common/` | 支撑·共享：`utils.py`、`state_store.py`、`scan_lock.py`、`paper_report.py` | `api.py` 导出 `load_config`/`StateStore`/`ScanLock` |
| `domains/config/` | 支撑·配置中心：`server.py`（本地 HTTP）、`store.py`（定点写回/版本）、`schema.py`（元数据）、`page.html` | `api.py` 导出 `build_schema`/`read_config`/`apply_changes`/`history`/`rollback_to`/`serve` |
| `tools/` | 离线评测与运维：`replay_recent.py`、`backtest_filter.py`、`backtest.py`、`sar_signal_table.py`（买卖点×日线SAR交叉表，只读缓存、只写 `output/` 新 HTML；`--no-buy-filter` 可只看不过滤买点，卖点口径不变）等 | 只读工具不得写账本 |
| `tests/` | `unittest`，当前 **323 例** | 基线随重构更新 |
| `config.yaml` / `config.example.yaml` | 生效配置 / 模板 | 分类名单是回测产物 |
| `data/` `logs/` `output/` | 运行时产物 | `.gitignore` 已排除 |

## 三、业务领域地图（代码开发技能按此分章节）

| # | 领域 | 目录 | 改动敏感点 |
|---|---|---|---|
| 1 | 信号与指标 | `domains/signals/` | 逐位一致性、三种 signal_mode、买点/卖点不可混改 |
| 2 | 撮合与风控 | `domains/matching/`、`domains/risk_exit/` | 幂等键、T+1、账本格式、费用 |
| 3 | 行情数据与缓存 | `domains/data_feed/` | 限频、分段、列名对齐、周期隔离 |
| 4 | 扫描编排与推送 | `main.py`、`domains/notify/`、`domains/dashboard/`、`domains/common/` | 去重水位、闭合校验、mock 签名 |
| 5 | 离线回测与评测 | `tools/` | 只读、口径标注、`--dry` 隔离 |
| 6 | 配置与调度 | `config.yaml`、`domains/config/`、automation、plist | 阈值集中、prompt 只管执行；配置中心仅开放 symbols.mode 与阈值编辑，写回保注释+版本回滚 |

## 三·补 域间接口契约（2026-12-09 新增）

- **跨域调用优先走 `domains/<域>/api.py`**（或经 `domains/<域>/__init__.py` re-export）。
- **例外（因循环依赖）**：域间**下层依赖**（如 `order_exec.trade_engine` 依赖 `matching`/`common`/`notify`/`risk_exit` 的实现、`common.paper_report` 依赖 `matching`/`order_exec`）可用**完整模块路径**（`from domains.X.Y import`），但必须保持依赖方向无环，且**禁止 import 对方域实现文件造成环**。
- **判断标准**：`main.py`（编排）、`tools/`、`tests/` 一律走 api；域内实现文件之间用完整路径；跨域下层依赖用完整路径（无环前提下）。
- 每个 `api.py` 只导出该域公共函数/类；域内实现文件不对外。
- 改接口签名 → 同步更新所有调用方 api 引用 + 域 `README.md` 的接口段。
- **新增代码必须进对应 `domains/<域>/`**，禁止根目录平铺或跨域。

详细编码步骤见 `.harness/skills/02-development.md`。

## 四、依赖与边界

- Python 3.13，venv 内**没有 pytest**；第三方依赖见 `requirements.txt`，数据源 `~/.local/bin/westock`。
- `m60` 与 `daily` 两轮各自只取自己周期行情，`merge_cross_period: false`，禁止互相带取。
- 标的按 `symbols[].period` 单周期归属（2026-12-07 起全量显式）：`m60` 24 只 / `daily` 6 只；省略 `period` 仍按 `both` 兼容，但清单内不再使用。
- 所有阈值从 `config.yaml` 读取（经 `SellConfig` / `load_config`），禁止在运行时代码里写死数字。
- 代码禁区与强约束见 `constraints.md`。

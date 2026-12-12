# 波段助手买点监控

A 股 / 港股波段信号监控 + 本地模拟盘。在 60 分钟与日线两个周期计算买卖点，命中时推送企业微信群机器人，并可选地驱动一个不接券商的模拟账户自动下单。

> 开发约束入口见 [`AGENTS.md`](AGENTS.md)：改代码前先出设计文档并等确认、改后自动跑单测；四层规范（知识库 / 规则 / 技能 / 变更记录）在 `.harness/`。

> 指标口径复刻自同花顺「波段助手」的行为特征，但其乘数从未公开，本实现为「行为等效、参数可调」的近似版，不保证与其 B/S 点完全一致。仅供技术参考，不构成投资建议。

## 1. 信号规则（当前生效）

两个周期统一用 `ma7` 口径：

```
买点 = 收盘上穿 MA7  AND  换手 ≥ 1.0×近 20 根中位  AND  前一根不是卖点
卖点 = 收盘跌破 MA7  AND  换手 ≥ 1.0×近 20 根中位
```

> 为什么不是「MA7/MA13 金叉」：早期用金叉口径时，卖点准、买点几乎全错。逐根核对截图后发现同花顺的「买」标记是**价格收复快线 MA7**（蓝柱翻橙那根），而非均线金叉。换过来后买点召回才正常。

买点还要过这些过滤：

| 开关 | 当前值 | 含义 | 实证 |
|---|---|---|---|
| `kdj_d_max` | **36** | KDJ 的 D < 36 | 砍掉的 D≥36 买点后 5 根 −1.98%、胜率 34%；保留组 +1.94%、55% |
| `buy_close_pos_min` | **0.6** | 收盘须在当根振幅上部 40% 以上 | 2026-12-04 中际旭创假突破：收盘在振幅下 9% 却出买点 |
| `ma7_max_dev_pct` | **0.0（关闭）** | 收盘价不超过 MA7 上方 N% | 设 2.0 时胜率 50%→56%，但信号过稀，暂关；代码保留，出现「追高被套」时改回 2.0 |

> 历史上的买点 MACD 绿柱过滤（收缩比/峰值/相对高度及其 A/B/C 分层）已于 2026-12-09 全部移除。

另有一个**只提示不过滤**的开关 `ma7_dev_warn_pct: 2.0`：买点偏离 MA7 超过 2% 时——

- 企微推送里多一行 `⚠ 已站上快线 +x.xx%，超过 2% 追高阈值，注意回撤风险`
- 扫描看板的买卖点标签后跟一个橙色小标记 `⚠+x.x%`（悬停显示精确偏离）

两处都只是提醒，不会拦掉这个买点。

## 2. 模拟盘（paper trading）

不接任何券商，本地撮合。开关 `trade.enabled`，关闭后完全不影响推送。

| 项 | 规则 |
|---|---|
| 本金 | **不设上限**，买入不校验资金。投入 = 累计买入（只增不减）；盈亏 = 持仓市值 + 卖出回笼 − 投入 |
| 标的 | `symbols: []` 表示全部监测标的 |
| 买价 | `min(实时价 × 1.002, 信号价 × 1.01)` |
| 卖价 | `实时价 × 0.998`（**无下限**，保证止损卖得掉） |
| 手数 | 一手金额 > 4 万则只买一手；否则按整手加码到 **不超过** 4 万（2026-12-09 改，向下取整） |
| 撮合 | 1 分钟线回溯，从下单时刻起找**最早触及时点**；收盘仍未触及才撤单 |
| 二次校验 | 下单前重拉该根 K 线，收盘价偏离 > 0.1% 判定数据未定稿，放弃信号 |
| 持仓退出 | 优先级 **R2** 累计亏损 ≥6% ＞ **R1** 收盘前 30 分钟持仓亏损 ≥4%（所有股票，含 A 股）＞ **R4** 自买点后高点回撤 ≥8% ＞ **R3** 满 5 个交易日收益 <3%；只卖 `available`。判定见 `sell_rules.py` / 阈值见 `config.yaml` 的 `sell_rules` |
| 下单时段 | A 股 09:30–15:00、港股 09:30–16:00；其余轮次只推送 |

退出依赖持仓新增的 `buy_date`（最近买点日）与 `peak_price`（买点后最高价）：买入/加仓时重置，老账本缺字段时 R3/R4 不触发。**MA7 穿越卖点仍独立于以上四条**。

## 3. 定时任务

| 时间 | 任务 | 周期 | 下单 |
|---|---|---|---|
| 09:45 | 补单（`--trade-only`，昨收信号次日执行） | 60m | ✅ |
| 10:45 / 11:45 / 14:15 | 波段扫描 | 60m | ✅ |
| 14:50 | 收盘前扫描（风控轮） | 60m | ✅ |
| 15:45 | 港股尾盘扫描 | 60m | 仅港股 |
| 16:45 | 收盘扫描 | 60m | ❌ |
| 18:30 | 日线扫描 | 日线 | ❌ |

`--trade-only` 跳过推送与去重水位，只把信号交给交易引擎，靠幂等键防重复下单。

> 收盘后的轮次（16:45 / 18:30）不在下单时段内，信号只推送。次日 09:45 会用同一根 K 线补下单——回测 78 个日线买点，按 +1% 限价有 95% 能在次日日内成交。

## 4. 安装

```bash
cd /Users/holyli/stock/wave-monitor
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml   # 若已存在则跳过
```

数据源依赖 `~/.local/bin/westock` CLI。推送需要在 `~/.env` 写入 `WECOM_WEBHOOK_KEY`。

## 5. 配置

顶层分组：`general` / `fetch` / `buy_filter`（买点过滤）/ `sell_rules`（风控 R1–R4）/ `backfill`（补单）/ `trade` / `kdj_score` / `periods` / `dedup` / `notify` / `symbols`。阈值集中在 `config.yaml`，判定逻辑见对应域。

```yaml
buy_filter:                   # 买点过滤（原 indicator；条件为 AND，页面可拖拽排序）
  signal_mode: ma7            # cross / state / ma7，按周期可覆盖
  kdj_d_max: 36               # 买点要求 D < 36；0 = 关闭
  ma7_max_dev_pct: 0.0        # 追高过滤，已验证但暂未启用
  turnover_rel_min: 1.0       # 相对换手门（近 20 根中位倍数）
sell_rules:                   # 四条退出规则（原 trade.risk），优先级见 sell_rules.py
  stop_loss_pct: 6.0          # R2
  preclose_stop_pct: 4.0      # R1（所有股票收盘前 30 分钟，持仓亏损 ≥4%）
  time_exit_days: 5           # R3
  trail_drawdown_pct: 8.0     # R4
backfill:                     # 补单策略（外置原硬编码）
  m60_buy: false
  m60_sell: true
  daily_buy: true
  daily_sell: true
  bypass_window: true
symbols:
  - code: "hk00700"
    name: "腾讯集团"
    period: "m60"
    mode: trade              # trade=参与交易；observe=仅观察（不推送/不下单，看板单列涨跌）
```

**配置中心（网页编辑）**：先设口令 `.venv/bin/python -m domains.config.server --set-password`，再由 launchd 常驻（`com.wave-monitor.config`）；浏览器打开 `http://127.0.0.1:8765`（或 cloudflared 固定域名）登录后使用。改动下一轮扫描自动生效；仅 `symbols.mode` 可编辑，code/name/period 与密钥只读；每次保存生成版本，支持查看 diff 与一键回滚。看板右上角「设置」按钮直达。服务有口令鉴权（会话 2h + CSRF），未设口令拒绝启动（详见 `domains/config/README.md`）。

## 6. 常用命令

```bash
.venv/bin/python main.py --period m60          # 跑 60 分钟扫描
.venv/bin/python main.py --period daily        # 跑日线扫描
.venv/bin/python main.py --trade-only          # 只下单不推送（补单用）
.venv/bin/python main.py --force               # 忽略去重，验证用
.venv/bin/python main.py --backtest --code 300750 --period m60
.venv/bin/python -m unittest discover -s tests # 跑单测
```

## 7. 运行机制与风险

**数据时点**：m60 收线后数据源仍在补写——实测 11:33 取到 `474.06/88685`、11:42 变 `470.50/127979`，约 13 分钟才稳定。所以扫描时点统一放在收线 15 分钟后，并在下单前做二次校验。

**撮合延迟**：撮合发生在每次定时任务扫描时（不是实时）。成交价与成交时间按 1 分钟线回溯取真实值，但「发现已成交」最晚要等到下一轮。

**T+1**：A 股当日买入不可当日卖出；所有退出只卖 `available`，R1 因只限港股（T+0）不受此限。

**信号稀疏**：四层过滤后 17 只标的约每只每两月一次买点，模拟盘会长期空仓，这是过滤的必然代价。

**限流**：westock 有服务限频，短时间反复请求会被挡。增量缓存 + 批量请求是常态做法。

## 8. 调参：过滤器回测

加或调一个买点过滤时，直接用现成脚本，不要再临时写 pandas：

```bash
# 看有哪些维度
python tools/backtest_filter.py --list

# 单阈值：评估「偏离 MA7 > 2% 就剔除」
python tools/backtest_filter.py --dim ma7_dev --at 2.0

# 阈值扫描
python tools/backtest_filter.py --dim kdj_d --range 30,50,2

# 回测原始买点（忽略现有全部过滤）
python tools/backtest_filter.py --dim kdj_d --at 36 --no-base-filter
```

输出固定三列对比：保留组 / 砍掉组的样本数、后 N 根收益、胜率，并标出哪一档最优。

> 脚本会自动把「正在评估的维度」从基础配置里摘掉——否则就是在已被它过滤过的样本上再扫一遍，结论会完全失真。

可用维度：`kdj_d`、`kdj_j`、`ma7_dev`、`close_pos`、`turnover_rel`。加新维度只需在 `DIMS` 里补一条 getter。

## 9. 文件说明

代码按**业务域**组织在 `domains/<域>/`，每域一个 `api.py` 导出公共接口（跨域只走 api），一个 `README.md` 记录业务逻辑。根目录只留 `main.py` 编排。

| 目录 / 文件 | 职责 |
|---|---|
| `main.py` | 入口：取数 → 判交易日 → 算信号 → 推送 → 驱动交易 |
| `domains/data_feed/` | 获取数据：`fetcher.py`（westock 批量 + 增量缓存，降级 akshare）、`kline_cache.py`、`warm_cache.py` |
| `domains/signals/` | 买卖点生成 + 买点过滤：`indicator.py`（MA7/MA13、KDJ、信号状态机） |
| `domains/risk_exit/` | 风控卖点：`sell_rules.py`（**卖出唯一决策层**：信号卖点掩码 + 四条持仓退出判定 + 阈值加载）、`risk_engine.py`（风控执行） |
| `domains/order_exec/` | 下单：`trade_engine.py`（下单、二次校验、挂单、补单）、`order_store.py`（订单与账户账本，jsonl 追加 + 状态覆盖）、`pending_signals.py` |
| `domains/matching/` | 撮合交易：`matcher.py`（统一每 5 分钟实时价撮合 `run_matcher`、撤单重挂）、`fill_rules.py`（限价/成交判定）、`broker/`（`base.py` 券商抽象接口、`paper.py` 唯一实现，持仓含买点日/峰值） |
| `domains/backfill/` | 补单（实现仍在 `order_exec`，本域留扩展位） |
| `domains/dashboard/` | 生成看板：`scan_log.py`（`output/扫描看板.html`）、`board_push.py`（刷腾讯文档，`update_board.sh`；matcher 成交后走 `push_board_throttled` 60s 防抖） |
| `domains/notify/` | 企微推送：`notifier.py` |
| `domains/common/` | 共享工具/状态/统计：`utils.py`（交易日、闭合校验、换手倍数）、`state_store.py`（去重）、`scan_lock.py`（并发锁）、`paper_report.py`（模拟盘统计） |
| `domains/config/` | 配置中心：`server.py`（本地 HTTP）、`store.py`（定点写回+版本回滚）、`schema.py`（元数据）、`page.html` |
| `tools/` | 标定与可视化脚本；`backtest_filter.py` 是过滤器回测入口（见下） |

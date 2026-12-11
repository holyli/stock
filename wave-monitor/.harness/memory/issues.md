# 记忆 · 问题回溯索引

> 目的：下次遇到同类现象，先看这里拿到根因与定位命令，不必通读代码。格式：现象 → 根因 → 定位 → 修复 → 防复发。

| # | 现象 | 根因 | 定位 / 修复 |
|---|---|---|---|
| 1 | 18:30 定时日线扫描报 `name 'ind_cfg' is not defined` | `main._scan()` 里局部变量作用域缺失 | `main.py` 加 `ind_cfg = cfg.get("indicator", {}) or {}`；用 `--force` 验证。**防复发**：`skills/02-development.md` 领域 4 第 1 步 |
| 2 | `backtest.py` 在 601318 12-04 15:00 产出假买点 | 漏传 `macd_green_shrink`（实际 `macd_shrink=0.85 > 0.35`） | 对比主链路 `calculate()` 传参。**已失效**：MACD 过滤 2026-12-09 整体移除 |
| 3 | 扫描看板时间戳全是 23:59 | 回放脚本按「天」聚合写盘，未分时点 | `replay_recent.py` 改为按信号 bar_time 分轮（m60 用自身时点、daily 归 18:30） |
| 4 | `--dry` 回放仍写真实账户 | 首版仍调用 `apply_fill` | 改 `tempfile.TemporaryDirectory()` + 独立 `OrderStore(data_dir=...)`。**防复发**：`constraints.md` 禁区 1、领域 5 第 1 步 |
| 5 | `side.value` AttributeError | `side` 在回放链路里是字符串不是枚举 | 直接用字符串。**防复发**：领域 2 改动前核对执行层数据类型 |
| 6 | `auto_tier.py` 报 f-string 语法错误 | 在 f-string 表达式里写了赋值（`A{n=int(...)}`） | 改为预先计算变量。**已失效**：auto_tier 2026-12-09 移除 |
| 7 | `--write` 后 `config.yaml` 出现重复 `A_no_filter` 键 | 追加而非替换 | 恢复 `/tmp/config_before_autotier.yaml`，改为按缩进整块替换。**已失效**：auto_tier 2026-12-09 移除 |
| 8 | 深度取数行数被截断 / 字段全是 `-` | `fetcher.bars=120` 截断；`_parse_table` 第三参传了裸代码；A 股港股混批按 A 股列布局渲染 | 分别改为 `bars=2000`、`{wcode: code}` 映射、拆批。**防复发**：领域 3 第 2~4 步 |
| 9 | `错误: 一次最多查询 10 个代码` / 429 限频 | 前者是参数校验不是限频，加 sleep 无效；后者是请求过密 | 按 ≤10 码拆批、5 年分段、整月区间；失败即停改为补取 |
| 10 | 选择性豁免后单测失败：`mock calculate() got unexpected keyword 'code'` | `calculate` 改签名但 mock 未同步 | 改 `lambda df, cfg, period, code=None: ...`。**防复发**：`coding.md` 第六节、领域 4 第 4 步 |
| 11 | 「胜率 59.8%」与「按系统执行 38.7%」打架 | 前者是买点后 5 根收盘的方向胜率，后者是持有到卖点平仓的交易胜率 | 四种口径对照见 `knowledge/domain.md`；报告必须标注口径。**已失效**：MACD 分类 2026-12-09 整体移除 |
| 12 | 以为「当日收盘下挫」是卖点规则 | 只是 MA7 下穿的统计伴随（daily 98.8% 卖点当根下跌，但仍有 26 个上涨根出卖点） | 代码里无此条件；`rules/architecture.md` 与 `sell_rules.py` 文档为准 |
| 13 | 以为定时任务里有卖点/止损逻辑 | 8 条 automation 只有命令与回报格式；14:50 的「浮亏≥4%/6%」只是给人看的说明文字 | 阈值在 `config.yaml trade.risk`，判定在 `sell_rules.evaluate_risk()`；12-06 已清掉全部业务说明 |
| 14 | `CONTEXT.md` / `PLAN.md` 与现状不符（写 akshare 为主、launchd 优先、系数待调） | 早期需求文档未随实现更新 | **不重写正文**，只在 `CHANGELOG.md` 与本文件标注；以代码和 `config.yaml` 为准 |
| 15 | 同一根 K 线被扫两次、18:30 撞车 | 旧 launchd 4 个 plist 仍加载，与 8 条 automation 双调度 | `StateStore.should_push` / `ScanLock` 兜住重复推送，但多跑一轮全量行情；卸载需用户确认，见 `rules/schedule.md` |
| 16 | 30 只全池分层买点 +8%，但原 17 只净收缩 6.1% | 优化器约束的是全池买点数，跨标的补贴掩盖了老标的被 B 档砍掉 35% 买点 | 按子集单独复核后把宁德/寒武纪/阅文改回 C。**已失效**：MACD 分类 2026-12-09 整体移除 |

| 17 | 四条退出规则与旧 6%/4% 并存会争用 `symbol|RISK|date` | 同一天先触发者挡住后续重挂 | 选「替换并统一」；且**幂等键不加 source 后缀**——否则首轮 stop 挂单、次轮变 trail 会绕过同一槽产生两张卖单，见 `decisions.md` A-011 |
| 18 | 10:45 的 m60 轮次延到 10:58 才跑，`logs/awake.out.log` 把交易日误判为「非交易日，不保活」 | 2026-12-09 域重构把 `utils.py` 移进 `domains/common/`，`wake_guard.sh:29` 仍 `from utils import trading_day_status` → ModuleNotFoundError → 恒走 else 分支、caffeinate 从未启动，机器可睡眠 | 定位：`bash -x wake_guard.sh` 或直接执行其 heredoc 得到 ModuleNotFoundError；修复：改从 `domains.common.api` 导入（A-017），`tests/test_wake_guard.py` 3 例。防复发：脚本内嵌 Python 也纳入单测；迁移/移动模块后 grep 全仓旧路径（`grep -rn "from utils import" --include=*.sh .`） |

## 排查起手式

```bash
cd /Users/holyli/stock/wave-monitor
git log --oneline -20 -- <文件>        # 找改动背景
grep -n "命中 SELL\|风控卖出\|模拟成交" logs/*.log | tail -20   # 区分信号层 / 执行层
.venv/bin/python -m unittest discover -s tests -q                # 先确认基线未坏
```

# 技能 02 · 代码开发（按业务领域执行）

> **输入只能是已确认的设计文档**。本节步骤按 `rules/architecture.md` 的 6 个业务领域逐一定义；执行时只选被勾选的领域，不改范围外文件。

## 通用步骤（所有领域共用）

0. **新代码进域**：新增/改动一律落在对应 `domains/<域>/`；跨域调用只 import 对方 `api.py`，禁止 import 域内实现文件（见 `rules/architecture.md` 三·补）。
1. 重读设计文档的「改动点 / 风险 / 验收标准」，把每个 `<文件:位置>` 变成待办项。
2. 备份将改文件到 `/tmp/<主题>_backup_<日期>/`；确认工作区历史未提交改动不属于本任务，绝不顺手提交。
3. 按领域章节顺序编码，**每改完一个文件立即记录行为是否变化**。
4. 阈值一律走 `config.yaml` + `SellConfig` / `load_config()`，禁止写死数字。
5. 改公开函数签名时全局搜索调用点与 mock，同步修改。
6. 发现设计文档未覆盖的问题 → 停下回报，不自行扩大范围。
7. 编码完成输出改动清单，进入 `03-unittest.md`。

---

## 领域 1 · 信号与指标（`domains/signals/indicator.py`、`domains/risk_exit/sell_rules.py`）

**改动前核对**：当前 `signal_mode_by_period` 两周期都是 `ma7`；`ma7` 模式下 rho/ratio/ma13 是展示用死参数；卖点判定唯一入口是 `sell_rules.signal_sell_mask()`。

**编写步骤**
1. 从设计文档取规则表达式，先写清**触发指标、阈值、与 MA7 卖点的关系（并列 OR / 附加确认）、是否分周期分档**。
2. 卖点规则 → 只在 `signal_sell_mask()` 加分支；指标列 → 只在 `compute_indicators()` 内追加并登记 `STANDARD_COLUMNS`。
3. 新增配置项：`config.yaml` + `config.example.yaml` 同步；`SellConfig.from_config()` 加字段并给 fallback 默认值（缺失时行为与旧版一致）。
4. 所有布尔列用 `.fillna(False).astype(bool)`；`shift` 填充值、`>` 与 `>=` 边界照旧（MA7 用严格大于，`close == ma7` 算失守）。
5. 若新增列影响 `latest_signal()` 的 warm-up（ma7/ma13/ratio 非 NaN，前 12 根无信号），在设计文档里显式说明。
6. 只改买点的过滤（KDJ/换手）时，确认 `backtest.py` 与主链路 `calculate()` 传参同步，别漏 `code=`。
7. 在 `tests/test_sell_rules.py` 或 `test_indicator.py` 写「内联旧公式 vs 新函数」逐位对照。
8. **自测点**：30 只 × m60/daily × 三种 signal_mode 的 buy/sell/cross_down/hold/state 逐列比对，要求 0 差异（行为不变时）。

**常见坑**：忘传 `code=` 导致档位失效；NaN 暖机期误产信号；把「收盘下挫」误当现有规则；改 `main.calculate()` 签名漏同步 `tests/test_scan_payload.py` 的 mock。

---

## 领域 2 · 撮合与风控（`domains/order_exec/trade_engine.py`、`domains/matching/`、`domains/risk_exit/`）

**改动前核对**：`_risk_exits()` 只做执行，判定在 `sell_rules.evaluate_risk()`；幂等键 `symbol|RISK|date`；`pos.available` 受 T+1 限制。撮合逻辑在 `matching/matcher.py`（模块级函数，参数 `eng`，内部经 `eng.xxx` 访问引擎——这样测试对 `eng._after_close` 等实例属性的打桩仍命中）；风控执行在 `risk_exit/risk_engine.py`（同样 `eng` 参数）。实盘与重放共用 `matching`/`order_exec.buy_qty`。

**编写步骤**
1. 判定类改动 → 在 `evaluate_risk()` 追加 `elif` 分支，返回 `SellDecision(reason=...)`；执行类改动 → 只动 `_risk_exits()` 的取价 / 幂等 / 撤单重挂 / 提交段。
2. 阈值进 `SellConfig`（`trade.risk` 段），`config.example.yaml` 同步；fallback 保证旧配置可读。
3. 持仓字段 `buy_date` / `peak_price` 已落地（`broker/__init__.py` 定义、`paper.apply_fill` 买入加仓重置、`order_store.recover` 重建、`trade_engine._risk_exits` 每轮更新峰值并回填）；新增同类字段按此顺序改，老账本缺值须默认不触发新规则。
4. 四条退出规则是**替换**旧风控，共用 `symbol|RISK|date` 一槽；`SellDecision.source` 只用于 reason 与排查。不要给 key 加 source 后缀，否则同日来源切换会产生两张卖单。
5. 涉及价格时确认用实时价 `live` 而非滞后的 `pos.last_price`；挂单价、让价、滑点封顶、二次校验 drift 保持原逻辑。
6. 撮合与费用改动同步 `broker/paper.py`（卖出印花税）与 `paper_report.py` 统计口径。
7. 测试用 `tempfile.TemporaryDirectory()` + 独立 `OrderStore`，覆盖 T+1、preclose 窗口（A/港 `market_of`）、BUY 抑制、边界值。
8. **自测点**：风控判定网格（价格/成本/持仓/available/本轮信号/窗口/当日买入价）与改前逐位一致，reason 文案与卖出股数也要一致。

**常见坑**：直接手改 `data/` 账本；`dry_run` 分支漏掉；港股窗口用 A 股时间；reason 文案变化导致定时回报行不匹配。

---

## 领域 3 · 行情数据与缓存（`domains/data_feed/fetcher.py`、`kline_cache.py`、`warm_cache.py`）

**改动前核对**：westock 有限频；长区间静默截断；批量最多 10 码且 A 股港股不可混批；balance 列集合随年份变。

**编写步骤**
1. 明确取数边界（代码、周期、起止），长区间按 **5 年一段**取后合并，月末用整月区间 `--start YYYY-MM-01 --end YYYY-MM-31`（精确日可能返回空）。
2. 年 K 只回溯到 2017 → 年末收盘一律走**月 K**；设置 `fetcher.bars` 足够大（深度评测用 2000），别被默认 120 截断。
3. 批量取数按 ≤10 码拆批，A 股批与港股批分开；限频用分批/分段解决，不用 `sleep` 死循环重试。
4. 解析结果按**表头名对齐**列（不同年份列集合不同），`_parse_table` 第三个参数是 `{wcode: code}` 映射，不是裸代码字符串。
5. 深度历史写 `data/deep_history/`，不覆盖日常缓存；核对每只截止日期与行数，异常（返回旧区间）要重取。
6. 新增标的后调用 `warm_cache.py` 预热，再进入分类评测。
7. mock CLI 输出写测试：限频、空返回、列名变化、段落合并顺序。
8. **自测点**：30 只全量取回、截止日期一致、无渲染错列。

**常见坑**：一次传 >10 码报参数校验错误（不是限频，加 sleep 无效）；A 股港股混批导致港股行按 A 股列布局渲染成 `-`。

---

## 领域 4 · 扫描编排与推送（`main.py`、`domains/notify/`、`domains/dashboard/`、`domains/common/`）

**改动前核对**：编排顺序 取数 → 闭合校验 → `calculate(df, cfg, period, code=code)` → `latest_signal` → 去重/推送 → `on_signal` → `on_scan_end`；两周期严格隔离。

**编写步骤**
1. 改 `calculate()` 时同时改主链路与回放链路的调用，检查 `ind_cfg = cfg.get("indicator", {}) or {}` 等局部变量作用域。
2. 保持 `validate_last_bar` / `is_today_bar` / `StateStore.should_push` / `ScanLock` 的调用位置；周期隔离与 `merge_cross_period: false` 不得改。
3. 日志行是 automation prompt 的回报依据，格式改动必须同步 `rules/schedule.md` 与 8 条 prompt。
4. 同步 `tests/test_scan_payload.py` 的 mock 签名（`lambda df, cfg, period, code=None: ...`）与 `test_period_isolation.py`。
5. 新增推送字段要同时考虑 `notifier.py` 与 `scan_log.py` 看板，不重复实现格式化。
6. 验证用 `--force` 或 `--dry`，明确说明是否会产生真实推送/看板/账本写入。
7. **自测点**：同一区间回放，信号与日志逐条对比；休市、限频、单标的失败三种异常路径各跑一次。

**常见坑**：`ind_cfg` 未定义导致 18:30 日线扫描崩；把 m60 轮次带上日线行情；推送去重水位被 `--trade-only` 误改。

---

## 领域 5 · 离线回测与评测（`tools/backtest.py`、`tools/*.py`）

**改动前核对**：只读工具不得写账本看板；口径是 `fwd=5` 信号质量胜率。

**编写步骤**
1. **方案未确认阶段**：脚本放 `/tmp`，不进项目、不动 `config.yaml` / skill / 账本看板。
2. 脚本开头写死口径：`fwd`、`big`、`micro`、周期是否混算、`i<30` 剔除、末尾不足处理；结论必须标注口径。
3. 数据收集 `collect()` 与优化 `optimize()` 分离；报告字段固定为 买点 / 胜率 / 大赢家 / 平均收益 / 亏损买点 / 错过大赢家 / 买点相对基线比例。
4. 硬约束（买点 ≥ 基线×80%、胜率下限、样本数下限）写成可传参并可打印 PASS/FAIL，禁止手填结论。
5. **自测点**：同一份样本复算，输出与上一版可复现；`--dry` 不落盘。

**常见坑**：`--dry` 仍 `apply_fill` 写真实账户；f-string 内写赋值表达式；`--write` 生成重复 YAML 键；把交易口径胜率当成 55% 下限的输入。

---

## 领域 6 · 配置与调度（`config.yaml`、`config.example.yaml`、automation、plist）

**改动前核对**：8 条 automation prompt 已统一为「只管执行」；4 个旧 launchd 仍加载。

**编写步骤**
1. 先判断是**改值**、**改注释**还是**改结构**；纯注释改动须保证非注释行 diff 为 0。
2. 改值 → 同步 `config.example.yaml`、`README.md` 配置段；改键 → 同步所有 `cfg.get` 读取点与 `SellConfig.from_config()` fallback。
3. 标的池名单是静态配置，非经用户确认不得手改（添加标的 skill 已于 2026-12-09 移除）。
4. 改定时任务时点/命令 → 同步 `rules/schedule.md` 的 8 条表格；prompt 内禁止回写阈值与判定说明。
5. launchd 相关改动（加载/卸载/时点）单独向用户确认，禁止顺手清理；模板文件与 `~/Library/LaunchAgents/` 的实体分开说明。
6. 每次改完 `yaml.safe_load` 校验：键唯一、阈值类型正确。
7. **自测点**：非注释行 diff、8 条 prompt 复核、配置文件可加载、196 例单测。

**常见坑**：注释里写「不使用 launchd」但系统里仍加载；改了阈值却没改 `config.example.yaml`；把回测结论当阈值手填进配置。

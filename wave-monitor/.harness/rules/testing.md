# 规则 · 单元测试

> 强约束：**任何代码修改后自动跑全量单测**，结果写进任务输出；未全绿不得进入提交与变更记录环节。

## 一、基线

```bash
cd /Users/holyli/stock/wave-monitor
.venv/bin/python -m unittest discover -s tests -q
```

- 框架：`unittest`（venv **未安装 pytest**，禁止改用 pytest / 临时 pip 安装）。
- 当前基线：**196 tests OK**。数量变化要在输出里说明原因。
- 现有用例：`test_indicator.py`、`test_trade.py`、`test_utils.py`、`test_batch_fetch.py`、`test_period_isolation.py`、`test_paper_report.py`、`test_scan_payload.py`、`test_sell_rules.py`、`test_exit_rules.py`。

## 二、写测试的规矩

| 场景 | 要求 |
|---|---|
| 新增/改指标公式 | 合成 K 线覆盖：边界值、NaN warm-up、shift 填充、上下穿当根；与旧公式逐位比对 |
| 新增/改卖出规则 | `test_sell_rules.py` 风格：三种 signal_mode 的掩码 + 风控触发/边界/BUY 抑制/T+1 文案/配置 fallback |
| 改 `main.calculate()` 签名 | 同步所有 mock（如 `lambda df, cfg, period, code=None: ...`） |
| 改撮合/账本 | 用 `tempfile.TemporaryDirectory()` + 独立 `OrderStore(data_dir=...)`，禁止碰 `data/` 真实账本 |
| 改取数 | mock CLI 输出，覆盖限频、空返回、列名随年份变化的对齐 |
| 改配置加载 | 覆盖缺失键、None、类型异常时的 fallback 与旧行为一致 |

- 用例名写清「条件_预期」，断言写具体值，禁止只断言「不抛异常」。
- **禁止修改期望值或删用例来让测试变绿**；若行为确实要变，必须在设计文档里列为「预期行为变化」并同步更新测试。

## 三、验收层次

1. **单测**：全量 `unittest` 全绿。
2. **冒烟**：`py_compile` + `import main, indicator, trade_engine, sell_rules, backtest` + 相关 `tools/*.py --help`。
3. **行为不变类改动**（重构、抽层、参数搬家）：必须做**逐位一致性**验收——改前原件与改后同输入逐列/逐格比对，输出「比对组数 / 差异数」，要求 **0 差异**。参考本次 `sell_rules.py` 重构的 180 组卖点列 + 3240 组风控判定零差异。
4. **信号类改动**：用 `tools/replay_recent.py --dry` 回放同一区间，买卖点日志逐条对比；只读，不得写账本看板。
5. **配置类改动**：`yaml.safe_load` 校验 + 非注释行 diff 必须为 0（纯注释改动）或逐项列出变更。

## 四、输出格式（每次任务结尾给出）

```
unittest: 196 tests OK（本次新增 N）
冒烟: import / py_compile / tools --help 全通过
逐位一致性: 180 组卖点列 + 3240 组等价风控判定，0 差异；预期变化逐项列明
配置 diff: 新增键逐项列明
结论: PASS（行为零变化） / PASS（预期行为变化，已列明）
```

失败时如实写明失败用例与原因，**不得标记为完成**。

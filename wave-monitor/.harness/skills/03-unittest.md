# 技能 03 · 单元测试与自测验证

> 规范见 `rules/testing.md`（标准与基线），本文件只给**执行顺序与命令**。代码改动完成即自动进入，无需用户催。

## 红线（顺序不可颠倒）

**先按设计文档「验收标准」更新用例，再执行用例。禁止先跑旧用例看结果、再回头补/修用例。** 写用例的依据是设计文档，不是旧用例的运行输出。

## 执行顺序

1. **更新用例**：按设计文档「验收标准」逐条映射到测试文件；改动面与 `02-development.md` 各领域的「测试」步骤对齐。新增行为先补正向用例，再补边界/异常用例；被改行为的旧断言同步更新到新预期（预期来自设计文档，不是来自跑出来的实际值）。
2. **执行新增用例**：`.venv/bin/python -m unittest tests.test_xxx -q`，快速定位语法/签名问题。此步在**更新用例之后**才做，不是先跑旧用例。
3. **跑全量**：
   ```bash
   cd /Users/holyli/stock/wave-monitor
   .venv/bin/python -m unittest discover -s tests -q
   ```
   记录 `Ran N tests` 与基线 159 的差值；失败立即停在本步，回报失败用例与原因。
4. **冒烟**：
   ```bash
   .venv/bin/python -m py_compile <改动文件>
   .venv/bin/python -c "import main, indicator, trade_engine, sell_rules, backtest"
   .venv/bin/python tools/replay_recent.py --help >/dev/null
   .venv/bin/python tools/backtest_filter.py --help >/dev/null
   ```
5. **行为不变类改动**：写 `/tmp/<主题>_verify.py` 做逐位一致性比对——左侧加载改前备份原件、右侧当前实现，同输入对比所有相关列 / 所有判定网格，打印「比对组数 / 差异数」，要求 **0 差异**；reason 文案、卖出股数等可观察输出一并比对。
6. **信号类改动**：`tools/replay_recent.py --dry --start ... --end ...` 回放同一区间，买卖点与日志逐条对比；确认未写真实账本看板。
7. **配置类改动**：`yaml.safe_load` 校验 + `git diff -- config.yaml`，确认非注释行变化与设计文档一致。
8. **输出报告**（格式见 `rules/testing.md` 第四节），交 `04-commit.md`。

## 判定规则

| 结果 | 处理 |
|---|---|
| 全绿 + 验收全 PASS | 进入提交 |
| 单测失败 | 停，修代码；**禁止改测试期望值凑绿** |
| 行为不变但逐位有差异 | 视为 bug，回到 02 修复，不得用「差异很小」放行 |
| 预期行为变化 | 必须能在设计文档里逐条找到对应说明，否则按越界处理 |

## 禁止

- 用 pytest（venv 未装）、临时 pip 安装依赖。
- 让测试写真实 `data/` 账本或触发真实推送；一律临时目录 + mock。
- 只看「没抛异常」就宣布通过；必须给具体比对数字。

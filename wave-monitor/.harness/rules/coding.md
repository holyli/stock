# 规则 · 编码规范

## 一、通用

- Python 3.13；4 空格缩进；模块/函数用 `snake_case`，常量 `UPPER_CASE`；新增公开函数写类型注解与简短 docstring（写**为什么**，不写「这个函数做什么」的复述）。
- 注释只解释约束、口径与反直觉之处；禁止把设计文档整段复制进代码。ASCII 直引号用于代码与配置字符串。
- 新增模块必须能被 `.venv/bin/python -c "import <模块>"` 导入，不产生副作用（导入即取数/写盘/推送一律禁止）。
- **代码按业务域组织**（`domains/<域>/`）：跨域调用优先走对方 `api.py`；因循环依赖可用完整模块路径（须无环，见 `architecture.md` 三·补）；编排层/工具/测试一律走 api。新增代码必须进对应域，禁止根目录平铺或跨域混放。
- **域逻辑改动须同步该域 `domains/<域>/README.md`**（业务规则/代码位置/配置键/接口/变更记录各加一行）。

## 二、配置与阈值

- **所有阈值从 `config.yaml` 读**，用 `load_config()` 或 `SellConfig.from_config()`；取值一律 `cfg.get(...) or {}` + 默认值兜底，缺失时行为与旧版一致。
- 新增配置项必须同步 `config.example.yaml` 与 `README.md` 的配置段；只改注释不算配置变更。
- `symbols` 是 skill 的产物，禁止手填（见 `constraints.md`）。

## 三、指标与 DataFrame

- `indicator.py` 保持**纯计算、无 IO**；输入标准列 `time/open/close/high/low/turnover/volume`，按 time 升序。
- 所有信号列（`buy`/`sell`/`hold`/`cross_down` 等）必须是布尔型；对齐时用 `.fillna(False).astype(bool)`，避免 NaN 触发隐性 False/True 差异。
- 新增指标列要放进 `STANDARD_COLUMNS`（若存在），并保证 `latest_signal()` 的 warm-up 判据（ma7/ma13/ratio 非 NaN，即前 12 根无信号）不被意外放松。
- 布尔掩码的边界、NaN、`shift` 填充值必须与旧实现逐位一致；重构类改动按 `skills/03-unittest.md` 做逐位验收。
- **禁止混算 m60 与 daily 样本而不标注**；评测报告要按周期分列。

## 四、卖出与执行层

- 「为什么卖」只能写进 `sell_rules.py`：`signal_sell_mask()`（卖点）、`evaluate_risk()`（风控/未来止盈）。`indicator.py` / `trade_engine.py` / `main.py` / 定时任务禁止出现卖出判定表达式。
- `trade_engine.py` 只做执行：取价 → 幂等 → 撤单重挂 → 提交 `Order`；不得直接判 `pnl` 或读阈值。
- 风控 `reason` 文案、卖出股数（`pos.available`）、幂等键 `symbol|RISK|date` 属于可验收行为，修改须在逐位一致性报告中说明。
- 账本写入只经 `order_store.py` 的原子写；禁止手工编辑 `data/*.json*`。

## 五、日志与异常

- 用项目统一 logger，日志行是定时任务 prompt 的回报依据，**格式不可随意改**（「交易日判断」「命中 BUY/SELL」「风控卖出」「模拟成交」「二次校验拦截」「扫描完成：推送 N 条，失败 M 项」）。
- 单标的失败不影响其他标的，失败汇总告警；禁止 `except: pass` 吞掉取数与撮合异常。
- 限频错误不要靠 `sleep` 硬重试，按分段/分批策略拆分请求。

## 六、明确禁止

1. 硬编码 webhook key、绝对路径用户名以外的环境假设、阈值数字、标的代码清单。
2. 为了让测试通过而修改测试期望值或删除用例。
3. 在只读测算中写盘（`--dry` 必须用临时 `OrderStore` 真隔离）。
4. 绕过设计文档确认直接改运行时代码；顺手「优化」设计范围外的代码。
5. 把 daily 与 m60 行情互相代取、把两个周期信号合并推送。
6. 在改 `main.calculate()` 签名时忘记同步 `tests/test_scan_payload.py` 等 mock。

# 域 · matching（撮合交易）

## 业务逻辑
不接券商，本地模拟撮合。三块：
1. **限价规则**（`fill_rules.py`）：买单三重封顶 `min(实时×1.002, 信号×1.01, 昨收×1.03)`；卖单下浮 `max(实时×0.998, 信号×0.99)`；`judge_fill` 内置当日收盘边界。
2. **撮合主逻辑**（`matcher.py`）：统一每 5 分钟（`match.interval_seconds`），实时价 `quote` 快照判成交；卖单跌破挂单价撤单重挂（上限 `match.max_refill`）。
3. **账户/费用**（`broker/`）：`PaperBroker` 撮合器、`Position` 含 `buy_date`/`peak_price`、卖出印花税。

## 代码位置
| 文件 | 职责 |
|---|---|
| `fill_rules.py` | `buy_limit`/`sell_limit`/`judge_fill`/`within_session`/`session_close` |
| `matcher.py` | `run_matcher`/`_due_for_match`/`_try_fill_live`/`_refill_sell`/`_match_open_orders`/`_m1_bars`/`_purge_stale_or_ghost`（下单前检查） |
| `broker/base.py` | `Broker` 抽象接口（将来接富途新增 `futu.py` 同接口） |
| `broker/paper.py` | `PaperBroker` 唯一实现、`apply_fill`/`_fee` |

## 配置键
`trade.match`（`enabled`/`instant`/`interval_seconds`/`source`/`max_refill`/`window`/`quote_fail_limit`）、`trade.fee`。

## 定时器启停（timer.py，2026-12-10 用户口径）
撮合定时器 = launchd `com.wave-monitor.matcher`（`StartInterval 300`，每 5 分钟拉起 `tools/matcher_gate.py` 门卫）。按需启停闭环：
1. **驱动**：门卫每 5 分钟被拉起一次（唯一心跳源）。
2. **无挂单→停**：门卫查 `open_orders` 为空 → `timer.stop()`（launchctl bootout 真正停掉定时器，非进程内秒退）。
3. **非交易时间→停**：启动时若非交易日 / 不在 `match.window` → 同样 `timer.stop()`。
4. **新挂单→启**：下单域（买/卖/风控/补单重挂）产生未完成挂单且未即时成交 → `timer.ensure_started()`（launchctl bootstrap）拉起定时器。
`timer.py` 封装 `is_running`/`ensure_started`/`stop`，全部幂等；launchctl 失败（如沙箱 EIO、无 plist）只记日志不抛异常，不拖垮下单/撮合主流程。

## 对外接口（api.py）
`Broker`、`PaperBroker`、`Order`/`Position`/`Account`/`Fill`/`Side`/`OrderStatus`、`buy_limit`/`sell_limit`/`judge_fill`、`run_matcher` 及撮合辅助函数；定时器 `ensure_started`/`is_running`/`timer_stop`。

## 变更记录
- 2026-12-08：撮合改统一每 5 分钟；分级撮合（即时成交 + 实时价）。
- 2026-12-09：随业务域重构移入 `domains/matching/`；撮合逻辑拆到 `matcher.py`（供实盘与重放共用）。
- 2026-12-10：新增 `timer.py` 真正启停 launchd 定时器；门卫由「进程内秒退」改为 `bootout` 停定时器；下单域 4 个挂单点接入 `ensure_started`；plist 模板 ProgramArguments 同步为门卫脚本。
- 2026-12-10：**下单前检查**（`_purge_stale_or_ghost`）——撮合前对每笔挂单做两条校验：
  ① 挂单非「上一交易日/今天」产生 → 判定为回放遗留僵尸单，撤单清除（杜绝 11-25 挂单在 12-10 被唤醒成交）；
  ② 卖单当前无持仓（含全部 T+1 冻结）→ 撤单不挂（杜绝凭空卖出虚增现金）。

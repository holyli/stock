# 域 · risk_exit（风控卖点）

## 业务逻辑
**卖出决策唯一层**。两条产出：
1. `signal_sell_mask`：MA7 下穿卖点掩码（信号层，并入 `indicator` 的 `sell` 列）。
2. `evaluate_risk`：持仓退出规则，优先级 **MA7确认一根 ＞ R4（高点回撤≥8% 或 相对昨收单日跌幅≥6%）＞ R2 累计亏损≥6% ＞ R3 满5个交易日收益<3% ＞ R1 收盘前30分钟持仓亏损≥4%（所有股票）**；只卖 `available`（A 股 T+1 冻结部分不可卖）。
   - 2026-12-22 用户改：R2 重新启用（`r2_enabled: true`）；R4 增「相对上一交易日收盘下跌≥6%」；MA7 确认一根提到最高优先级。
   - R4 两条子分支（高点回撤/单日跌幅）共用 `source=trail`，看板标签为「R4高点回撤/单日跌幅」。
`risk_engine.py` 是**执行层**（取实时价、幂等、撤单重挂、提交），判定全在 `sell_rules.py`；运行时**无 15% 固定止盈**。风控卖单的 `source` 写入 Order.`risk_source`，看板据此标出具体 R1~R4 原因。

## 代码位置
| 文件 | 职责 |
|---|---|
| `sell_rules.py` | `SellConfig`/`signal_sell_mask`/`SellDecision`/`RiskContext`/`evaluate_risk`/`trading_days_since` |
| `risk_engine.py` | `_risk_exits`（风控执行）、`_has_today_sell_order`（信号卖点抑制） |

## 配置键
`sell_rules`（生产配置段；旧配置 `trade.risk` 仍兼容回退）：`r2_enabled`(true)、`stop_loss_pct`(6)、`daily_drop_pct`(6)、`preclose_stop_pct`(4)、`preclose_minutes`(30)、`preclose_hk_only`(false)、`time_exit_days`(5)、`time_exit_min_profit_pct`(3)、`trail_drawdown_pct`(8)、`ma7_confirm`(true)。

## 对外接口（api.py）
`SellConfig`、`evaluate_risk`、`signal_sell_mask`、`SellDecision`、`RiskContext`、`trading_days_since`、`_risk_exits`、`_has_today_sell_order`。

## 变更记录
- 2026-12-06：R1 扩展到所有股票、基准改摊薄成本。
- 2026-12-09：随业务域重构移入 `domains/risk_exit/`；风控执行拆到 `risk_engine.py`。
- 2026-12-22：R2 重新启用；R4 加「相对昨收单日跌幅≥6%」；MA7 确认一根提到最高优先级；风控卖点来源写入 Order.risk_source，看板标出具体 R1~R4 原因。

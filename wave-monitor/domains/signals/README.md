# 域 · signals（cross-up 买卖点生成 + 买点过滤）

## 业务逻辑
**信号口径 `ma7`**（当前生效）：
```
买点 = 收盘上穿 MA7  AND  换手 ≥ 1.0×近20根中位  AND  前一根不是卖点
卖点 = 收盘跌破 MA7（同样过换手门）
```
`indicator.py` 只做**纯指标列**（ma7/ma13/KDJ/换手/收盘位置），无 IO。
**买点过滤**（只作用于买点）：`kdj_d_max`、`kdj_score_min`、`turnover_rel_min`、`buy_close_pos_min`、`ma7_max_dev_pct`。
`kdj_score_min: 8` 要求逐根 KDJ 金叉打分 ≥ 8（分数由编排层经 `kdj_score.api.score_series` 算好后传入，0 = 关闭）；与 `kdj_d_max` 是 AND 关系，卖点不受影响。缺分数或长度不符直接 ValueError。
MACD 过滤已于 2026-12-09 移除，勿恢复。

## 代码位置
| 文件 | 职责 |
|---|---|
| `indicator.py` | `compute_indicators`（指标列 + buy 列）、`latest_signal`、`normalize_columns`、`kdj_series`、`EXPORT_COLUMNS` |

## 配置键
`indicator.signal_mode`、`kdj_d_max`、`kdj_score_min`、`turnover_rel_min`、`buy_close_pos_min`、`ma7_max_dev_pct`、`ma7_dev_warn_pct`、`signal_mode_by_period`。

## 对外接口（api.py）
`compute_indicators`、`latest_signal`、`normalize_columns`、`kdj_series`、`EXPORT_COLUMNS`。

## 变更记录
- 2026-12-10：买点新增 `kdj_score_min` 打分门（编排层传分，signals 保持纯函数无 IO）。
- 2026-12-09：随业务域重构移入 `domains/signals/`；MACD 过滤移除。

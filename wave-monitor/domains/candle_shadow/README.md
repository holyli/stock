# candle_shadow 域 · K 线上影线 / 下影线判定

对已按周期隔离的一段 OHLC 判断每根 / 某个时间点的 K 线是否为上影线、下影线。纯计算，不取数、不判断周期、不混算 m60 与 daily 样本，**不参与买卖点与风控判定**（同 `sar` / `kdj_score` 域）；2026-12-25 起 `order_exec` 域的「收盘日K上影线强制补单」通过 `api.shadow_at` 消费本域结果，本域自身仍无 IO、不直接下单。

## 算法口径

- 几何量：`body = |close − open|`，`upper = high − max(open, close)`，`lower = min(open, close) − low`（负值钳 0），`total = high − low`；`upper_ratio = upper / total`、`lower_ratio = lower / total`、`body_ratio = body / total`（`total == 0` 记 0）。
- 显著影线（默认 `min_body_mult=1.0`、`min_range_ratio=0.6`）：
  - 上影线：`upper >= body × min_body_mult` 且 `upper_ratio >= min_range_ratio`
  - 下影线：`lower >= body × min_body_mult` 且 `lower_ratio >= min_range_ratio`
- `shadow_type` 取 `upper` / `lower` / `both` / `none`。比较带 `1e-9` 浮点容差，OHLC 含缺数的行判定为 `none`、几何量为 NaN。
- 默认 `min_range_ratio=0.6` 时两端占比之和不可能同时 ≥ 0.6，故 `both` 不会出现；仅当把该阈值调到 ≤ 0.5 时（如 `body=0`、上下影等长的十字星）才会记 `both`。
- 中文 / 英文列名由 `domains.signals.api.normalize_columns` 统一，时间升序；`period` 仅作结果标注，周期隔离由调用方保证（`merge_cross_period: false`）。

## 接口（`api.py`）

- `shadow_at(df, at, period="m60", cfg=None) -> ShadowResult`：取 `time <= at` 最后一根；`at` 带时区先转北京时间；早于首根返回空结果。
- `shadow_series(df, period="m60", cfg=None) -> DataFrame`：逐根返回 `time / has_upper / has_lower / shadow_type / upper / lower / body / upper_ratio / lower_ratio / body_ratio`。
- `load_shadow_config(path=None) -> ShadowConfig`：读 `config.yaml` 的 `candle_shadow` 段，缺段/缺键/非法值回退默认。
- `ShadowConfig` / `ShadowResult`：配置与结果数据类。

域内实现 `shadow.py` 不对外；外部一律走 `api.py`。

## 配置键（`config.yaml` 的 `candle_shadow:` 段）

| 键 | 默认 | 说明 |
|---|---|---|
| `min_body_mult` | 1.0 | 影线相对实体的最小倍数 |
| `min_range_ratio` | 0.6 | 影线占全幅（`high − low`）的最小比例 |

## 变更记录

- 2026-12-25：新建域，显著影线口径 + `shadow_at` / `shadow_series` / `load_shadow_config`，纯计算不接入判定链。
- 2026-12-25：按用户要求 `min_range_ratio` 默认 0.5 → 0.6（代码、配置与测试同步）。
- 2026-12-25：接入 `order_exec.register_upper_shadow_backfills`（收盘日K上影线卖点次日强制补单）；本域仍保持纯计算、无 IO。

# sar 域 · 指定级别的抛物线 SAR

对已按周期隔离的一段 OHLC 计算 Wilder 抛物线 SAR，支持「某根 / 某个时间点」取值。纯计算，不取数、不判断周期、不混算 m60 与 daily 样本。

## 算法口径

- 首根按前两根收盘定初始趋势：收阳（含平）为上升，否则下降；SAR 起点为首个 low（上升）/ high（下降）。
- 递推 `SAR_t = SAR_{t-1} + AF × (EP − SAR_{t-1})`；上升时 SAR 不高于前两根 low，下降时不低于前两根 high。
- 反转：价格跌破（升破）SAR → 趋势翻转，SAR 取前 EP，AF 复位到 `af_start`。
- EP 创新高/新低时 `AF += af_step`，封顶 `af_max`。
- **红绿**：上升趋势（SAR 在价下方）记「红」，下降趋势（SAR 在价上方）记「绿」；作为文字写入结果，不渲染颜色。

## 接口（`api.py`）

- `sar_at(df, at, period="m60", cfg=None) -> SarResult`：取 `time <= at` 的最后一根；`at` 带时区先转北京时间；早于首根返回空结果。
- `sar_series(df, period="m60", cfg=None) -> DataFrame`：逐根返回 `time / sar / trend / color / af / ep`。
- `load_sar_config(path=None) -> SarConfig`：读 `config.yaml` 的 `sar` 段，缺段/缺键回退 Wilder 默认（0.02 / 0.02 / 0.2）。
- `SarConfig` / `SarAf` / `SarResult`：配置与结果数据类。

`period` 仅用于选择 AF 分档与结果标注，不触发取数；周期隔离由调用方保证（`merge_cross_period: false`）。域内实现 `sar.py` 不对外。

## 配置键（`config.yaml` 的 `sar:` 段）

| 键 | 默认 | 说明 |
|---|---|---|
| `af_start` | 0.02 | 初始加速因子 |
| `af_step` | 0.02 | EP 创新高/新低时递增步长 |
| `af_max` | 0.2 | 加速因子上限 |
| `by_period.{m60,daily}.{af_start,af_step,af_max}` | 同全局 | 按级别覆盖 |

## 变更记录

- 2026-12-20：新建域，Wilder SAR + `sar_at`/`sar_series`/`load_sar_config`，服务于 `tools/sar_signal_table.py`（不参与买卖点判定）。

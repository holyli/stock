# kdj_score · KDJ 金叉临近度打分

指定时间点判断「即将金叉 / 刚过金叉」并打 −10~+10 分的独立业务域。**已接入买点过滤**：`indicator.kdj_score_min: 8`（0 = 关闭），分数 < 8 的买点剔除；由 `main.calculate` / 主链路回测工具在编排层算分后传入 `compute_indicators`。

## 业务口径

输入：一段已按周期隔离的 OHLC 行情 + 时间点 `at`。只取 `time <= at` 的最后一根；KDJ(9,3,3) 复用 `domains.signals.api.kdj_series`（rolling / ewm(adjust=False) 均因果），截断后分数不变，无未来信息泄漏。`gap = K − D`，`age = 当前下标 − 最近一次交叉下标`。按优先级依次判定：

| 优先级 | state | 条件 | 分数 |
|---|---|---|---|
| 0 | `insufficient` | 有效 K/D 不足 / at 早于首根 | 0 |
| 1 | `imminent_golden` | `gap<0`、`|gap|≤3`、K 连续 2 根上行 | +6 ~ +10 |
| 2 | `just_golden` | 最近为金叉且 `age≤fresh_bars` | +10 / +8 / +6（m60） |
| 3 | `aged_golden` | 金叉 `fresh_bars<age≤far_bars` | +4 线性衰减到 −4 |
| 4 | `death_cross` | 最近为死叉 | −10+min(4,age)，K 回升 +2，封顶 −4 |
| 5 | `neutral` | 贴近 D 但方向未确认 | 0 |
| 6 | `far_from_golden` | 金叉过远 / 全序列无交叉 | −5 ~ −10 |

- 「新形态优先」：死叉后 K 重新贴近 D 并连续上行，按优先级 1 给正分。
- 分数硬裁剪到 `[−10,10]` 且为 `int`。
- `fresh_bars/far_bars`：m60 = 2/8，daily = 1/5；点数阈值跨周期共用。传 `period="daily"` 才会用日线档，本域不自动判周期、不自动取数。

## 代码位置

| 文件 | 职责 |
|---|---|
| `scorer.py` | `KdjScoreConfig` / `PeriodBars` / `ScoreResult` 与纯函数 `score_at_index` / `score_series`；无 IO |
| `api.py` | 对外接口 `score_at` / `score_series` / `load_score_config`；配置经 `common.api.load_config` |

依赖方向：`kdj_score → signals.api(kdj_series, normalize_columns)`、`kdj_score → common.api(load_config)`，单向无环；signals 不 import 本域，分数由编排层传入，避免 `signals.api → indicator → kdj_score.api → signals.api` 成环。

## 配置键（`config.yaml` / `config.example.yaml` 的 `kdj_score:` 段）

`n` / `m1` / `m2`（KDJ 参数）、`near_band`（贴近带）、`rise_bars`（上行根数）、`wide_gap`（金叉张口扣分线）、`far_sep`（远离档刻度）、`by_period.{m60,daily}.{fresh_bars,far_bars}`。缺段或缺键回退默认值。

## 接口示例

```python
from domains.kdj_score.api import score_at, score_series
r = score_at(df, "2026-12-10 14:00", period="m60")   # ScoreResult
print(r.score, r.state, r.as_of, r.gap, r.age)
table = score_series(df, period="m60")               # 逐根明细 DataFrame
```

## D>36 硬门归属（2026-12-10 决策）

`config.yaml indicator.kdj_d_max: 36` **保持现状**，仍在 `domains/signals/indicator.py` 的 `compute_indicators` 内，与本域无调用关系；2026-12-10 接入的 `kdj_score_min: 8` 与之是 AND 关系。理由：硬门是已标定的 buy 列唯一产出点，搬到本域会拆成两个域并牵动主链路 / 回测 / 测试；软分数与硬门生命周期不同，待将来用分数替换或组合硬门时再作原子改动。

## 变更记录

- 2026-12-10：接入买点过滤（`indicator.kdj_score_min: 8`）；编排层算分传入，signals 不反向依赖。缓存 164 个买点保留 116 个。
- 2026-12-10：新增域。设计见 `.harness/memory/designs/2026-12-10-KDJ金叉临近打分域.md`（用户三项确认：开工 / 新形态优先 / D36 不动）。

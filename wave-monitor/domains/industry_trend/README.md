# industry_trend：行业/主题五维强弱与收盘三 Tab

依据 `行业强弱五维评分与状态标签方案 (1).md`，每日 18:30 生成当日快照并在看板「收盘市场总结」以三个 Tab 展示。

## 三 Tab

| Tab | 来源 | 维度 |
|---|---|---|
| 大盘指数 | `market_trend` | 保持不变（7 列：指数/收盘/涨跌/中线方向·阶段/短线方向/核心压力/核心支撑） |
| 六大主题 | 半导体/地产/保险/创新药/人形机器人/鸿蒙 | 收盘、当日涨跌、5/20 日超额、RS 状态、MA20/60、成交额比、上涨占比、5 日资金、强弱分、状态 |
| 最强行业 Top6 | `sector ranking --kind industry` 全部申万行业按五维强弱分降序 | 排名、当日涨跌、五维分拆解、状态、20 日超额、上涨占比 |

## 评分口径（方案 1.5 / 1.7 / 2 / 3）

五维条件打分权重：相对强度 25% / 趋势结构 25% / 量能确认 15% / 板块广度 20% / 资金持续性 15%。
单维缺失不补 0，按有效权重归一化；有效权重 < 60% 记「数据不足」。状态标签：强势确认 / 转强观察 / 震荡 / 弱势反弹 / 走弱确认 / 数据不足。

## 取数与缓存（避免每次全量取数）

- 板块/基准日 K：`westock kline --fq nofq`，独立增量缓存 `data/industry_trend/cache/<code>_daily.csv`，命中「已覆盖最新收线」→ 0 请求；否则只回看 12 天取增量。
- 当日板块行情榜：`sector ranking --kind industry/concept --limit 0` 每日 18:30 取一次，按 K 线实际截止日落盘 `data/industry_trend/ranking/<day>.json`。
- 历史复跑：只读当日 K 线切片与当日行情榜缓存，无缓存则广度/资金维度记缺失，**绝不用实时数据冒充**；只写 `<day>.json`，不覆盖 `latest.json`。

## 配置

`config.yaml` → `industry_trend`：enabled / daily_bars / benchmark / top_industries / themes（主题名称与 westock 板块 `pt` 码映射）。

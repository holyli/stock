# 域 · data_feed（获取数据）

## 业务逻辑
从 `westock` CLI 批量取 K 线，akshare 降级；增量缓存到 `data/kline_cache/`，深度历史隔离到 `data/deep_history/`。
**限频铁律**：批量 ≤10 码、A 股与港股不混批、长区间 5 年分段、整月区间、失败按分段/分批拆而不 sleep。
`m60` 与 `daily` 严格隔离，禁止互相代取（`merge_cross_period: false`）。

## 代码位置
| 文件 | 职责 |
|---|---|
| `fetcher.py` | `MarketFetcher`：批量取数、akshare/eastmoney 降级、表头名对齐 |
| `kline_cache.py` | `KlineCache`：K 线缓存读写、`plan`/`is_fresh` 增量判断 |
| `warm_cache.py` | 新增标的预热日常缓存（`python -m domains.data_feed.warm_cache`） |

## 配置键
`fetch.bars`（取数深度）、`fetch.westock_cli`、`periods`。

## 对外接口（api.py）
`MarketFetcher`、`KlineCache`、`FetchError`。

## 变更记录
- 2026-12-09：随业务域重构移入 `domains/data_feed/`。

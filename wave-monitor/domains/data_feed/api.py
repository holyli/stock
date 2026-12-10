"""data_feed 域公共接口。

对外只暴露取数与缓存的公共函数/类；域内实现细节不对外。
其他域 import 本模块（api）即可，禁止直接 import 域内实现文件。
"""
from domains.data_feed.fetcher import FetchError, MarketFetcher
from domains.data_feed.kline_cache import KlineCache

__all__ = ["FetchError", "MarketFetcher", "KlineCache"]

"""market_trend 域公共接口：只暴露编排入口与看板块渲染。

其他域 / main / tools / tests 一律 import 本模块，禁止 import 域内实现文件。
"""
from domains.market_trend.engine import INDICES, load_config
from domains.market_trend.render import board_block, day_line, DAY_STYLE
from domains.market_trend.runner import run_daily

__all__ = ["run_daily", "board_block", "day_line", "DAY_STYLE", "load_config", "INDICES"]

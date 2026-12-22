"""industry_trend 域公共接口：跨域只 import 本模块。"""
from domains.industry_trend.engine import DEFAULT_THEMES, load_config
from domains.industry_trend.render import DAY_STYLE, load_day, tabs_html
from domains.industry_trend.runner import run_daily

__all__ = ["run_daily", "tabs_html", "DAY_STYLE", "load_day", "DEFAULT_THEMES", "load_config"]

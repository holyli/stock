"""notify 域公共接口。

对外只暴露企微推送的公共类/函数；域内实现细节不对外。
"""
from domains.notify.notifier import Notifier, format_signal, format_trade, fmt

__all__ = ["Notifier", "format_signal", "format_trade", "fmt"]

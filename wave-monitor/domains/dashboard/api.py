"""dashboard 域公共接口。

对外只暴露看板渲染与推送的公共函数；域内实现细节不对外。
"""
from domains.dashboard.scan_log import record_run, render_board
from domains.dashboard.board_push import push_board, push_board_throttled

__all__ = ["record_run", "render_board", "push_board", "push_board_throttled"]

"""config 域公共接口。

对外只暴露配置读写、写回、版本管理与服务入口；域内实现细节不对外。
其他域 / tools / tests 一律 import 本模块，禁止直接 import store.py / server.py。
"""

from __future__ import annotations

from domains.config.schema import NAV_ORDER, build_schema
from domains.config.store import (
    apply_changes, get_version, history, preview_diff, read_config, rollback_to,
)
from domains.config.server import serve

__all__ = [
    "NAV_ORDER", "build_schema", "read_config", "preview_diff", "apply_changes",
    "history", "get_version", "rollback_to", "serve",
]

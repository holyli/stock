"""config 域：配置项元数据（分组 / 键路径 / 控件 / 校验 / 只读标记）。

作用：驱动配置页面渲染与后端写入校验，避免把 90+ 个键的含义散落在前端。
原则：
- 字段从实际 cfg 动态生成，类型由值推断，键序即展示序（Python dict 保序）；
- symbols 以 code 为锚，只有 mode 可编辑（项目红线，constraints.md #3）；
- buy_filter 标记 orderable=True，顺序由 YAML 键序承载，重排不影响信号结果。
"""

from __future__ import annotations

# 导航顺序（用户 12-12 指定）
NAV_ORDER = ("general", "symbols", "buy_filter", "sell_rules", "backfill",
             "trade", "fetch", "kdj_score", "periods", "dedup", "notify")

# 只读键：变量的中文说明 + 保护原因（写回时后端二次拒绝）
READONLY = {
    "general.timezone", "notify.webhook_key_env",
}
SYMBOL_READONLY = ("code", "name", "period")   # symbols 内禁改字段

# 中文名映射（键路径 → 名称；未列出的用键名原样展示）
LABELS = {
    "log_level": "日志级别", "dry_run": "只发不推", "lock_wait_seconds": "扫描锁等待秒",
    "use_westock": "走 westock CLI", "fallback_to_akshare": "降级 akshare",
    "westock_cli": "CLI 路径", "batch_size": "批量取数上限", "interval_seconds": "批次间隔秒",
    "retries": "重试次数", "backoff_seconds": "退避秒序列", "history_bars": "历史 K 线根数",
    "rho": "买入阈值 rho", "rho_sell": "卖出阈值 rho_sell",
    "signal_mode": "信号口径", "signal_mode_by_period.m60": "m60 信号口径",
    "signal_mode_by_period.daily": "日线信号口径",
    "ma7_lead_pct": "MA7 买点提前量%", "turnover_rel_min": "相对换手门(倍)",
    "signal_shift": "信号平移(根)", "skip_buy_after_sell": "丢弃卖后买",
    "ma7_dev_warn_pct": "MA7 偏离提示%", "ma7_max_dev_pct": "追高过滤%",
    "kdj_d_max": "KDJ D 上限", "kdj_score_min": "KDJ 打分门",
    "buy_close_pos_min": "收盘位置下限", "sell_turnover_rel_min": "卖点相对换手门",
    "rho_by_period.m60": "m60 买入 rho", "rho_by_period.daily": "日线买入 rho",
    "rho_sell_by_period.m60": "m60 卖出 rho", "rho_sell_by_period.daily": "日线卖出 rho",
    "hold_rule.require_bullish_candle": "持有需收阳",
    "hold_rule.turnover_threshold_60m": "m60 绝对换手门",
    "hold_rule.turnover_threshold_daily": "日线绝对换手门",
    "stop_loss_pct": "R2 累计亏损%", "r2_enabled": "启用 R2",
    "preclose_stop_pct": "R1 收盘前亏损%", "preclose_minutes": "收盘前窗口(分)",
    "preclose_hk_only": "R1 仅港股", "time_exit_days": "R3 持有交易日",
    "time_exit_min_profit_pct": "R3 最低收益%", "trail_drawdown_pct": "R4 高点回撤%",
    "preclose_cn": "A股收盘前时段", "preclose_hk": "港股收盘前时段",
    "ma7_confirm": "MA7 确认一根", "ma7_mode_by_period.m60": "m60 MA7 模式",
    "ma7_mode_by_period.daily": "日线 MA7 模式",
    "m60_buy": "m60 买点补单", "m60_sell": "m60 卖点补单",
    "daily_buy": "日线买点补单", "daily_sell": "日线卖点补单",
    "bypass_window": "补单跳过时段检查",
    "n": "KDJ 参数 N", "m1": "KDJ 参数 M1", "m2": "KDJ 参数 M2",
    "near_band": "临近带宽", "rise_bars": "上行根数", "wide_gap": "宽间距",
    "far_sep": "远离档分母", "by_period.m60.fresh_bars": "m60 金叉新鲜根数",
    "by_period.m60.far_bars": "m60 远离根数", "by_period.daily.fresh_bars": "日线新鲜根数",
    "by_period.daily.far_bars": "日线远离根数",
    "merge_cross_period": "跨周期合并", "key_by_bar_time": "按K线时间去重",
    "webhook_key_env": "webhook 变量名", "max_per_minute": "每分钟上限",
    "enabled": "启用", "mode": "模式", "push": "推送", "dry_run_trade": "模拟盘只记不撮合",
    "lot_size": "每手股数", "limit_pct": "让价%", "max_slip_pct": "买单封顶%",
    "max_slip_pct_daily": "日线封顶%(兼容)", "chase_prev_close_pct": "追高封顶%",
    "order_window": "A股下单时段", "order_window_hk": "港股下单时段",
    "min_buy_amount": "单笔目标金额", "timeout_bars": "撤单根数",
    "drift_pct": "收盘价校验漂移%", "instant": "即时撮合", "interval_seconds_match": "撮合间隔秒",
    "source": "撮合价源", "max_refill": "撤单重挂上限", "window": "撮合时段",
    "quote_fail_limit": "取价失败上限", "board_push_debounce_seconds": "看板防抖秒",
    "commission_rate": "佣金率", "commission_min": "佣金最低",
    "stamp_tax_cn_sell": "A股卖出印花税", "stamp_tax_hk": "港股印花税",
}

# 常见枚举（值落在其中则渲染为下拉）
ENUMS = {
    "log_level": ["DEBUG", "INFO", "WARNING", "ERROR"],
    "signal_mode": ["cross", "state", "ma7"],
    "signal_mode_by_period.m60": ["cross", "state", "ma7"],
    "signal_mode_by_period.daily": ["cross", "state", "ma7"],
    "ma7_mode_by_period.m60": ["immediate", "confirm"],
    "ma7_mode_by_period.daily": ["immediate", "confirm"],
    "mode": ["immediate", "confirm", "paper", "quote", "m1"],
}

# 分组说明
GROUP_META = {
    "general": ("基础", "时区、日志与运行开关"),
    "symbols": ("标的池", "灰色行=仅观察（不扫描/不推送）；仅可改「模式」，代码/名称/周期受保护"),
    "buy_filter": ("买点过滤", "布尔 AND 组合，拖拽只改展示顺序，不影响信号结果"),
    "sell_rules": ("风控卖点", "四条退出规则 R1–R4 的阈值与开关；判定唯一入口 sell_rules.py"),
    "backfill": ("补单配置", "哪些周期/方向的信号次日补单；默认与原硬编码一致"),
    "trade": ("模拟盘", "下单/撮合/费用；风控阈值已移到 sell_rules"),
    "fetch": ("行情取数", "westock 取数与限频"),
    "kdj_score": ("KDJ 打分", "金叉临近度打分模型参数"),
    "periods": ("周期开关", "60 分钟与日线的启用与推送"),
    "dedup": ("去重", "信号去重；两周期严格分离"),
    "notify": ("企微推送", "webhook 变量名只读，真实密钥在 ~/.env"),
}

# 可排序分组
ORDERABLE = {"buy_filter"}


def _value_kind(v) -> str:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, list):
        return "list"
    if isinstance(v, str):
        return "text"
    return "text"


def _flatten(d: dict, prefix: str = "") -> list[tuple[str, object]]:
    """把嵌套 dict 展开为 (点号路径, 值) 列表，保持插入顺序。"""
    out: list[tuple[str, object]] = []
    for k, v in d.items():
        path = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.extend(_flatten(v, path))
        else:
            out.append((path, v))
    return out


def build_schema(cfg: dict) -> dict:
    """从配置生成页面所需的分组/字段描述（含当前值）。

    返回 {nav: [...], groups: {key: {title, desc, orderable, fields: [...]}}}
    field = {id, key, name, type, value, readonly, options}
    id 为点号路径的稳定形式（点→下划线），供拖拽排序引用。
    """
    groups: dict[str, dict] = {}
    for key in NAV_ORDER:
        title, desc = GROUP_META.get(key, (key, ""))
        section = cfg.get(key) or {}
        fields = []
        if key == "symbols":
            # symbols 由前端按表格渲染，此处仅给出列元信息
            groups[key] = {
                "title": title, "desc": desc, "orderable": False,
                "table": True,
                "columns": [
                    {"id": "code", "name": "代码", "readonly": True},
                    {"id": "name", "name": "名称", "readonly": True},
                    {"id": "period", "name": "周期", "readonly": True},
                    {"id": "mode", "name": "模式", "readonly": False,
                     "type": "select", "options": ["trade", "observe"],
                     "option_labels": {"trade": "参与交易", "observe": "仅观察"}},
                ],
                "rows": [
                    {"code": str(s.get("code", "")), "name": str(s.get("name", "")),
                     "period": str(s.get("period", "")), "mode": str(s.get("mode", "trade")),
                     "id": str(s.get("code", ""))}
                    for s in (section if isinstance(section, list) else [])
                ],
            }
            continue
        # 可排序分组按顶层键切分单元（嵌套 dict 作为一个复合字段，不拆成叶路径），
        # 这样拖拽单元=一个过滤条件，id 与 store._reorder_block 的顶层键一致。
        if key in ORDERABLE:
            items = section.items() if isinstance(section, dict) else []
        else:
            items = _flatten(section)
        for path, value in items:
            kind = "group" if isinstance(value, dict) else _value_kind(value)
            options = ENUMS.get(path, [])
            fields.append({
                "id": path.replace(".", "_"),
                "key": path,
                "name": LABELS.get(path, path),
                "type": kind,
                "value": value,
                "readonly": path in READONLY,
                "options": list(options),
            })
        groups[key] = {
            "title": title, "desc": desc,
            "orderable": key in ORDERABLE,
            "fields": fields,
        }
    return {"nav": list(NAV_ORDER), "groups": groups}

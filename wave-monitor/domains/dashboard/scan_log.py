"""扫描留档与汇总看板。

每次 main.py 扫描结束追加一条 JSONL 到 logs/scan_history.jsonl，并重新渲染
output/扫描看板.html。看板按日期分组、**逐轮记录**：每轮一行，显示该轮的
买卖点与「无信号 / 数据滞后 / 限频跳过」的数量分布。日期与日内轮次均按时间倒序，
最新一轮排在最上面。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

from functools import lru_cache

from domains.common.utils import sh_now, trading_day_status

PROJECT_DIR = Path(__file__).resolve().parents[2]  # 项目根（utils 在 domains/common/ 下）
HISTORY = PROJECT_DIR / "logs" / "scan_history.jsonl"
# 看板「设置」按钮跳转地址；cloudflared 固定域名确定后改这一处即可（2026-12-12）
SETTINGS_URL = "https://director-thunder-conference-butter.trycloudflare.com"
BOARD = PROJECT_DIR / "output" / "扫描看板.html"
KEEP_DAYS = 30         # 看板最多展示最近 30 天（约一个月）有数据的记录
MAX_LINES = 800        # JSONL 超过这个行数时截断重写，避免无限增长

# 收盘市场总结：按交易日嵌入每日详情块（样式由 market_trend.render.DAY_STYLE 提供，
# 经 render_board 注入）。不再有顶部固定块，也不再读 latest.json。

WEEKDAY = ["一", "二", "三", "四", "五", "六", "日"]

# 成交溯源：{(symbol, filled_at): order.created_at}——老记录里没有 order_at 字段时，
# 用它把成交反查回「哪一轮挂的单」，看板上就能显示「14:15挂→14:16成」。
_ORIGIN: dict[tuple[str, str], str] = {}

# 信号 → 订单最后状态：{idem_key: order}。idem_key = symbol|period|bar_time|signal，
# 与买卖点 tag 的 (code, period, bar, signal) 精确对应（2026-12-09 用户要求：
# 买卖点要显示真实成交价/时间、挂单价/挂出时间，而不是 scan_history 的推送状态）。
_ORDER_BY_IDEM: dict[str, dict] = {}

# 风控卖点来源 → 看板中文标签（2026-12-22 用户要求：非 MA7 穿越卖点标出具体 R 规则）
_RISK_SOURCE_LABEL = {
    "trail": "R4高点回撤/单日跌幅",
    "stop": "R2累计亏损",
    "time_exit": "R3时间退出",
    "preclose": "R1收盘前亏损",
    "ma7_confirm": "MA7确认下穿",
}


def _risk_label(source: str) -> str:
    """风控 source 转看板标签；未知来源返回空串（不显示）。"""
    return _RISK_SOURCE_LABEL.get(str(source or ""), "")


def _load_origin() -> None:
    _ORIGIN.clear()
    _ORDER_BY_IDEM.clear()
    try:
        from domains.order_exec.api import OrderStore
        for o in OrderStore(PROJECT_DIR / "data").load_orders():
            if o.filled_at:
                _ORIGIN[(o.symbol, o.filled_at)] = o.created_at
            if o.idem_key:
                # load_orders 按文件顺序，后面的覆盖前面的 → 保留最后状态
                _ORDER_BY_IDEM[o.idem_key] = {
                    "status": o.status.value,
                    "side": o.side.value,
                    "symbol": o.symbol,
                    "filled_price": o.filled_price,
                    "filled_at": o.filled_at,
                    "limit_price": o.limit_price,
                    "created_at": o.created_at,
                    "qty": o.filled_qty or o.qty,
                    "order_qty": o.qty,
                    "idem_key": o.idem_key,
                    "risk_source": getattr(o, "risk_source", ""),
                }
    except Exception:  # noqa: BLE001 - 溯源失败只影响角标，不影响看板
        pass


def _signal_status_text(h: dict, day: str | None = None) -> str:
    """买卖点 tag 后的状态文案：优先账本真实成交/挂单，其次 scan 推送状态。

    返回形如：
    - 已成交：'成交 @55.08 14:09成'
    - 挂单中：'挂单中 @0.44 14:09挂出'
    - 其余（无持仓/撤单/未挂单）：沿用原 _signal_state 口径。
    day: 当前展示日（该轮所在交易日）。订单成交日 != day（跨日成交，如 15:00
    挂单→次日 09:35 成交）时，当天不显示成交——若当天确有挂单则显示挂单中，
    否则只显示信号本身；成交信息归成交日展示（2026-12-22 用户确认）。
    """
    symbol = str(h.get("code") or "")
    period = str(h.get("period") or "")
    bar = str(h.get("bar") or "")
    sig = str(h.get("signal") or "")
    idem = f"{symbol}|{period}|{bar}|{sig}"
    o = _ORDER_BY_IDEM.get(idem)
    if o:
        stt = str(o.get("status") or "")
        created_at = str(o.get("created_at") or "")
        if stt == "FILLED" and float(o.get("filled_price") or 0) > 0:
            filled_at = str(o.get("filled_at") or "")
            if day and filled_at[:10] and filled_at[:10] != day:
                # 跨日成交：成交信息只归成交日
                if created_at[:10] == day:
                    at = created_at[11:16]
                    return (f"挂单中 @{float(o.get('limit_price') or 0):.2f}"
                            f" {at}挂出")
                return ""
            at = filled_at[11:16]
            return f"成交 @{o['filled_price']:.2f} {at}成"
        if stt in ("SUBMITTED", "PARTIAL"):
            at = created_at[11:16]
            return f"挂单中 @{o['limit_price']:.2f} {at}挂出"
        if stt in ("CANCELLED", "REJECTED"):
            # 当日挂单未触及限价、收盘撤单 → 明确标「当日未成交」；
            # 跨日的历史撤单残留沿用「未成交」（2026-12-22 用户要求）
            if day and created_at[:10] == day:
                return "当日未成交"
            return "未成交"
    # 兜底：沿用 scan_history 的推送状态口径
    st = str(h.get("status") or "")
    # 收盘后出的信号（无真实挂单）：只显示信号本身，不显示挂单中/已成交信息
    # （2026-12-22 用户确认；原为「不成交·收盘轮」）。
    if st.startswith("收盘轮买点"):
        return ""
    # 次日补单未触及限价：卖单仍挂单中（m60 卖点次日补、买点不补）。账本无成交单，
    # 看板需显式标注，避免信号后空白让人误以为漏处理。
    if st.startswith("挂单中·次日补单未成交"):
        return "挂单中·次日未成交"
    if st.startswith(("无持仓", "T+1限制，跳过")):
        return f'未挂单·{st.split("，")[0].strip() if st else "未挂单"}'
    if st.startswith("T+1限制，部分挂单"):
        return "挂单中"
    if st.startswith("收盘撤单"):
        return "当日未成交"
    if st.startswith(("买入成交", "卖出成交")):
        return "已成"
    # 风控退出卖单：账本幂等键是 symbol|RISK|date，按信号键查不到；
    # 这里显式标注，避免风控成交在看板上显示为空白（2026-12-10 重放补齐风控）。
    if st.startswith("风控卖出"):
        # 2026-12-22：重放的 status 形如「风控卖出·trail」，标出具体 R 规则
        tail = st.split("·", 1)[1].strip() if "·" in st else ""
        rlabel = _risk_label(tail)
        return f"已成·风控·{rlabel}" if rlabel else "已成·风控"
    # 有信号但账本无对应订单：说明当时未执行，标注清楚并附上执行引擎给出的原因
    # （无持仓 / 全部被 T+1 冻结 / 待次日补单等），避免只显示笼统的「未挂单」。
    note = str(h.get("trade_note") or "").strip()
    if st == "已推送" and sig in ("BUY", "SELL"):
        return f"未挂单·{note}" if note else "未挂单"
    return ""


def _ledger_fills_by_date(names: dict[str, str] | None = None) -> dict[str, list[dict]]:
    """从账本订单流重放，按成交日期构造 fills 事件（2026-12-09 用户要求）。

    目的：补挂/风控/手动等不经 scan_history 的成交，也能在看板「逐轮事件」
    里显示成独立成交流（如「成交 中国平安 卖 700股 @55.08｜已清仓 · 14:09成」）。

    按订单流时序重放，逐笔算出成交后的持仓数量与摊薄成本，供 fills 行显示
    「持 N 成本 X / 已清仓」。返回 {date: [fill_dict, ...]}。
    """
    try:
        from domains.order_exec.api import OrderStore
        from domains.matching.api import OrderStatus, Side
    except Exception:  # noqa: BLE001
        return {}

    # 按 created_at 时序取所有已成交订单（append 顺序即时序，load_orders 保序）
    filled = []
    for o in OrderStore(PROJECT_DIR / "data").load_orders():
        if o.status == OrderStatus.FILLED and o.filled_qty > 0 and o.filled_at:
            filled.append(o)
    filled.sort(key=lambda o: (str(o.filled_at), str(o.created_at)))

    names = names or _name_map()
    # 重放持仓：{symbol: [qty, cost_total]}
    pos: dict[str, list[float]] = {}
    by_date: dict[str, list[dict]] = {}
    for o in filled:
        sym = o.symbol
        qty, cost_total = pos.get(sym, [0.0, 0.0])
        pnl = None
        pnl_pct = None
        if o.side == Side.BUY:
            qty += o.filled_qty
            cost_total += o.notional + o.fee
        else:
            sell_qty = min(o.filled_qty, int(qty))
            if qty > 0:
                avg = cost_total / qty
                # 逐笔实现盈亏：卖出净价 − 卖出前含费加权平均成本（与 daily_pnl
                # 的已实现口径一致）；同日各笔之和 = 当天标题「已实现」（2026-12-22）
                basis = avg * sell_qty
                pnl = round((o.notional - o.fee) - basis, 2)
                # 盈亏比例 = 盈亏 ÷ 该笔成本（与历史持仓表 pnl_pct 口径一致）
                pnl_pct = round(pnl / basis * 100, 2) if basis > 0 else None
                cost_total -= basis
            qty -= sell_qty
            if qty <= 0:
                qty, cost_total = 0.0, 0.0
        pos[sym] = [qty, cost_total]
        avg_cost = (cost_total / qty) if qty > 0 else 0.0
        d = str(o.filled_at)[:10]
        by_date.setdefault(d, []).append({
            "symbol": sym,
            "name": names.get(sym, sym),
            "side": o.side.value,
            "qty": o.filled_qty,
            "price": o.filled_price,
            "pos_qty": int(qty),
            "cost": round(avg_cost, 4),
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "at": o.filled_at,
            "order_at": o.created_at,
            "risk_source": (getattr(o, "risk_source", "")
                            if "|RISK|" in str(getattr(o, "idem_key", "") or "")
                            else ""),
        })
    return by_date


def record_run(items: list[dict], pushed: int, failures: list[str],
               period_filter: str | None = None, started: datetime | None = None,
               fills: list[dict] | None = None,
               pending: list[dict] | None = None) -> None:
    """追加一条运行记录并刷新看板。任何异常都不应影响主流程。"""
    try:
        now = sh_now()
        st = trading_day_status(now)
        rec = {
            "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": st["date"],
            "time": now.strftime("%H:%M"),
            "cn": st["cn"],
            "hk": st["hk"],
            "scope": period_filter or "全部周期",
            "pushed": pushed,
            "failed": len(failures),
            "failures": failures[:10],
            "items": items,
            "fills": fills or [],   # 本轮模拟盘成交（买入/卖出）
            "pending": pending or [],   # 本轮结束时仍在挂单中的委托
        }
        HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _trim()
        render_board()
        # 扫描结束后自动把看板刷上腾讯文档云端（幂等、非阻塞，失败不影响主流程）。
        # 无论 WorkBuddy 自动化还是 launchd 兜底任务触发 main.py，都会走到这里。
        try:
            from domains.dashboard.api import push_board
            push_board()
        except Exception:  # noqa: BLE001 - 云端上传失败不影响扫描留档
            pass
    except Exception:  # noqa: BLE001 - 留档失败不影响推送
        pass


def _trim() -> None:
    try:
        lines = HISTORY.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_LINES:
            HISTORY.write_text("\n".join(lines[-MAX_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def _load() -> list[dict]:
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _weekday(date_str: str) -> str:
    try:
        return "周" + WEEKDAY[datetime.strptime(date_str, "%Y-%m-%d").weekday()]
    except (ValueError, IndexError):
        return ""


def _counts(items: list[dict]) -> dict:
    """单轮的状态计数：命中的不参与统计，四类之和等于标的数。"""
    lim = stale = flat = fail = 0
    for i in items:
        if i.get("signal"):
            continue
        st = str(i.get("status", ""))
        if st == "限频跳过":
            lim += 1
        elif st.startswith("失败"):
            fail += 1
        elif st.startswith("跳过"):
            stale += 1
        elif st == "无信号":
            flat += 1
    return {"lim": lim, "stale": stale, "flat": flat, "fail": fail, "total": len(items)}


def _dev_warn_pct() -> float:
    """追高提示阈值，读 config；读不到返回 0（表示不提示）。"""
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        return float((cfg.get("buy_filter") or cfg.get("indicator") or {}).get("ma7_dev_warn_pct", 0) or 0)
    except (OSError, ValueError, TypeError):
        return 0.0


def _disposition_tag(h: dict) -> str:
    """信号标签后的处置小标记：有非成交处置（如收盘撤单）时显示。

    status 形如「买入成交」「收盘撤单·未成交（...）」「无持仓」「T+1限制，跳过」
    「T+1限制，部分挂单」等。
    2026-12-09 用户改：只对「有 signal 但未成交」的处置显示提示；
    「无持仓」「T+1限制，跳过/部分挂单」不再带 ⚠（避免看板误以为买成了，
    也精简视觉）。成交类（买入成交/卖出成交）不标注。
    """
    st = str(h.get("status") or "")
    if not st or st.startswith("已推送"):
        return ""
    if st.startswith("买入成交") or st.startswith("卖出成交"):
        return ""            # 成交正常，不额外标注
    # 无持仓 / T+1限制 / 新口径不成交类 → 不带 ⚠（精简）
    if (st.startswith("无持仓") or st.startswith("T+1限制")
            or st.startswith("收盘轮买点") or st.startswith("挂单中·次日补单未成交")
            or st.startswith("风控卖出")):
        return f'<span class="dim" title="{_esc(st)}">{_esc(st)}</span>'
    # 其余（收盘撤单 / 未成交）→ 标一个 ⚠ 提示
    short = st.split("（")[0].strip()
    return f'<span class="dim" title="{_esc(st)}">⚠{_esc(short)}</span>'


@lru_cache(maxsize=1)
def _period_map() -> dict[str, str]:
    """code → 配置周期（m60 / daily / both）。读不到配置时返回空表。"""
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        return {str(s["code"]): str(s.get("period") or "both")
                for s in (cfg.get("symbols") or []) if isinstance(s, dict)}
    except (OSError, ValueError, TypeError):
        return {}


def _period_tag(code: str | None) -> str:
    """周期小标：m60 / 日线。both 与未知周期返回空串，保持旧样式。"""
    p = _period_map().get(str(code or ""), "")
    if p == "m60":
        return '<span class="ptag">m60</span>'
    if p == "daily":
        return '<span class="ptag daily">日线</span>'
    return ""


def _run_row(r: dict) -> str:
    items = r.get("items") or []
    c = _counts(items)
    hits = [i for i in items if i.get("signal")]

    parts = []
    if c["flat"]:
        parts.append(f'{c["flat"]} 无信号')
    if c["stale"]:
        parts.append(f'<span class="dim">{c["stale"]} 数据滞后</span>')
    if c["fail"]:
        parts.append(f'<b class="fail">{c["fail"]} 取数失败</b>')
    if c["lim"]:
        parts.append(f'<b class="lim">{c["lim"]} 限频跳过</b>')
    summary = (f'{c["total"]} 只 · ' + " · ".join(parts)) if parts else f'{c["total"]} 只'
    if not items:
        # 纯结算轮：本轮没扫标的，只把上一轮挂单撮合掉（成交必须保留，不能被过滤）
        summary = '<span class="dim">仅结算</span>'
    if r.get("manual"):
        # 事后手工补录的行（如「假定某时刻止损」的对账数据），标出来避免和真实扫描混淆
        summary += ' · <span class="dim">手工补录</span>'

    clock = str(r.get("ts", ""))[11:19] or r.get("time", "")
    fills = r.get("fills") or []
    pending = r.get("pending") or []
    # 顺序：本轮成交 → 挂单中 → 买卖点信号 → 本轮情况
    rows = []

    def ev_row(html: str, cls: str = "ev") -> str:
        return (f'<tr><td class="t">{_esc(clock)}</td>'
                f'<td class="{cls}">{html}</td></tr>')

    # 1) 本轮成交（每笔独立一行，展示在最上面）
    for f in fills:
        is_buy = str(f.get("side")) == "BUY"
        cls = "fill buy" if is_buy else "fill sell"
        act = "买" if is_buy else "卖"
        name = f.get("name") or f.get("symbol", "")
        qty = f.get("qty") or 0
        price = float(f.get("price") or 0)
        pos_qty = int(f.get("pos_qty") or 0)
        cost = float(f.get("cost") or 0)
        tail = ("已清仓" if pos_qty <= 0
                else f'持 {pos_qty} 成本 {cost:.2f}')
        at = str(f.get("at") or "")[11:16]
        order_at = str(f.get("order_at") or "")[11:16]
        if not order_at:
            order_at = _ORIGIN.get((f.get("symbol"), str(f.get("at") or "")),
                                   "")[11:16]
        if at and order_at and order_at != at:
            stamp = f' · {order_at}挂→{at}成'
        elif at:
            stamp = f' · {at}成'
        else:
            stamp = ""
        # 卖出成交行末尾追加该笔实现盈亏与比例（红涨绿跌，2026-12-22 用户要求；
        # 字号与 .fill 一致、常规字重，避免过大不协调）
        pnl_txt = ""
        if not is_buy and f.get("pnl") is not None:
            v = float(f["pnl"])
            pcls = "up" if v > 0 else ("down" if v < 0 else "flat")
            pct = f.get("pnl_pct")
            pct_txt = f" ({pct:+.2f}%)" if pct is not None else ""
            pnl_txt = (f' · 盈亏 <span class="fill-pnl {pcls}">'
                       f'{v:+,.2f}{pct_txt}</span>')
        # 风控卖点来源标签（2026-12-22：非 MA7 穿越卖点标出具体 R1~R4 原因）
        risk_txt = ""
        if not is_buy:
            rlabel = _risk_label(f.get("risk_source") or "")
            if rlabel:
                risk_txt = f'<span class="risk-src">{_esc(rlabel)}</span>'
        rows.append(ev_row(
            f'<span class="{cls}">成交 {_esc(name)} {act} '
            f'{qty}股 @{price:.2f}｜{tail}{stamp}</span>{risk_txt}{pnl_txt}'))

    # 2) 挂单中（每笔独立一行）
    for p in pending:
        is_buy = str(p.get("side")) == "BUY"
        cls = "pend buy" if is_buy else "pend sell"
        act = "买" if is_buy else "卖"
        name = p.get("name") or p.get("symbol", "")
        qty = int(p.get("qty") or 0)
        limit = float(p.get("limit") or 0)
        risk = "·风控" if p.get("risk") else ""
        at = str(p.get("at") or "")[11:16]
        at_txt = f' {at} 挂出' if at else ""
        risk_txt = ""
        if p.get("risk") and not is_buy:
            rlabel = _risk_label(p.get("risk_source") or "")
            if rlabel:
                risk_txt = f'<span class="risk-src">{_esc(rlabel)}</span>'
        rows.append(ev_row(
            f'<span class="{cls}">挂单中 {_esc(name)} {act}{risk} '
            f'{qty}股 @{limit:.2f}{at_txt}</span>{risk_txt}'))

    # 3) 买卖点信号：按时间聚合（同一轮次 = 同一时间点）。
    #    每个信号 tag 后直接跟状态灰色文案（用 _signal_status_text 从账本订单
    #    关联真实成交价/时间、挂单价/挂出时间；2026-12-09 用户改）。
    if hits:
        day = str(r.get("date") or r.get("ts") or "")[:10]
        sig_tags = []
        for h in hits:
            cls = "buy" if h["signal"] == "BUY" else "sell"
            txt = "B 买" if h["signal"] == "BUY" else "S 卖"
            name = h.get("name") or h.get("code", "")
            p = str(h.get("period") or "")
            period = "·日线" if p == "daily" else ("·m60" if p == "m60" else "")
            close = h.get("close")
            price = f"{float(close):.2f}" if isinstance(close, (int, float)) else ""
            tag = f'<span class="tag {cls}">{_esc(name)}{period} {txt} {price}</span>'
            # 状态灰色文案（直接跟在买卖点后面）：账本真实成交/挂单优先
            st = str(h.get("status") or "")
            label = _signal_status_text(h, day=day)
            if label:
                tag += f'<span class="dim" title="{_esc(st)}">{_esc(label)}</span>'
            # MA7 偏离预警（仅买点）
            ma7 = h.get("ma7")
            if (h["signal"] == "BUY" and isinstance(close, (int, float))
                    and isinstance(ma7, (int, float)) and ma7 > 0):
                dev = (float(close) / float(ma7) - 1) * 100
                if dev > _dev_warn_pct():
                    tag += f'<span class="warn" title="偏离 MA7 {dev:+.1f}%">⚠{dev:+.1f}%</span>'
            sig_tags.append(tag)
        rows.append(ev_row(
            f'<span class="sigwrap">{"".join(sig_tags)}</span>', cls="sigcell"))

    # 4) 本轮情况（汇总，放最下面）——账本成交流伪轮次不显示汇总，避免冗余
    if not (r.get("manual") and fills and not items):
        rows.append(ev_row(summary, cls="sm"))

    return "".join(rows)


def _split_cross_day(runs: list[dict], day: str, names: dict[str, str]) -> list[dict]:
    """跨日成交的展示归属处理（2026-12-22 用户确认）。

    跨日成交 = 挂单日 created_at 在本日、实际成交日 filled_at 晚于本日
    （如 15:00 挂单 → 次日 09:35 成交）：
    1. 成交信息只展示在真正成交日：去掉本日 run 里 at 不属于本日的 fills
       （成交日由当日 run 或 `_ledger_fills_by_date` 伪轮次展示）；
    2. 挂单日确有挂单（订单 created_at 在本日）→ 给该轮补一条「挂单中」事件，
       走现有 pending 渲染样式；
    3. 过滤后既无 items 也无 fills 的轮次丢弃。
    """
    out: list[dict] = []
    for r in runs:
        fills = r.get("fills") or []
        keep = [f for f in fills
                if not str(f.get("at") or "")[:10]
                or str(f.get("at") or "")[:10] == day]
        pending = list(r.get("pending") or [])
        seen = {(str(p.get("symbol")), str(p.get("at") or "")) for p in pending}
        extra: list[dict] = []
        for i in (r.get("items") or []):
            if not i.get("signal"):
                continue
            idem = (f"{i.get('code')}|{i.get('period') or ''}"
                    f"|{i.get('bar') or ''}|{i.get('signal')}")
            o = _ORDER_BY_IDEM.get(idem)
            if not o or o.get("status") != "FILLED":
                continue
            created_at = str(o.get("created_at") or "")
            filled_at = str(o.get("filled_at") or "")
            if created_at[:10] != day or not (filled_at[:10]
                                              and filled_at[:10] > day):
                continue
            sym = str(o.get("symbol") or i.get("code") or "")
            key = (sym, created_at)
            if key in seen:
                continue
            seen.add(key)
            extra.append({
                "symbol": sym,
                "name": str(i.get("name") or names.get(sym, sym)),
                "side": str(o.get("side") or ""),
                "qty": int(o.get("order_qty") or 0),
                "limit": round(float(o.get("limit_price") or 0), 3),
                "risk": "|RISK|" in str(o.get("idem_key") or idem),
                "risk_source": str(o.get("risk_source") or ""),
                "at": created_at,
            })
        if len(keep) == len(fills) and not extra:
            out.append(r)
            continue
        nr = dict(r)
        nr["fills"] = keep
        if extra:
            nr["pending"] = pending + extra
        if not (nr.get("items") or keep):
            continue
        out.append(nr)
    return out


def _dedupe_pending(runs: list[dict]) -> list[dict]:
    """同一股票当日只展示最新一条「挂单中」状态（2026-12-22 用户确认）。

    - 当日有成交（当日 runs 的 fills 含该股，含账本成交伪轮次）→ 该股当日
      不展示挂单中事件行，只展示成交那条；
    - 当日无成交 → 该股当日只保留最后一次挂单中（轮次时间最晚的一条；
      同一轮多笔取挂出时间最晚的一笔），其余轮次重复的挂单中行移除。
    跨日成交不受影响：挂单日当日无成交 → 保留挂单中；成交日只有成交。
    runs 需已按 ts 倒序；返回新列表，不改传入 dict 的 pending 原值。
    """
    filled = {str(f.get("symbol") or "")
              for r in runs for f in (r.get("fills") or [])}
    seen: set[str] = set(filled)
    out: list[dict] = []
    for r in runs:
        pend = r.get("pending") or []
        if not pend:
            out.append(r)
            continue
        # 同轮多笔按挂出时间倒序，最新的一笔优先保留
        keep_ids: set[int] = set()
        for p in sorted(pend, key=lambda x: str(x.get("at") or ""), reverse=True):
            sym = str(p.get("symbol") or "")
            if sym in seen:
                continue
            seen.add(sym)
            keep_ids.add(id(p))
        if len(keep_ids) == len(pend):
            out.append(r)
            continue
        nr = dict(r)
        nr["pending"] = [p for p in pend if id(p) in keep_ids]
        out.append(nr)
    return out


def _attach_unfilled_pending(runs: list[dict], day: str,
                             names: dict[str, str]) -> list[dict]:
    """当日挂单未成交的买单补一条「挂单中」事件行（2026-12-22 用户确认）。

    重放落盘 CANCELLED 订单后，账本可还原挂出时刻、股数与限价；scan_history
    的「收盘撤单·未成交」信号本身只带 limit/bar。这里把两者关联，补出
    「挂单中 名称 买 N股 @限价 HH:MM 挂出」事件行，放在当日最晚轮次（与
    被归位到该轮次的「当日未成交」灰字同轮展示），最终由 `_dedupe_pending`
    按同股票当日只留最新状态去重。不原地修改传入的 run dict。
    """
    cancel_items = [i for r in runs for i in (r.get("items") or [])
                    if str(i.get("status") or "").startswith("收盘撤单")]
    if not cancel_items:
        return runs
    existing = {(str(p.get("symbol") or ""), str(p.get("at") or ""))
                for r in runs for p in (r.get("pending") or [])}
    extra: list[dict] = []
    for i in cancel_items:
        sym = str(i.get("code") or "")
        idem = (f"{sym}|{i.get('period') or ''}"
                f"|{i.get('bar') or ''}|{i.get('signal') or ''}")
        o = _ORDER_BY_IDEM.get(idem)
        if not o or o.get("status") not in ("CANCELLED", "REJECTED"):
            continue
        at = str(o.get("created_at") or "")
        if at[:10] != day:
            continue
        qty = int(o.get("order_qty") or 0)
        limit = float(o.get("limit_price") or 0)
        if not sym or qty <= 0 or limit <= 0:
            continue
        key = (sym, at)
        if key in existing:
            continue
        existing.add(key)
        extra.append({
            "symbol": sym,
            "name": str(i.get("name") or names.get(sym, sym)),
            "side": str(o.get("side") or i.get("signal") or ""),
            "qty": qty,
            "limit": round(limit, 3),
            "risk": False,
            "at": at,
        })
    if not extra:
        return runs
    latest = max(runs, key=lambda x: x.get("ts", ""))
    out = []
    for r in runs:
        if r is latest:
            nr = dict(r)
            nr["pending"] = list(r.get("pending") or []) + extra
            out.append(nr)
        else:
            out.append(r)
    return out


def _attach_fill_pnl(runs: list[dict],
                     pnl_by_key: dict[tuple[str, str], float | None],
                     pct_by_key: dict[tuple[str, str], float | None] | None = None
                     ) -> list[dict]:
    """给 scan_history 自带的卖出成交补齐账本逐笔实现盈亏与比例（2026-12-22）。

    pnl_by_key = {(symbol, filled_at): pnl}、pct_by_key = {...: pnl_pct}，
    来自 `_ledger_fills_by_date`。账本伪轮次成交自带 pnl/pnl_pct；实盘/原记录
    fills 无此字段，按 (symbol, at) 关联补上后两类成交行统一展示。
    不原地修改传入的 run/fill dict。
    """
    pct_by_key = pct_by_key or {}
    out: list[dict] = []
    for r in runs:
        fills = r.get("fills") or []
        if not fills:
            out.append(r)
            continue
        new_fills: list[dict] = []
        changed = False
        for f in fills:
            if str(f.get("side")) == "SELL" and f.get("pnl") is None:
                key = (str(f.get("symbol") or ""), str(f.get("at") or ""))
                if key in pnl_by_key:
                    nf = dict(f)
                    nf["pnl"] = pnl_by_key[key]
                    if key in pct_by_key:
                        nf["pnl_pct"] = pct_by_key[key]
                    new_fills.append(nf)
                    changed = True
                    continue
            new_fills.append(f)
        if changed:
            nr = dict(r)
            nr["fills"] = new_fills
            out.append(nr)
        else:
            out.append(r)
    return out


def _trade_data(closes: dict[str, dict[str, float]] | None = None):
    """取模拟盘摘要；未启用或失败返回 None。closes 用于补齐区间收益。"""
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        if not (cfg.get("trade") or {}).get("enabled"):
            return None
        from domains.common.api import summary
        return summary(closes=closes)
    except Exception:  # noqa: BLE001 - 看板不能因为模拟盘数据缺失而崩
        return None


def _name_map() -> dict[str, str]:
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        return {str(s["code"]): str(s.get("name") or s["code"])
                for s in (cfg.get("symbols") or [])}
    except Exception:  # noqa: BLE001
        return {}


def _live_pending() -> list[dict]:
    """账本里当前仍在挂单中的委托（不等下一轮扫描，打开看板就能看到）。"""
    try:
        from domains.order_exec.api import OrderStore
        names = _name_map()
        return [{"symbol": o.symbol,
                 "name": names.get(o.symbol, o.symbol),
                 "side": o.side.value,
                 "qty": o.qty,
                 "limit": round(float(o.limit_price), 3),
                 "risk": "|RISK|" in (o.idem_key or ""),
                 "risk_source": getattr(o, "risk_source", ""),
                 "at": o.created_at}
                for o in OrderStore(PROJECT_DIR / "data").open_orders()]
    except Exception:  # noqa: BLE001
        return []


def _pending_line(rows: list[dict]) -> str:
    if not rows:
        return ""
    tags = []
    for p in rows:
        is_buy = str(p.get("side")) == "BUY"
        act = "买" if is_buy else "卖"
        risk = "·风控" if p.get("risk") else ""
        rlabel = ""
        if p.get("risk") and not is_buy:
            rlabel = _risk_label(p.get("risk_source") or "")
        risk_txt = f'<span class="risk-src">{_esc(rlabel)}</span>' if rlabel else ""
        clock = str(p.get("at", ""))[11:16]
        tags.append(f'<b>{_esc(p.get("name") or p.get("symbol"))}</b> '
                    f'{act}{risk} {int(p.get("qty") or 0)}股 @{float(p.get("limit") or 0):.2f}'
                    f'{risk_txt}'
                    f'<span class="dim"> · {clock} 挂出</span>')
    return ('<div class="pending-line">仍在挂单中 ' + str(len(rows)) + ' 笔：'
            + "　|　".join(tags) + '</div>')


def _observe_symbols() -> list[tuple[str, str]]:
    """从 config.yaml 读 mode==observe 的标的 → [(code, name), ...]。只读、异常吞掉。"""
    try:
        import yaml
        cfg = yaml.safe_load((PROJECT_DIR / "config.yaml").read_text(encoding="utf-8")) or {}
        return [(str(s["code"]), str(s.get("name") or s["code"]))
                for s in (cfg.get("symbols") or [])
                if isinstance(s, dict) and str(s.get("mode") or "trade") == "observe"
                and s.get("code")]
    except Exception:  # noqa: BLE001
        return []


def _pct_change(closes: dict[str, float], trade_days: int = 0,
                natural_days: int = 0) -> tuple[float | None, str]:
    """涨跌：最近收盘 vs 基准收盘；返回 (pct, 截止日期)。

    trade_days>0 → N 个交易日前；natural_days>0 → N 个自然日前的最近收盘；
    都不传则与上一交易日比（当日涨跌）。数据不足返回 (None, 最近日期)。
    """
    if not closes:
        return None, ""
    dates = sorted(closes)
    last = dates[-1]
    if natural_days > 0:
        cutoff = (date.fromisoformat(last) - timedelta(days=natural_days)).isoformat()
        earlier = [d for d in dates if d <= cutoff]
        if not earlier:
            return None, last
        base_d = earlier[-1]
    else:
        idx = -2 if trade_days <= 0 else -1 - trade_days
        if len(dates) < abs(idx):
            return None, last
        base_d = dates[idx]
    base, cur = closes[base_d], closes[last]
    if not base:
        return None, last
    return (cur / base - 1) * 100, last


def _week_pct(closes: dict[str, float]) -> tuple[float | None, str]:
    """近一周：最近收盘 vs 5 个交易日前收盘（保留旧调用）。"""
    return _pct_change(closes, trade_days=5)


def _observe_block(closes: dict[str, dict[str, float]]) -> str:
    """仅观察标的 · 当日/近一周/近一月涨跌（持仓表下方），用日线缓存算，零新增请求。"""
    syms = _observe_symbols()
    if not syms:
        return ""
    rows = []
    for code, name in syms:
        series = closes.get(code) or {}
        day_pct, asof = _pct_change(series)                     # 当日
        week_pct, _ = _pct_change(series, trade_days=5)         # 近一周
        month_pct, _ = _pct_change(series, natural_days=30)     # 近一月
        cells = []
        for pct in (day_pct, week_pct, month_pct):
            txt = f"{pct:+.2f}%" if pct is not None else "—"
            cls = "up" if (pct or 0) > 0 else ("down" if (pct or 0) < 0 else "flat")
            cells.append(f'<td class="num {cls}">{txt}</td>')
        rows.append(
            f'<tr><td class="nm">{_esc(name)}<span class="code">{_esc(code)}</span></td>'
            + "".join(cells)
            + f'<td class="num"><span class="dim">{_esc(asof or "—")}</span></td></tr>')
    head = f'仅观察标的 · 涨跌（{len(rows)} 只）'
    return ('<div class="card"><h2>' + head + '</h2>'
            '<table><thead><tr><th>标的</th>'
            '<th style="text-align:right">当日涨跌</th>'
            '<th style="text-align:right">近一周涨跌</th>'
            '<th style="text-align:right">近一月涨跌</th>'
            '<th style="text-align:right">数据截止</th></tr></thead><tbody>'
            + "".join(rows) + '</tbody></table></div>')


def _positions_block(d) -> str:
    """当前持仓盈亏表。"""
    if not d:
        return ""
    rows = d.get("positions") or []
    if not rows:
        return ('<div class="card"><h2>当前持仓盈亏</h2>'
                '<p class="empty">空仓中</p></div>')
    body = []
    for p in rows:
        pnl_cls = "up" if p["pnl"] > 0 else ("down" if p["pnl"] < 0 else "flat")
        hd = p.get("hold_days")
        hd_txt = f'{int(hd)} 天' if hd is not None else "—"
        body.append(
            f'<tr><td class="nm">{_esc(p["name"])}{_period_tag(p["symbol"])}'
            f'<span class="code">{_esc(p["symbol"])}</span></td>'
            f'<td class="num">{p["qty"]}</td>'
            f'<td class="num">{p["cost"]:.2f}</td>'
            f'<td class="num">{p["price"]:.2f}</td>'
            f'<td class="num">{p["value"]:,.2f}</td>'
            f'<td class="num {pnl_cls}">{p["pnl"]:+,.2f}</td>'
            f'<td class="num {pnl_cls}">{p["pnl_pct"]:+.2f}%</td>'
            f'<td class="num"><span class="dim">'
            f'{_esc(str(p.get("last_buy") or "—"))}</span></td>'
            f'<td class="num"><span class="dim">{hd_txt}</span></td></tr>')
    return ('<div class="card"><h2>当前持仓盈亏（' + str(len(rows)) + ' 只）</h2>'
            '<table><thead><tr><th>标的</th><th style="text-align:right">数量</th>'
            '<th style="text-align:right">成本价</th><th style="text-align:right">现价</th>'
            '<th style="text-align:right">市值</th><th style="text-align:right">盈亏额</th>'
            '<th style="text-align:right">盈亏%</th>'
            '<th style="text-align:right">最近买入时间</th>'
            '<th style="text-align:right">持仓时间</th></tr></thead><tbody>'
            + "".join(body) + '</tbody></table></div>')


def _history_block(d) -> str:
    """历史持仓盈亏表：已实现盈亏，**已清仓与部分卖出整行并列**。

    部分卖出（仍有持仓）在「余仓」列标出剩余股数，不再用脚注小字提示。
    """
    if not d:
        return ""
    closed = d.get("closed") or []
    partial = d.get("partial") or []
    rows = sorted(closed + partial,
                  key=lambda r: str(r.get("last_sell_at") or ""), reverse=True)
    if not rows:
        return ('<div class="card"><h2>历史持仓盈亏</h2>'
                '<p class="empty">暂无已实现盈亏</p></div>')

    total = round(sum(float(r.get("pnl") or 0) for r in rows), 2)
    tcls = "up" if total > 0 else ("down" if total < 0 else "flat")
    head = (f'历史持仓盈亏（{len(rows)} 只 · 已实现合计 '
            f'<b class="{tcls}">{total:+,.2f}</b>）')

    body = []
    for r in rows:
        pnl_cls = "up" if r["pnl"] > 0 else ("down" if r["pnl"] < 0 else "flat")
        pct = r.get("pnl_pct")
        pct_txt = f'{pct:+.2f}%' if pct is not None else "—"
        avg = r.get("avg_hold_days")
        avg_txt = f'{float(avg):.1f} 天' if avg is not None else "—"
        remain = int(r.get("remain") or 0)
        remain_txt = (f'{remain} 股' if remain > 0
                      else '<span class="dim">已清仓</span>')
        body.append(
            f'<tr><td class="nm">{_esc(r["name"])}{_period_tag(r["symbol"])}'
            f'<span class="code">{_esc(r["symbol"])}</span></td>'
            f'<td class="num">{r["qty"]}</td>'
            f'<td class="num">{r["buy_avg"]:.2f}</td>'
            f'<td class="num">{r["sell_avg"]:.2f}</td>'
            f'<td class="num {pnl_cls}">{r["pnl"]:+,.2f}</td>'
            f'<td class="num {pnl_cls}">{pct_txt}</td>'
            f'<td class="num">{remain_txt}</td>'
            f'<td class="num"><span class="dim">'
            f'{_esc(str(r.get("last_sell") or "—"))}</span></td>'
            f'<td class="num"><span class="dim">{avg_txt}</span></td></tr>')

    return ('<div class="card"><h2>' + head + '</h2>'
            '<table><thead><tr><th>标的</th><th style="text-align:right">卖出数量</th>'
            '<th style="text-align:right">买入均价</th><th style="text-align:right">卖出均价</th>'
            '<th style="text-align:right">已实现盈亏</th>'
            '<th style="text-align:right">盈亏%</th>'
            '<th style="text-align:right">余仓</th>'
            '<th style="text-align:right">最近卖出时间</th>'
            '<th style="text-align:right">平均持仓时间</th></tr></thead><tbody>'
            + "".join(body) + '</tbody></table></div>')


def _trade_bar(d) -> str:
    """顶部模拟盘概览条：投入/市值/盈亏/仓位/区间收益。"""
    if not d:
        return ""

    def cls(v):
        return "up" if v > 0 else ("down" if v < 0 else "flat")

    pnl_cls = cls(d["pnl"])
    pct = d.get("pnl_pct")
    pnl_txt = f'{d["pnl"]:+,.2f}（{pct:+.2f}%）' if pct is not None else f'{d["pnl"]:+,.2f}' 
    items = [
        ("总投入", f'{d["invested"]:,.2f}', ""),
        ("持仓市值", f'{d["market_value"]:,.2f}', ""),
        ("总盈亏", pnl_txt, pnl_cls),
        ("仓位", f'{d["position_ratio"]:.2f}%', ""),
    ]
    for p in d["periods"]:
        v = p["value"]
        if v is None:
            items.append((p["label"], "数据不足", "dim"))
        else:
            items.append((p["label"], f"{v:+.2f}%", cls(v)))

    cells = "".join(
        f'<div><span>{_esc(k)}</span><b class="{c}">{_esc(v)}</b></div>'
        for k, v, c in items)
    return f'<div class="trade-bar">{cells}</div>'


def render_board() -> Path:
    recs = _load()
    _load_origin()
    # 最多展示最近 KEEP_DAYS 天（约一个月）：相对今天往前 KEEP_DAYS 天的窗口。
    # 2026-12-09 用户改：由「最近 N 个不同日期」改为「相对今天的日期窗口」，
    # 语义更准确（数据稀疏时不会因去重而拉长跨度）。
    cutoff = (sh_now() - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    recs = [r for r in recs if str(r.get("date", "")) >= cutoff]

    by_date: dict[str, list[dict]] = {}
    for r in recs:
        by_date.setdefault(r.get("date", ""), []).append(r)

    total_hits = sum(1 for r in recs for i in (r.get("items") or []) if i.get("signal"))

    # 本地日线缓存只读加载一次，供区间收益回算、每日浮盈亏与观察区涨跌共用，
    # 全程不请求行情接口。构建提前到 _trade_data 之前（2026-12-13）。
    closes: dict[str, dict[str, float]] = {}
    try:
        from domains.data_feed.api import KlineCache
        cache = KlineCache()
        for sym in _name_map():
            df = cache.load(sym, "daily")
            if df is None or df.empty:
                continue
            closes[sym] = {str(t.date()): float(c)
                           for t, c in zip(df["time"], df["close"])}
    except Exception:  # noqa: BLE001 - 看板不能因行情缓存缺失而崩
        closes = {}

    trade_data = _trade_data(closes=closes)
    trade_bar = _trade_bar(trade_data)
    # 收盘市场总结：按交易日嵌入每日详情块（每天一份、读当天快照，历史不被 latest 覆盖）。
    # 取 day_line 与样式，任一失败都不影响看板主结构。
    try:
        from domains.market_trend.api import day_line as _mt_day_line, DAY_STYLE as _mt_day_style
        from domains.industry_trend.api import tabs_html as _it_tabs_html, DAY_STYLE as _it_day_style
        trend_style = _mt_day_style + _it_day_style
    except Exception:  # noqa: BLE001 - 总结块不影响看板主结构
        _mt_day_line, _it_tabs_html, trend_style = None, None, ""
    positions_block = _positions_block(trade_data)
    history_block = _history_block(trade_data)
    pending_line = _pending_line(_live_pending())

    # 每个交易日详情的双口径盈亏：已实现从订单流重放；浮盈亏用本地日线缓存
    # 的收盘价（当日用账户 last_price），全程只读、不请求行情接口。
    try:
        from domains.common.api import daily_pnl
        today_prices = {str(p["symbol"]): float(p["price"])
                        for p in (trade_data or {}).get("positions", [])
                        if p.get("price")}
        day_pnl = daily_pnl(closes=closes, today_prices=today_prices)
    except Exception:  # noqa: BLE001 - 看板不能因统计缺失而崩
        day_pnl = {}

    # 仅观察标的区：用上面同一份日线缓存算涨跌，零新增请求（2026-12-12）
    observe_block = _observe_block(closes)

    # 代码 → 名称：配置表 + scan_history items 兜底（已移出配置的历史标的
    # 如 002180 也能显示名称，2026-12-22）。
    names = _name_map()
    for r in recs:
        for i in (r.get("items") or []):
            if i.get("code") and i.get("name"):
                names.setdefault(str(i["code"]), str(i["name"]))

    # 账本成交流（补挂/风控/手动等不经 scan_history 的成交）按成交日分组。
    # 为每笔成交生成独立伪轮次，使其在看板「逐轮事件」里显示成独立成交流
    # （2026-12-09 用户要求）；与 scan_history 自带 fills 按 (symbol, at) 去重。
    ledger_fills = _ledger_fills_by_date(names)
    # 账本逐笔实现盈亏 {(symbol, filled_at): pnl}，供 scan_history 自带成交补显示
    pnl_by_key = {(f["symbol"], str(f["at"])): f.get("pnl")
                  for day_fills in ledger_fills.values() for f in day_fills}
    pct_by_key = {(f["symbol"], str(f["at"])): f.get("pnl_pct")
                  for day_fills in ledger_fills.values() for f in day_fills}

    blocks = []
    for d in sorted(by_date, reverse=True):
        # 保留：有扫描项的轮次 + 有成交的纯结算轮次（成交不能因为 items 为空而消失）
        runs = sorted([r for r in by_date[d]
                       if r.get("items") or r.get("fills")],
                      key=lambda x: x.get("ts", ""), reverse=True)
        # 跨日成交展示归属：成交只展示在成交日；挂单日确有挂单则补「挂单中」事件
        runs = _split_cross_day(runs, d, names)
        if not runs:
            continue
        # 去重键：scan_history 已记录的成交
        seen = {(str(f.get("symbol")), str(f.get("at")))
                for r in runs for f in (r.get("fills") or [])}
        # 账本里属于当天、且未被 scan_history 记录的成交 → 独立伪轮次
        for f in ledger_fills.get(d, []):
            key = (str(f.get("symbol")), str(f.get("at")))
            if key in seen:
                continue
            seen.add(key)
            runs.append({
                "ts": str(f.get("at")),
                "date": d,
                "items": [],
                "fills": [f],
                "pending": [],
                "manual": True,      # 标「手工补录」角标，和扫描轮区分
            })
        # 按时间重新排序（伪轮次插入到正确位置）
        runs.sort(key=lambda x: x.get("ts", ""), reverse=True)

        # 收盘撤单统一显示在当日收盘时间点（2026-12-09 用户改）：
        # 挂单未成交的撤单本质发生在收盘后，应从信号产生轮次移到当日最晚轮次。
        # 12-08 无 18:30 补录轮次时，落在当日最后一个交易轮次（如 15:00）。
        cancel_items = [i for r in runs for i in (r.get("items") or [])
                        if str(i.get("status") or "").startswith("收盘撤单")]
        if cancel_items:
            # 当日最晚轮次（ts 最大）
            latest = max(runs, key=lambda x: x.get("ts", ""))
            for r in runs:
                items = r.get("items") or []
                removed = [i for i in items
                           if str(i.get("status") or "").startswith("收盘撤单")]
                if removed:
                    r["items"] = [i for i in items if i not in removed]
                    # 从原轮次移除后，若该轮无 items 且无 fills，保留（结算轮仍显示）
            latest.setdefault("items", []).extend(cancel_items)
        # 当日未成交挂单补「挂单中」事件行（与「当日未成交」灰字同轮展示，2026-12-22）
        runs = _attach_unfilled_pending(runs, d, names)
        # 同一股票当日只展示最新挂单中状态：有成交不显示挂单中；未成交只留最后一次
        runs = _dedupe_pending(runs)
        # 卖出成交行展示该笔实现盈亏（scan_history 自带成交按 (symbol, at) 补账本 pnl）
        runs = _attach_fill_pnl(runs, pnl_by_key, pct_by_key)
        if not runs:
            continue
        hits_day = sum(1 for r in runs for i in (r.get("items") or []) if i.get("signal"))
        lim_runs = sum(1 for r in runs if _counts(r.get("items") or [])["lim"] > 0)

        pn = day_pnl.get(d) or {}
        sells = int(pn.get("sells") or 0)
        if sells:
            rv = float(pn.get("realized") or 0.0)
            rcls = "up" if rv > 0 else ("down" if rv < 0 else "flat")
            realized_txt = (f'已实现 <b class="{rcls}">{rv:+,.2f}</b>'
                            f'（{sells} 笔卖出）')
        else:
            realized_txt = '已实现 <span class="dim">—（0 笔卖出）</span>'
        fv, tv = pn.get("float"), pn.get("total")
        if fv is None or tv is None:
            total_txt = '<span class="dim">当日合计 —</span>'
        else:
            tcls = "up" if tv > 0 else ("down" if tv < 0 else "flat")
            total_txt = f'当日合计 <b class="{tcls}">{tv:+,.2f}</b>'

        meta = [realized_txt + ' · ' + total_txt]
        if hits_day:
            meta.append(f"命中 {hits_day} 条")
        if lim_runs:
            meta.append(f'<span class="warn">{lim_runs} 轮受限频影响</span>')
        head = (f'<div class="day-head"><b>{_esc(d[5:])}</b>'
                f'<span>{_esc(_weekday(d))}</span>'
                f'<span class="runs">{len(runs)} 轮</span>'
                f'<span class="meta">{" · ".join(meta)}</span></div>')

        table = ('<table class="runs"><thead><tr><th>时间</th><th>事件</th></tr></thead>'
                 '<tbody>' + "".join(_run_row(r) for r in runs) + '</tbody></table>')
        # 收盘市场总结：当日三 Tab 快照内嵌到该交易日详情块，历史每天各自保留（互不覆盖）
        try:
            t1 = _mt_day_line(d) if _mt_day_line else ""
            mt_line = _it_tabs_html(d, t1) if _it_tabs_html else t1
        except Exception:  # noqa: BLE001 - 单日总结失败不影响该日扫描记录
            mt_line = ""
        blocks.append(f'<section class="day">{head}{mt_line}{table}</section>')

    if not blocks:
        blocks = ['<p class="none" style="margin-top:20px">还没有扫描记录。'
                  '跑一次 <code>python main.py</code> 就会出现在这里。</p>']

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>波段扫描看板</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--ink:#1a1d21;--dim:#8a9099;--line:#e8eaee;--red:#d92b2b;--grn:#12855a}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1040px;margin:0 auto;padding:30px 20px 60px}}
h1{{font-size:22px;margin:0 0 4px}}
.sub{{color:var(--dim);font-size:12.5px;margin-bottom:20px}}
.headline{{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}}
.setting-btn{{display:inline-block;flex:none;padding:6px 14px;border:1px solid var(--line);
  border-radius:8px;background:var(--card);color:#4b5563;font-size:13px;text-decoration:none;white-space:nowrap}}
.setting-btn:hover{{border-color:#2563eb;color:#2563eb}}
.day{{background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:14px;overflow:hidden}}
.day-head{{display:flex;align-items:baseline;gap:8px;padding:12px 16px;border-bottom:1px solid #f2f3f5;flex-wrap:wrap}}
.day-head b{{font-size:16px;letter-spacing:.5px}}
.day-head span{{font-size:12px;color:var(--dim)}}
.day-head .runs{{background:#f2f4f7;border-radius:20px;padding:1px 8px}}
.day-head .meta{{margin-left:auto;font-size:12px;color:#6b7280}}
.day-head .warn{{color:#c2410c}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
/* 逐轮记录改为「时间 + 事件」两列流水式（每行一个事件：成交/挂单/信号） */
table.runs{{table-layout:fixed}}
table.runs th:nth-child(1),table.runs td:nth-child(1){{width:70px}}
table.runs th:nth-child(2),table.runs td:nth-child(2){{width:auto}}
th{{text-align:left;padding:7px 16px;font-size:11.5px;color:var(--dim);font-weight:500;background:#fbfbfc;white-space:nowrap}}
th:nth-child(3){{text-align:right}}
td{{padding:9px 16px;border-top:1px solid #f4f5f7;vertical-align:top}}
td.t{{color:#6b7280;font-variant-numeric:tabular-nums;width:62px;white-space:nowrap}}
/* 流水式事件行：每行一个事件，禁止折行（用户 2026-12-09 要求：时间+事件两列） */
td.ev{{white-space:nowrap;line-height:1.9}}
td.ev .dim{{white-space:nowrap}}
/* 买卖点信号聚合行：tag 之间自动换行（flex），但每个 tag 自身不折行 */
td.sigcell{{white-space:normal}}
.sigwrap{{display:flex;flex-wrap:wrap;align-items:center;gap:4px 2px;line-height:1.9}}
.sigwrap .tag{{white-space:nowrap;margin-right:2px}}
.sigwrap .warn{{white-space:nowrap}}
.sigwrap .dim{{white-space:nowrap}}
td.sm{{color:#6b7280;font-size:12.5px;white-space:nowrap}}
.tag{{display:inline-block;padding:1px 9px;border-radius:20px;font-size:12.5px;font-weight:600;margin-right:6px;white-space:nowrap}}
.tag.buy{{background:#fdecec;color:var(--red)}}
.tag.sell{{background:#e9f6f0;color:var(--grn)}}
.dash{{color:#c7ccd3}}
.lim{{color:#c2410c}}
.fail{{color:#b91c1c}}
.dim{{color:#a3a9b3}}
/* 风控卖点来源标签（2026-12-22：R1~R4 具体原因） */
.risk-src{{display:inline-block;margin-left:6px;padding:0 5px;border-radius:4px;
  font-size:11.5px;color:#b45309;background:#fff7ed;white-space:nowrap}}
.trade-bar{{display:flex;flex-wrap:wrap;gap:6px 22px;background:var(--card);border:1px solid var(--line);
  border-radius:12px;padding:12px 16px;margin-bottom:14px}}
.trade-bar div{{min-width:74px}}
.trade-bar span{{display:block;font-size:11px;color:var(--dim)}}
.trade-bar b{{font-size:15px;font-variant-numeric:tabular-nums;font-weight:600}}
.trade-bar .up{{color:var(--red)}} .trade-bar .down{{color:var(--grn)}}
.trade-bar .flat{{color:#4b5563}} .trade-bar .dim{{color:#a3a9b3;font-size:13px}}
.pend{{display:inline-block;padding:1px 8px;border-radius:6px;font-size:12.5px;
  font-variant-numeric:tabular-nums;margin:0 6px 2px 0;
  background:#fff4e5;color:#b45309;border:1px dashed #f0c48a}}
.pending-line{{background:#fffaf2;border:1px solid #f5e3c8;border-radius:10px;
  padding:9px 14px;margin-bottom:14px;font-size:13px;color:#8a5a12}}
.pending-line b{{font-weight:600}}
.fill{{white-space:nowrap}}
.fill{{display:inline-block;padding:1px 8px;border-radius:6px;font-size:12.5px;
  font-variant-numeric:tabular-nums;margin-right:6px}}
.fill.buy{{background:#fdecec;color:var(--red)}}
.fill.sell{{background:#e9f6f0;color:var(--grn)}}
.fill-pnl{{font-size:12.5px;font-variant-numeric:tabular-nums}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;
  margin-bottom:14px;overflow:hidden}}
.card h2{{font-size:13px;margin:0;padding:11px 16px;border-bottom:1px solid #f2f3f5;
  color:#4b5563;font-weight:600}}
td.nm{{font-weight:500}}
td.nm .code{{color:var(--dim);font-size:11.5px;margin-left:6px;font-weight:400}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
.up{{color:var(--red)}} .down{{color:var(--grn)}} .flat{{color:#4b5563}}
.warn{{display:inline-block;margin-left:4px;padding:0 5px;border-radius:4px;
  background:#fff4e5;color:#c2410c;font-size:11.5px;font-weight:600;vertical-align:middle}}
.ptag{{display:inline-block;margin-left:6px;padding:0 5px;border-radius:4px;
  background:#eef2f7;color:#4b5563;font-size:10.5px;font-weight:600;vertical-align:middle}}
.ptag.daily{{background:#eaf5ef;color:#12775a}}
.empty{{margin:0;padding:18px 16px;color:var(--dim);font-size:13.5px}}
.none{{margin:0;padding:14px 16px;color:var(--dim);font-size:13.5px}}
code{{background:#f2f4f7;padding:1px 6px;border-radius:4px;font-size:12.5px}}
{trend_style}
</style></head><body><div class="wrap">
<div class="headline">
<div style="flex:1;min-width:0">
<h1>波段扫描看板</h1>
<div class="sub">逐轮记录 · 最近 30 天共命中 {total_hits} 条 · 更新于 {sh_now().strftime("%m-%d %H:%M")}</div>
</div>
<a class="setting-btn" href="{SETTINGS_URL}" target="_blank" rel="noopener">设置</a>
</div>
<div class="sub" style="margin-top:-14px">一轮一行：<b>本轮信号</b>＝这一轮识别到的 B/S 点；<b>本轮成交</b>＝这一轮撮合确认的成交（多半来自前几轮挂的单，角标为「挂→成」时刻），两者标的不同属正常。<br>
周期标识：标的后的 <b>·m60</b>＝60 分钟标的，<b>·日线</b>＝日线标的（每只标的只跑一个周期，m60 与日线分别独立扫描）。</div>
{trade_bar}
{pending_line}
{positions_block}
{observe_block}
{history_block}
{''.join(blocks)}
</div></body></html>"""

    BOARD.parent.mkdir(parents=True, exist_ok=True)
    BOARD.write_text(html, encoding="utf-8")
    return BOARD


if __name__ == "__main__":
    path = render_board()
    print(f"已生成 {path}")

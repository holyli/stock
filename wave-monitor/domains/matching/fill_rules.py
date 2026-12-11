"""撮合规则的单一实现：实盘 TradeEngine 与重放 replay_recent 共用。

背景（2026-12-09）：
- 实盘撮合在 trade_engine.py（实时价 quote + 当日收盘撤单 + 风控）。
- 重放在 replay_recent.py 里曾重写一套简化撮合，两套独立实现反复漂移：
  · 688836 宇树科技 12-08 挂 722.02，当日最低 730（应撤单），
    重放却取了次日 706.22 误判成交（跨日后视偏差）。
  · 卖点下浮限价、次日补单等新规则也曾漏同步。
- parity 检查过去只查「函数/字符串是否存在」，查不出这类行为差异。

本模块把**限价计算 + 成交判定 + 时间边界**抽成纯函数（无 IO、无当前时间），
实盘与重放都调用它，从根上消除漂移。规则变更只改这里，两边自动同步。

核心口径（与 config.yaml trade.order 一致）：
- 买限价 = min(信号价×(1+limit_pct), 信号价×(1+max_slip), 昨收×(1+chase_pct))
- 卖限价 = max(信号价×(1-limit_pct), 信号价×(1-max_slip))，港股 3 位/A 股 2 位
- 成交判定（当日会话内）：
  · 信号价已触限 → FILLED @ 信号价（现价成交，实盘 match_instant 口径）
  · 后续当日价触及 → FILLED @ 限价
  · 当日收盘前未触及 → 买单 CANCELLED（收盘撤单）/ 卖单 PENDING（挂单中待补单）

★ 时间边界由 `within_session()` 强制：只保留信号当日收盘前的 K 线。
  调用方若传跨日 K 线，必须先用本函数过滤——这是防后视偏差的唯一入口。
"""

from __future__ import annotations

# 各市场收盘时刻（撮合窗口终点，与 config trade.match.window / order_window 一致）
SESSION_CLOSE = {"cn": "15:00", "hk": "16:00"}


def session_close(market: str) -> str:
    """该市场的撮合会话终点（HH:MM）。"""
    return SESSION_CLOSE.get(market, SESSION_CLOSE["cn"])


def within_session(bars: list[dict], day: str, market: str) -> list[dict]:
    """过滤出信号当日收盘前的 K 线——防跨日后视偏差的唯一入口。

    bars: [{"time": "YYYY-MM-DD HH:MM:SS", "low": ..., "high": ..., "close": ...}, ...]
    day:  信号交易日 "YYYY-MM-DD"
    只保留 time 的日期 == day 且时刻 <= 该市场收盘时刻的 K 线。
    次日及以后的 K 线一律排除（实盘收盘就撤单，不会拿次日价格成交）。
    """
    close = session_close(market)
    out = []
    for b in bars:
        ts = str(b.get("time") or "")
        if ts[:10] != day:
            continue
        hhmm = ts[11:16]
        if hhmm and hhmm <= close:
            out.append(b)
    return out


def buy_limit(live: float, signal_price: float, prev_close: float,
              cfg: dict, market: str = "cn") -> float:
    """买单限价：三重封顶 min(实时价×1.002, 信号价×1.01, 昨收×1.03)。

    live:         实时价（实盘 quote；重放=信号K线收盘价）
    signal_price: 信号确认价（实盘/重放都是信号K线收盘价）
    prev_close:   上一交易日收盘价，<=0 时不参与 min（避免 0 压顶）
    """
    order_cfg = (cfg.get("trade") or {}).get("order") or cfg.get("order") or {}
    limit_pct = float(order_cfg.get("limit_pct", 0.002))
    max_slip = float(order_cfg.get("max_slip_pct", 0.01))
    chase_pct = float(order_cfg.get("chase_prev_close_pct", 3.0)) / 100.0
    caps = [live * (1 + limit_pct), signal_price * (1 + max_slip)]
    if prev_close > 0:
        caps.append(prev_close * (1 + chase_pct))
    return min(caps)


def sell_limit(live: float, signal_price: float, cfg: dict,
               market: str = "cn") -> float:
    """当日卖单限价：max(实时价×(1-limit_pct), 信号价×(1-max_slip))，港3位/A2位。

    ★ 只用于「当日卖单」。次日补单（尤其 m60）不得用本函数：信号价×(1-max_slip)
      会形成下浮 1% 的下限，补单时旧信号价往往高于次日实时价，导致限价虚高、
      次日盘中根本触及不到（2026-12-10 赣锋锂业 002460 案例）。
    """
    order_cfg = (cfg.get("trade") or {}).get("order") or cfg.get("order") or {}
    limit_pct = float(order_cfg.get("limit_pct", 0.002))
    max_slip = float(order_cfg.get("max_slip_pct", 0.01))
    limit = max(live * (1 - limit_pct), signal_price * (1 - max_slip))
    return round(limit, 3 if market == "hk" else 2)


def sell_limit_backfill(live: float, cfg: dict, market: str = "cn") -> float:
    """次日补单卖单限价：实时价×(1-limit_pct)，**不受信号价下浮 1% 限制**。

    背景（2026-12-10 用户口径）：
    - m60 卖点补单是最后一次机会（后续不会再补单），若还按 sell_limit 的
      「信号价×(1-max_slip)」兜底，旧信号价高于次日实时价时挂单价虚高、
      次日盘中触及不到，等于白白放弃卖出（002460：信号 33.34→限价 33.01，
      次日开盘 32.63/最高 32.93，永远差 0.08 不成交）。
    - 故补单限价只按补单当下实时价（重放=次日首根 K 线开盘价，≈9:35）下浮
      limit_pct；这条口径与实盘 trade_engine.refill_cancelled_sells 完全一致。
    - 当日卖单、日线补单仍走 sell_limit，逻辑不变。
    """
    order_cfg = (cfg.get("trade") or {}).get("order") or cfg.get("order") or {}
    limit_pct = float(order_cfg.get("limit_pct", 0.002))
    return round(live * (1 - limit_pct), 3 if market == "hk" else 2)


def judge_fill_timed(side: str, signal_price: float, limit: float,
                     bars: list[dict], day: str, market: str,
                     signal_time: str = "") -> tuple[str, float | None, str]:
    """成交判定 + 真实成交时间（唯一实现）。

    在 judge_fill 基础上返回第三项 fill_time（成交时刻），口径：
      - 信号确认价已触限 → 挂单当下即时成交，fill_time = signal_time（传入的挂单时刻）
      - 当日后续 K 线触及限价 → fill_time = **最先触及那根 K 线的 time**（不再用挂单时点，
        否则成交时间早于真实触及、时间倒挂，2026-12-10 用户口径）
      - 未触及 → fill_time = ""

    bars 可含跨日，本函数用 within_session 过滤，只看信号当日收盘前。
    """
    if side == "BUY":
        if signal_price <= limit:
            return "FILLED", signal_price, signal_time
        session = within_session(bars, day, market)
        for b in session:
            low = float(b.get("low") if b.get("low") is not None else b.get("close", 0))
            if low <= limit:
                return "FILLED", limit, str(b.get("time", ""))[:19]
        return "CANCELLED", None, ""

    if side == "SELL":
        if signal_price >= limit:
            return "FILLED", signal_price, signal_time
        session = within_session(bars, day, market)
        for b in session:
            high = float(b.get("high") if b.get("high") is not None else b.get("close", 0))
            if high >= limit:
                return "FILLED", limit, str(b.get("time", ""))[:19]
        return "PENDING", None, ""

    raise ValueError(f"未知方向: {side}")


def judge_fill(side: str, signal_price: float, limit: float,
               bars: list[dict], day: str, market: str) -> tuple[str, float | None]:
    """judge_fill_timed 的两元组兼容版（丢弃成交时间）。

    保留给现有单测与调用方；需要成交时间请用 judge_fill_timed。
    """
    status, price, _ = judge_fill_timed(side, signal_price, limit, bars, day, market)
    return status, price

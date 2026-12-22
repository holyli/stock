"""wave-monitor 卖出规则：唯一的「为什么卖」决策层。

职责边界
--------
本模块只回答「该不该卖 / 为什么卖 / 卖多少」，**不下单、不撮合、不推送**。
定时任务（WorkBuddy automation / launchd）只负责到点执行 main.py，
其 prompt 不含任何阈值与判定逻辑。执行链路：

    main.py → indicator.compute_indicators → sell_rules.signal_sell_mask
            → trade_engine.on_signal       → broker/paper（挂单、成交）
    main.py → trade_engine.on_scan_end     → sell_rules.evaluate_risk
            → trade_engine._risk_exits     → 幂等 / 撤单重挂 / 提交订单

① 信号卖点（signal_mode=ma7，m60 与 daily 均是）
------------------------------------------------
    cross_down = 前一根 close > MA7、当根 close <= MA7、且 MA7 已定义
    sell       = cross_down & turnover_ok_sell
   换手门：indicator.sell_turnover_rel_min = 0 → 只保留绝对换手门
   （hold_rule.turnover_threshold_60m 0.1 / _daily 0.5，NaN 按 0）
   注：signal_shift 平移与「卖点后一根不出买点」在
   indicator.postprocess_signals，属买卖共用后处理，不在此模块。

② 持仓退出决策（2026-12-06 用户定义，含 MA7 确认一根）
----------------------------------------------------------------------
按固定优先级 `MA7确认一根 > R4 > R2 > R3 > R1` 返回首个命中的决策
（2026-12-22 用户改：MA7 确认一根提到最高优先级；R2 重新启用；
  R4 加「股价比上一交易日收盘下跌 ≥daily_drop_pct(6%)」条件）：

  MA7 确认一根  上根 MA7 下穿（ma7_pending）+ 本轮 close < MA7
               （live < ma7_current）→ 退出（source=ma7_confirm）
  R4 高点回撤   有买点日，且满足以下任一 → 退出（source=trail）：
                 · peak_price > 0、现价较买点后高点 <= -trail_drawdown_pct(8%)；
                 · prev_close > 0、现价较上一交易日收盘 <= -daily_drop_pct(6%)
  R2 累计亏损   pnl <= -stop_loss_pct(6%) 且本轮该标的无 BUY → 退出
               （r2_enabled=false 时整条规则关闭；2026-12-22 重新启用为 true）
  R3 时间退出   有买点日、持有 >= time_exit_days(5) 个交易日、
               且收益 < time_exit_min_profit_pct(3%)（含全部亏损）→ 退出
  R1 收盘前检查 收盘前 30 分钟 + 所有股票（含 A 股）+ 持仓亏损
               <= -preclose_stop_pct(4%) → 退出

MA7 卖出模式（2026-12-07 用户改：按周期选）：
  immediate  下穿当根即卖（m60 短周期，快进快出）
  confirm    下穿后确认一根（daily 长周期，减少假卖点）
  配置：trade.risk.ma7_mode_by_period = {m60: immediate, daily: confirm}
  总开关：trade.risk.ma7_confirm（false 时全周期退化为下穿即卖）。
  评测依据：全历史 150 买点 daily 用 confirm 胜率 +6.67pp/均收益 +0.39pp；
           m60 最近一月 15 买点 immediate 略优（+2.05% vs +1.82%）。

可卖数量一律 = pos.available（A 股 T+1 冻结部分不卖）。
「本轮出 BUY 则跳过」只作用于 R2；R1/R3/R4 必须知道最近买点日才生效。
参数全部在 config.yaml 的 trade.risk，经 SellConfig 加载，禁止写死。

③ 执行层（不在本模块）
----------------------
   信号卖单 / 风控卖单限价均为实时价 ×(1 - trade.order.limit_pct)；
   幂等键 symbol|period|bar_time|signal 与 symbol|RISK|date；
   挂单持续检查、撤单重挂、撮合见 trade_engine.py；费用见 broker/paper.py。
   运行时**没有 15% 固定止盈**（只在离线评测模型里模拟过）；
   R4 是「自买点后高点回撤」退出，不是止盈。

扩展点
------
新增信号类卖点 → 只改 signal_sell_mask()；新增/调整持仓退出条件 →
只改 evaluate_risk() 与 SellConfig。两处都不用碰 indicator.py、
main.py、撮合、看板或定时任务 prompt。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd

# 各市场收盘时刻（分钟数），用于从「收盘前 N 分钟」倒推窗口
MARKET_CLOSE_MINUTES = {"cn": 15 * 60, "hk": 16 * 60}


# ---------------------------------------------------------------- 配置集中加载

@dataclass(frozen=True)
class SellConfig:
    """卖出阈值的单一加载点。

    仍从 config.yaml 现有 trade.risk 段读取；缺键时用默认值，
    保证老配置可读。改阈值只改 config.yaml。
    """

    stop_loss_pct: float = 6.0
    r2_enabled: bool = True            # false = 关闭 R2 累计亏损止损（实盘/重放共用）
    daily_drop_pct: float = 6.0        # 2026-12-22：R4 单日跌幅阈值，现价较上一交易日收盘下跌 ≥N% 退出
    preclose_stop_pct: float = 4.0
    preclose_cn: tuple[str, ...] = ("14:30", "15:00")
    preclose_hk: tuple[str, ...] = ("15:30", "16:00")
    preclose_minutes: int = 30
    preclose_hk_only: bool = False     # 2026-12-06 用户改：R1 覆盖所有股票（含 A 股）
    time_exit_days: int = 5
    time_exit_min_profit_pct: float = 3.0
    trail_drawdown_pct: float = 8.0
    ma7_confirm: bool = True           # 2026-12-06 用户改：MA7 卖点下穿后需确认一根
    # 2026-12-07 用户改：按周期选 MA7 卖出模式
    #   "immediate" = 下穿当根即卖（旧口径，适合 m60 短周期）
    #   "confirm"   = 下穿后确认一根（新口径，适合 daily 长周期）
    ma7_mode_by_period: dict[str, str] = field(
        default_factory=lambda: {"m60": "immediate", "daily": "confirm"})

    @classmethod
    def from_config(cls, cfg: dict) -> "SellConfig":
        risk = (cfg.get("sell_rules") or ((cfg.get("trade") or {}).get("risk") or {}))
        return cls(
            stop_loss_pct=float(risk.get("stop_loss_pct", 6.0)),
            r2_enabled=bool(risk.get("r2_enabled", True)),
            daily_drop_pct=float(risk.get("daily_drop_pct", 6.0)),
            preclose_stop_pct=float(risk.get("preclose_stop_pct", 4.0)),
            preclose_cn=tuple(risk.get("preclose_cn") or ("14:30", "15:00")),
            preclose_hk=tuple(risk.get("preclose_hk") or ("15:30", "16:00")),
            preclose_minutes=int(risk.get("preclose_minutes", 30)),
            preclose_hk_only=bool(risk.get("preclose_hk_only", False)),
            time_exit_days=int(risk.get("time_exit_days", 5)),
            time_exit_min_profit_pct=float(
                risk.get("time_exit_min_profit_pct", 3.0)),
            trail_drawdown_pct=float(risk.get("trail_drawdown_pct", 8.0)),
            ma7_confirm=bool(risk.get("ma7_confirm", True)),
            ma7_mode_by_period=dict(risk.get("ma7_mode_by_period", {}) or {
                "m60": "immediate", "daily": "confirm"}),
        )

    def preclose_window(self, market: str) -> tuple[str, str]:
        """收盘前窗口 (start, end)：按收盘时刻倒推 preclose_minutes。

        preclose_minutes <= 0 时回退到显式配置的 preclose_cn / preclose_hk。
        """
        if self.preclose_minutes <= 0:
            return self.preclose_hk if market == "hk" else self.preclose_cn
        total = MARKET_CLOSE_MINUTES.get(market, MARKET_CLOSE_MINUTES["cn"])
        start = max(0, total - self.preclose_minutes)
        return (f"{start // 60:02d}:{start % 60:02d}",
                f"{total // 60:02d}:{total % 60:02d}")


# ---------------------------------------------------------------- ① 信号卖点

def signal_sell_mask(out: pd.DataFrame, *, mode: str,
                     turnover_ok_sell, hold=None) -> pd.Series:
    """返回「哪些 K 线是卖点」的布尔序列（不含平移 / 互斥后处理）。

    mode 与 indicator.signal_mode 一致：
      ma7   : MA7 下穿 + 卖点换手门（当前实盘生效）
      state : 从「持有」退回「观望」（含死叉、收阴、换手不达标）
      cross : MA7/MA13 比值死叉（无换手门）

    ★ 新增信号类卖点规则的唯一入口：把新条件并进 ma7 分支的返回值即可，
      并明确新条件与 MA7 卖点是「并列 OR」还是「附加确认」。
      持仓类退出规则不在此处，见 evaluate_risk()。
    """
    if mode == "ma7":
        return out["cross_down"] & turnover_ok_sell
    if mode == "state":
        if hold is None:
            raise ValueError("state 模式需要传入 hold 序列")
        prev_hold = hold.shift(1, fill_value=False)
        return ~hold & prev_hold
    return out["cross_down"]          # cross 模式（含其它未识别值，保持旧行为）


# ---------------------------------------------------------------- ② 持仓退出决策

@dataclass(frozen=True)
class SellDecision:
    """一条「应该卖」的结论，交给 trade_engine 执行，本身不含下单细节。"""

    symbol: str
    source: str                     # stop / preclose / trail / time_exit
    reason: str                     # 日志与看板文案
    qty: int                        # 建议卖出股数


@dataclass(frozen=True)
class RiskContext:
    """evaluate_risk 需要的全部上下文，由 trade_engine 从账户 / 行情 / 订单流水准备。"""

    symbol: str
    live: float                     # 实时价（取不到时由调用方回退到 pos.last_price）
    cost_price: float
    qty: int
    available: int                  # T+1 后可卖数量
    scan_signal: str | None         # 本轮该标的信号（BUY / SELL / None）
    is_preclose: bool               # 是否处于该市场收盘前窗口
    buy_price_today: float | None   # 当日买入成交的加权均价（含费）
    buy_qty_today: int              # 当日买入成交股数
    market: str = "cn"              # cn / hk（R1 只港股）
    buy_date: str | None = None     # 最近买点（成交买点日），缺则不触发 R3/R4
    peak_price: float = 0.0         # 自最近买点后的最高价，0 = 未知
    prev_close: float = 0.0         # 上一交易日收盘价，0 = 未知（R4 单日跌幅判定用）
    held_trading_days: int = 0      # 买点日之后（不含）到今日的交易日数
    # MA7 确认一根（2026-12-06 用户改：MA7 卖点下穿后需次根仍 < MA7 才确认）
    ma7_pending: bool = False       # 上根是否 MA7 下穿（cross_down）
    ma7_current: float = 0.0        # 本轮扫描的 MA7 值（确认根判定用，0 = 未知）


def trading_days_since(buy_date: str | None, today, is_open) -> int:
    """买点日之后（不含）到 today（含）的交易日数。

    纯函数：交易日历由调用方以 `is_open(date) -> bool` 注入，
    决策层不依赖 IO，测试可用假日历覆盖跨周末 / 节假日。
    """
    if not buy_date:
        return 0
    try:
        start = date.fromisoformat(str(buy_date)[:10])
        end = today if isinstance(today, date) else date.fromisoformat(str(today)[:10])
    except (ValueError, TypeError):
        return 0
    if end <= start:
        return 0
    count = 0
    cursor = start + timedelta(days=1)
    for _ in range(40):            # 最多回溯 40 自然日，足够判定「满 N 日」
        if cursor > end:
            break
        if is_open(cursor):
            count += 1
        cursor += timedelta(days=1)
    return count


def evaluate_risk(ctx: RiskContext, cfg: SellConfig) -> SellDecision | None:
    """持仓退出判定：按 `MA7确认一根 > R4 > R2 > R3 > R1` 返回首个命中。

    不做下单 / 幂等 / 重挂。返回 None 表示不卖。
    ★ 新增或调整退出条件的唯一入口。
    """
    if ctx.live <= 0 or ctx.cost_price <= 0 or ctx.qty <= 0:
        return None

    pnl = round((ctx.live - ctx.cost_price) / ctx.cost_price * 100, 2)
    source = ""
    reason = ""

    # 优先级 1：MA7 确认一根（2026-12-22 用户改：提到最高优先级）
    # 上根下穿（ma7_pending）+ 本轮 close < MA7（live < ma7_current）→ 确认
    if cfg.ma7_confirm and ctx.ma7_pending and ctx.ma7_current > 0:
        if ctx.live < ctx.ma7_current:
            source = "ma7_confirm"
            reason = (f"MA7 确认下穿（上根跌破，本轮 close {ctx.live:.2f} < "
                      f"MA7 {ctx.ma7_current:.2f}）→ 确认卖出")

    # 优先级 2：R4 高点回撤 / 单日跌幅（2026-12-22 用户改：单日跌幅≥6% 也退出）
    if not reason and ctx.buy_date:
        # 2a 高点回撤
        if (ctx.peak_price > 0 and cfg.trail_drawdown_pct > 0):
            drawdown = (ctx.live - ctx.peak_price) / ctx.peak_price * 100
            if drawdown <= -cfg.trail_drawdown_pct:
                source = "trail"
                reason = (f"自买点后高点 {ctx.peak_price:.3f} 回撤 {drawdown:.2f}%"
                          f"（阈值 {cfg.trail_drawdown_pct:g}%）→ 退出")
        # 2b 单日跌幅：现价较上一交易日收盘下跌 ≥N%
        if not reason and ctx.prev_close > 0 and cfg.daily_drop_pct > 0:
            drop = (ctx.live - ctx.prev_close) / ctx.prev_close * 100
            if drop <= -cfg.daily_drop_pct:
                source = "trail"
                reason = (f"股价比上一交易日收盘 {ctx.prev_close:.3f} 下跌 "
                          f"{drop:.2f}%（阈值 {cfg.daily_drop_pct:g}%）→ 退出")

    # 优先级 3：R2 累计亏损（本轮刚出买点则跳过）
    if (not reason and cfg.r2_enabled and pnl <= -cfg.stop_loss_pct
            and ctx.scan_signal != "BUY"):
        source = "stop"
        reason = (f"浮亏 {pnl:.2f}% 触发止损（阈值 {cfg.stop_loss_pct:g}%，"
                  f"本轮无买点）")

    # 优先级 4：R3 满 5 个交易日且收益 < 3%（含全部亏损）
    if (not reason and ctx.buy_date and cfg.time_exit_days > 0
            and ctx.held_trading_days >= cfg.time_exit_days
            and pnl < cfg.time_exit_min_profit_pct):
        source = "time_exit"
        reason = (f"持有 {ctx.held_trading_days} 个交易日收益 {pnl:.2f}%"
                  f"（低于 {cfg.time_exit_min_profit_pct:g}%）→ 时间退出")

    # 优先级 5：R1 收盘前 30 分钟，所有股票（含 A 股），持仓累计亏损超 4%
    preclose_allowed = (not cfg.preclose_hk_only) or ctx.market == "hk"
    if (not reason and ctx.is_preclose and preclose_allowed
            and pnl <= -cfg.preclose_stop_pct):
        sold = min(ctx.available, ctx.qty)
        frozen = ctx.qty - sold
        source = "preclose"
        reason = (f"收盘前持仓亏损 {pnl:.2f}%（阈值 {cfg.preclose_stop_pct:g}%）"
                  f"→ 卖出可卖 {sold} 股"
                  + (f"，其余 {frozen} 股受 T+1 限制暂不可卖" if frozen else ""))

    if not reason or ctx.available <= 0:
        return None
    return SellDecision(symbol=ctx.symbol, source=source,
                        reason=reason, qty=ctx.available)

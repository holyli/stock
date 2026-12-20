"""配置重组单测：buy_filter/sell_rules/backfill 新结构下各读取点取到同值。

回归目标：配置从 indicator / trade.risk 物理挪到顶层后，不能让任何读取点
静默取默认值，导致回测口径与实盘分叉。用新旧两份等价 cfg 对照取值。
"""

from __future__ import annotations

import copy
import unittest

from domains.risk_exit.sell_rules import SellConfig

SYMBOL = {"code": "601318", "name": "中国平安", "period": "m60", "mode": "trade"}


def _cfg_new() -> dict:
    return {
        "buy_filter": {
            "rho": 0.99, "rho_sell": 1.01, "signal_mode": "state",
            "rho_by_period": {"m60": 0.98, "daily": 1.0},
            "rho_sell_by_period": {"m60": 1.02, "daily": 1.01},
            "signal_mode_by_period": {"m60": "ma7", "daily": "ma7"},
            "hold_rule": {"require_bullish_candle": True,
                          "turnover_threshold_60m": 0.2, "turnover_threshold_daily": 0.6},
            "kdj_d_max": 30, "buy_close_pos_min": 0.7, "turnover_rel_min": 1.2,
        },
        "sell_rules": {"stop_loss_pct": 7.0, "r2_enabled": True,
                       "preclose_stop_pct": 5.0, "preclose_minutes": 25,
                       "preclose_cn": ["14:00", "15:00"], "time_exit_days": 6,
                       "time_exit_min_profit_pct": 4.0, "trail_drawdown_pct": 9.0,
                       "ma7_confirm": False,
                       "ma7_mode_by_period": {"m60": "confirm", "daily": "immediate"}},
        "backfill": {"m60_buy": False, "m60_sell": True, "daily_buy": True,
                     "daily_sell": True, "bypass_window": True},
        "symbols": [SYMBOL],
    }


def _cfg_old() -> dict:
    """等价的旧结构：indicator + trade.risk（兼容回退测试）。"""
    c = copy.deepcopy(_cfg_new())
    c["indicator"] = c.pop("buy_filter")
    c["trade"] = {"risk": c.pop("sell_rules")}
    return c


class ConfigLayoutTests(unittest.TestCase):
    def test_sell_config_new_and_old_equal(self):
        new = SellConfig.from_config(_cfg_new())
        old = SellConfig.from_config(_cfg_old())
        for f in ("stop_loss_pct", "preclose_stop_pct", "preclose_minutes",
                  "time_exit_days", "time_exit_min_profit_pct", "trail_drawdown_pct",
                  "ma7_confirm"):
            self.assertEqual(getattr(new, f), getattr(old, f), f)
        self.assertEqual(new.ma7_mode_by_period, old.ma7_mode_by_period)
        self.assertEqual(new.preclose_cn, old.preclose_cn)

    def test_sell_config_reads_new_values_not_defaults(self):
        c = SellConfig.from_config(_cfg_new())
        self.assertEqual(c.stop_loss_pct, 7.0)
        self.assertEqual(c.time_exit_days, 6)
        self.assertEqual(c.trail_drawdown_pct, 9.0)
        self.assertFalse(c.ma7_confirm)

    def test_backfill_keys_present(self):
        bf = _cfg_new()["backfill"]
        self.assertEqual(set(bf), {"m60_buy", "m60_sell", "daily_buy",
                                   "daily_sell", "bypass_window"})
        self.assertFalse(bf["m60_buy"])
        self.assertTrue(bf["daily_sell"])

    def test_symbols_have_mode(self):
        c = _cfg_new()
        self.assertEqual(c["symbols"][0]["mode"], "trade")

    def test_main_helpers_read_new_structure(self):
        import main
        cfg = _cfg_new()
        self.assertEqual(main.rho_for(cfg, "m60"), 0.98)
        self.assertEqual(main.rho_for(cfg, "daily"), 1.0)
        self.assertEqual(main.rho_sell_for(cfg, "m60"), 1.02)
        self.assertEqual(main.signal_mode_for(cfg, "m60"), "ma7")
        self.assertEqual(main.hold_threshold(cfg, "m60"), 0.2)
        self.assertEqual(main.hold_threshold(cfg, "daily"), 0.6)

    def test_main_helpers_read_old_structure(self):
        import main
        cfg = _cfg_old()
        self.assertEqual(main.rho_for(cfg, "m60"), 0.98)
        self.assertEqual(main.signal_mode_for(cfg, "daily"), "ma7")
        self.assertEqual(main.hold_threshold(cfg, "m60"), 0.2)

    def test_backfill_defaults_match_legacy_hardcode(self):
        """无 backfill 段时（旧配置/夹具），补单默认须与改前硬编码一致。"""
        import main
        self.assertEqual(main.BACKFILL_DEFAULTS, {
            "m60_buy": False, "m60_sell": True,
            "daily_buy": True, "daily_sell": True})

    def test_page_retries_get_requests(self):
        """Quick Tunnel 抖动时 GET 与登录 POST 应自动重试，配置写操作仍单次提交。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "domains" / "config" / "page.html").read_text(encoding="utf-8")
        self.assertIn("async function fetchRetry", html)
        self.assertIn("fetchRetry(target,opt,5)", html)
        self.assertIn("isGet?await fetchRetry", html)
        # 登录 POST 幂等，也走 5 次指数退避重试；配置写操作仍单次 fetch
        self.assertIn("fetchRetry('/api/login'", html)
        self.assertIn("},5)", html)
        # fetch 通道失败时回退到原生表单导航提交（不依赖 XHR/fetch）
        self.assertIn("login-form-fallback", html)
        self.assertIn("action=\"/login-form\"", html)
        self.assertIn("兼容通道登录", html)

    def test_page_passes_url_token_to_all_api_calls(self):
        """浏览器拦截 Cookie 时，URL token 应附加到每个 API 请求（含写操作）。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "domains" / "config" / "page.html").read_text(encoding="utf-8")
        self.assertIn("new URLSearchParams(location.search).get('t')", html)
        self.assertIn("function withToken", html)
        self.assertIn("const target=withToken(path)", html)
        # 内联 boot-data 渲染后 csrf 也要恢复
        self.assertIn("csrfToken=r.csrf_token||csrfToken", html)

    def test_server_handles_cors_preflight_and_url_token(self):
        """服务端应支持 OPTIONS 预检与从 URL 读取会话 token。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        src = (root / "domains" / "config" / "server.py").read_text(encoding="utf-8")
        self.assertIn("def do_OPTIONS", src)
        self.assertIn("Access-Control-Allow-Headers", src)
        self.assertIn("X-CSRF-Token", src)
        # _session 回退到 URL 参数 t
        self.assertIn('qs.get("t")', src)

    def test_page_boot_failure_falls_back_to_login(self):
        """boot() 网络失败时必须弹出登录框，否则页面卡死无法恢复。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "domains" / "config" / "page.html").read_text(encoding="utf-8")
        self.assertIn("showLogin(e.message==='未登录'", html)
        self.assertIn("连接失败，请重新登录", html)

    def test_server_supports_inline_boot_data_and_form_login(self):
        """服务端应支持已登录时内联 boot-data、原生表单登录回退通道。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        src = (root / "domains" / "config" / "server.py").read_text(encoding="utf-8")
        self.assertIn("boot-data", src)                    # 已登录时内联配置数据
        self.assertIn('path == "/login-form"', src)         # 表单登录接口
        self.assertIn("x-www-form-urlencoded", src)         # 解析表单 body
        self.assertIn("self._redirect(", src)               # 302 导航回退
        self.assertIn("parse_qs", src)

    def test_page_reads_inline_boot_data(self):
        """前端应优先读内联 boot-data，且展示表单登录失败提示。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "domains" / "config" / "page.html").read_text(encoding="utf-8")
        self.assertIn("$('#boot-data')", html)
        self.assertIn("URLSearchParams(location.search).get('e')", html)

    def test_observe_symbols_render_gray(self):
        """仅观察标的整行置灰，切换模式后无需保存即可看到颜色变化。"""
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "domains" / "config" / "page.html").read_text(encoding="utf-8")
        self.assertIn("tr.observe{background", html)
        self.assertIn("row.mode==='observe'", html)
        self.assertIn("tr.classList.toggle('observe'", html)
        # 分组说明也要点明灰色含义
        from domains.config.schema import GROUP_META
        self.assertIn("灰色行=仅观察", GROUP_META["symbols"][1])

    def test_real_config_new_structure(self):
        from pathlib import Path
        import yaml
        root = Path(__file__).resolve().parents[1]
        for name in ("config.yaml", "config.example.yaml"):
            cfg = yaml.safe_load((root / name).read_text(encoding="utf-8"))
            self.assertIn("buy_filter", cfg)
            self.assertIn("sell_rules", cfg)
            self.assertIn("backfill", cfg)
            self.assertNotIn("indicator", cfg)
            self.assertNotIn("risk", cfg.get("trade", {}))
            self.assertTrue(all("mode" in s for s in cfg["symbols"]))


if __name__ == "__main__":
    unittest.main()

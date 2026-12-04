"""模拟盘结算单测：已实现盈亏（历史持仓盈亏）口径。

口径：加权平均成本，买入费计入成本、卖出费冲减收入；只有清仓（剩余 0）才进
`closed`，仍有持仓的部分卖出进 `partial`（在「当前持仓盈亏」下以脚注展示）。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Order, OrderStatus, Side  # noqa: E402
from order_store import OrderStore  # noqa: E402
from paper_report import realized  # noqa: E402


def _fill(oid: str, side: Side, qty: int, price: float, fee: float,
          at: str, symbol: str = "603259") -> Order:
    return Order(order_id=oid, symbol=symbol, side=side, qty=qty,
                 limit_price=price, created_at=at, filled_qty=qty,
                 filled_price=price, filled_at=at, fee=fee,
                 status=OrderStatus.FILLED)


class RealizedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = OrderStore(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_full_close_realized_pnl(self):
        """买 100@151.78 费 5，卖 100@152.20 费 20.22 → +16.78（+0.11%）。"""
        for o in (_fill("a", Side.BUY, 100, 151.78, 5.0, "2026-12-03 10:34:00"),
                  _fill("b", Side.SELL, 100, 152.20, 20.22, "2026-12-04 14:32:00")):
            self.store.append(o)
        rz = realized(self.store)
        self.assertEqual(len(rz["closed"]), 1)
        self.assertEqual(rz["partial"], [])
        c = rz["closed"][0]
        self.assertAlmostEqual(c["pnl"], 16.78, places=2)
        self.assertAlmostEqual(c["buy_avg"], 151.83, places=2)
        self.assertAlmostEqual(c["pnl_pct"], 0.11, places=2)
        self.assertEqual((c["first_buy"], c["last_sell"]),
                         ("2026-12-03", "2026-12-04"))
        self.assertAlmostEqual(rz["closed_pnl"], 16.78, places=2)

    def test_partial_sell_not_in_closed(self):
        """只卖掉一半：已实现盈亏进 partial，不进历史持仓盈亏。"""
        for o in (_fill("a", Side.BUY, 200, 100.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("b", Side.SELL, 100, 110.0, 0.0, "2026-12-02 10:00:00")):
            self.store.append(o)
        rz = realized(self.store)
        self.assertEqual(rz["closed"], [])
        self.assertEqual(len(rz["partial"]), 1)
        self.assertAlmostEqual(rz["partial"][0]["pnl"], 1000.0, places=2)
        self.assertEqual(rz["partial"][0]["remain"], 100)
        self.assertAlmostEqual(rz["partial_pnl"], 1000.0, places=2)

    def test_average_cost_across_two_buys(self):
        """两笔买入取加权平均成本（含费），再全额卖出。"""
        for o in (_fill("a", Side.BUY, 100, 10.0, 0.0, "2026-12-01 10:00:00"),
                  _fill("b", Side.BUY, 300, 14.0, 0.0, "2026-12-01 11:00:00"),
                  _fill("c", Side.SELL, 400, 13.0, 0.0, "2026-12-02 10:00:00")):
            self.store.append(o)
        rz = realized(self.store)
        c = rz["closed"][0]
        # 均价 13.0 → 成本 5200，收入 5200，盈亏 0
        self.assertAlmostEqual(c["buy_avg"], 13.0, places=4)
        self.assertAlmostEqual(c["pnl"], 0.0, places=2)

    def test_no_sell_no_history(self):
        self.store.append(_fill("a", Side.BUY, 100, 10.0, 5.0,
                                "2026-12-01 10:00:00"))
        rz = realized(self.store)
        self.assertEqual((rz["closed"], rz["partial"]), ([], []))


if __name__ == "__main__":
    unittest.main()

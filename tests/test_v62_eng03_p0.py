#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for V62-ENG-03 P0: shared sim_core extraction & zero regression."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.wyckoff import paper_trade, sim_core


class TestV62Eng03P0(unittest.TestCase):
    def test_paper_trade_uses_shared_core_objects(self) -> None:
        shared_names = [
            "calc_buy_fee", "calc_sell_fee", "calc_buy_settlement", "calc_sell_settlement",
            "is_bar_tradable", "is_limit_blocked", "is_locked_limit",
            "limit_down_price", "calc_stop_fill", "get_stock_meta",
            "backfill_position_sectors", "apply_qfq_adjustments", "bar_at",
            "calc_limit_buy_fill", "entry_gaps_through_stop", "size_buy_shares",
            "record_entry_day_high", "update_highest_and_arm_1r",
            "expiry_due", "update_position_days", "open_exit_fill",
            "daily_stop_fill", "pending_exit_fallback",
        ]
        for name in shared_names:
            self.assertIs(getattr(paper_trade, name), getattr(sim_core, name), name)
        self.assertIs(paper_trade._get_meta, sim_core.get_stock_meta)
        self.assertIs(paper_trade._apply_qfq_adjustments, sim_core.apply_qfq_adjustments)

    def test_shared_constants(self) -> None:
        self.assertEqual(paper_trade.BREAKEVEN_BUF, sim_core.BREAKEVEN_BUF)
        self.assertEqual(paper_trade.BREAKEVEN_BUF, 1.004)
        self.assertEqual(paper_trade.SLIPPAGE_BPS, sim_core.SLIPPAGE_BPS)
        self.assertEqual(paper_trade.SLIPPAGE_BPS, 10.0)
        self.assertEqual(paper_trade.STOP_SLIPPAGE_BPS, sim_core.STOP_SLIPPAGE_BPS)
        self.assertEqual(paper_trade.STOP_SLIPPAGE_BPS, 15.0)
        self.assertEqual(paper_trade.MAX_VOL_PARTICIPATION, sim_core.MAX_VOL_PARTICIPATION)

    def test_limit_buy_fill_and_gap_guard(self) -> None:
        hit = {"o": 10.2, "h": 10.4, "l": 9.98, "c": 10.3, "v": 1000}
        miss = {"o": 10.2, "h": 10.4, "l": 10.01, "c": 10.3, "v": 1000}
        self.assertAlmostEqual(sim_core.calc_limit_buy_fill(hit, 10.0, 0.001), 10.0 * 1.001, places=9)
        self.assertIsNone(sim_core.calc_limit_buy_fill(miss, 10.0, 0.001))
        self.assertIsNone(sim_core.calc_limit_buy_fill(hit, None, 0.001))

        gap = {"o": 9.4, "h": 9.6, "l": 9.3, "c": 9.5, "v": 1000}
        self.assertTrue(sim_core.entry_gaps_through_stop(gap, 9.4, 9.5))
        self.assertFalse(sim_core.entry_gaps_through_stop({"o": 9.6}, 9.6, 9.5))
        self.assertFalse(sim_core.entry_gaps_through_stop(gap, 9.4, None))

    def test_size_buy_shares_lots_volume_cap_and_cash_stepdown(self) -> None:
        # 100k / 10.00 = 10,000 shares, rounded by 100-lot; 5% of 1,000,000 shares = 50,000.
        self.assertEqual(sim_core.size_buy_shares(100_000, 10.0, 100, 1_000_000), 10_000)
        # 5% of 100,000 shares = 5,000.
        self.assertEqual(sim_core.size_buy_shares(100_000, 10.0, 100, 100_000), 5_000)
        # STAR board 200-share lot.
        self.assertEqual(sim_core.size_buy_shares(100_000, 10.0, 200, 1_000_000), 10_000)
        # Cash step-down: 9,900 shares cost 99,000 + 30.69 > 99,000 -> 9,800 shares.
        self.assertEqual(
            sim_core.size_buy_shares(100_000, 10.0, 100, 1_000_000, cash_available=99_000, trade_date="2026-12-31"),
            9_800,
        )
        self.assertEqual(sim_core.size_buy_shares(0, 10.0, 100, 1_000_000), 0)

    def test_sell_settlement_partial_and_full(self) -> None:
        pos = {"shares": 1000, "cost": 10.0, "entry_fee": 5.0}
        st = sim_core.calc_sell_settlement(pos, 400, 11.0, 1.0, "2026-12-31")
        self.assertAlmostEqual(st["settle_px"], 11.0, places=12)
        self.assertAlmostEqual(st["gross"], 4400.0, places=12)
        self.assertAlmostEqual(st["fee"], 5.0 + 4400.0 * 0.0005 + 4400.0 * 0.00001, places=9)
        self.assertAlmostEqual(st["entry_fee_share"], 2.0, places=12)
        self.assertAlmostEqual(st["pnl"], st["net_proceeds"] - (4000.0 + 2.0), places=9)

        full = sim_core.calc_sell_settlement(pos, 1000, 11.0, 1.0, "2026-12-31")
        self.assertAlmostEqual(full["entry_fee_share"], 5.0, places=12)
        self.assertAlmostEqual(full["pnl"], full["net_proceeds"] - (10000.0 + 5.0), places=9)

    def test_1r_arm_uses_prior_close_high_and_buffer(self) -> None:
        pos = {"cost": 10.0, "init_stop": 9.0, "stop": 9.0, "highest": 10.0, "protected_1r": False}
        sim_core.update_highest_and_arm_1r(pos, {"h": 10.9, "c": 10.5, "o": 10.0, "l": 9.9, "v": 1})
        self.assertEqual(pos["highest"], 10.9)
        self.assertEqual(pos["stop"], 9.0)
        self.assertFalse(pos["protected_1r"])

        sim_core.update_highest_and_arm_1r(pos, {"h": 11.0, "c": 10.8, "o": 10.9, "l": 10.7, "v": 1}, breakeven_buf=1.004)
        self.assertEqual(pos["highest"], 11.0)
        self.assertEqual(pos["stop"], round(10.0 * 1.004, 3))
        self.assertTrue(pos["protected_1r"])

        # Entry-day high helper: intraday entries must use close, not day high.
        p1 = {"cost": 10.0, "highest": 10.0, "intraday_entry": True}
        sim_core.record_entry_day_high(p1, {"h": 11.0, "c": 10.2})
        self.assertEqual(p1["highest"], 10.2)
        p2 = {"cost": 10.0, "highest": 10.0, "intraday_entry": False}
        sim_core.record_entry_day_high(p2, {"h": 11.0, "c": 10.2})
        self.assertEqual(p2["highest"], 11.0)

    def test_expiry_and_pending_exit_helpers(self) -> None:
        self.assertTrue(sim_core.expiry_due({"days": 12, "hold": 12}))
        self.assertFalse(sim_core.expiry_due({"days": 11, "hold": 12}))
        pos = {"pending_exit": "TIME_EXPIRY", "stop": 8.5}
        bar = {"o": 9.0, "h": 9.7, "l": 9.0, "c": 9.6, "v": 1000}
        action, fill, suffix = sim_core.pending_exit_fallback(pos, bar, 10.0, 10.0, 0.001, 0.0015)
        self.assertEqual(action, "close_sell")
        self.assertAlmostEqual(fill, 9.6 * 0.999, places=9)
        self.assertTrue(suffix)
        locked = {"o": 9.0, "h": 9.0, "l": 9.0, "c": 9.0, "v": 1000}
        self.assertEqual(sim_core.pending_exit_fallback(pos, locked, 10.0, 10.0, 0.001, 0.0015)[0], None)


if __name__ == "__main__":
    unittest.main()

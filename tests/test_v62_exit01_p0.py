#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for V62-EXIT-01 P0: orthogonal profit exits, guard, deferral, half-lots."""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6 import backtest, data_loader


def _weekdays(n: int, start: date = date(2020, 1, 2)) -> list[str]:
    out: list[str] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_panel(dates, o, h, l, c, min_lot: int = 100) -> data_loader.MarketPanel:
    T, N = c.shape
    v = np.full((T, N), 1e7, dtype=np.float64)
    valid = np.isfinite(c) & (c > 0) & np.isfinite(o) & (o > 0) & (v > 0)
    bc = np.full(T, 4000.0, dtype=np.float64)
    b_ret = np.zeros(T, dtype=np.float64)
    if T > 1:
        b_ret[1:] = bc[1:] / bc[:-1] - 1.0
    mask = np.ones(N, dtype=bool)
    return data_loader.MarketPanel(
        dates=np.array(dates, dtype=str), codes=["sh600000"], meta=[{"code": "sh600000", "name": "测试"}],
        open=o, high=h, low=l, close=c, vol=v, turnover=np.full((T, N), 0.01), amount=c * v,
        raw_price=c.copy(), open_raw=o.copy(), valid=valid,
        limit_pct=np.full((T, N), 0.10), min_lot=np.full((N,), int(min_lot), dtype=np.int64),
        mask_hs300=mask, mask_pool45=np.zeros(N, dtype=bool), mask_hs300_excl45=mask,
        b_open=bc.copy(), b_high=bc * 1.002, b_low=bc * 0.998, b_close=bc.copy(),
        b_vol=np.full(T, 1e8), b_ret=b_ret, ew_hs300_ret=np.zeros(T),
        ew_excl45_ret=np.zeros(T), ew_pool45_ret=np.zeros(T), in_hs300_pit=None, pit_mode=False,
    )


def _base_fixture(trigger_close: float = 12.0, min_lot: int = 100):
    dates = _weekdays(9)
    T = len(dates)
    o = np.full((T, 1), 10.0)
    c = np.full((T, 1), 10.0)
    h = np.full((T, 1), 10.1)
    l = np.full((T, 1), 9.9)
    # signal day 2 -> entry day 3 -> trigger candidate day 5 -> next open day 6
    o[5, 0], c[5, 0], h[5, 0], l[5, 0] = 10.2, trigger_close, trigger_close + 0.3, 9.9
    o[6, 0], c[6, 0], h[6, 0], l[6, 0] = 11.0, 11.0, 11.1, 10.9
    panel = _make_panel(dates, o, h, l, c, min_lot=min_lot)
    zeros = np.zeros((T, 1), dtype=bool)
    ind = {
        "is_one_word_up": zeros.copy(), "is_one_word_down": zeros.copy(),
        "is_open_limit_up": zeros.copy(), "is_open_limit_down": zeros.copy(),
        "is_close_limit_down": zeros.copy(),
        "atr20": np.ones((T, 1)), "atr20_prev": np.ones((T, 1)),
        "prev3_low": np.full((T, 1), 9.0), "vr20": np.full((T, 1), 3.0),
        "close_pos": np.full((T, 1), 0.2), "rng": np.full((T, 1), 3.0),
        "is_VSB": zeros.copy(), "is_3L_vol": zeros.copy(), "pos_60": np.full((T, 1), 0.5),
        "n_eff_20": np.full((T, 1), 12.0), "bb_lb_1618": c * 0.85,
        "b_above_ma60": np.ones(T, dtype=bool), "rv20": np.full((T, 1), 0.2),
        "rv_med250": np.full((T, 1), 0.2), "rs_down_60": np.zeros((T, 1)),
    }
    signal_mask = zeros.copy()
    signal_mask[2, 0] = True
    sig = {"dist_veto": zeros.copy()}
    return panel, ind, sig, signal_mask


def _run(panel, ind, sig, signal_mask, **kwargs):
    defaults = dict(
        start_date=str(panel.dates[0]), end_date=str(panel.dates[-1]), max_pos=1,
        exit_mode="fixed_1r", slippage_bps=0.0, hold_days_int=25,
        regime_scale_below_ma60=1.0, breakeven_buf=1.004,
    )
    defaults.update(kwargs)
    return backtest.simulate_portfolio(panel, ind, sig, signal_mask, np.ones(1, dtype=bool), **defaults)


class TestV62Exit01P0(unittest.TestCase):
    def test_defaults_are_bit_identical_and_emit_no_events(self) -> None:
        panel, ind, sig, signal_mask = _base_fixture()
        a = _run(panel, ind, sig, signal_mask)
        b = _run(
            panel, ind, sig, signal_mask,
            enable_climax_exit=False, enable_rhs_dist_exit=False, profit_exit_half=False,
            profit_exit_r_gate=1.5, climax_atr_mult=2.5, climax_vr_mult=2.5,
            climax_cp_max=0.35, rhs_pos_th=0.70,
        )
        self.assertTrue(np.array_equal(a["nav"], b["nav"]))
        self.assertEqual(a["trade_records"], b["trade_records"])
        self.assertEqual(a["profit_exit_events"], [])
        self.assertEqual(b["profit_exit_events"], [])

    def test_climax_profit_guard_and_trigger(self) -> None:
        # close 11.0 -> unreal_r = (11-10)/1.25 = 0.8 < 1.5 (guard blocks)
        panel, ind, sig, signal_mask = _base_fixture(trigger_close=11.0)
        res_guard = _run(panel, ind, sig, signal_mask, enable_climax_exit=True)
        self.assertEqual(res_guard["profit_exit_events"], [])
        # lower gate -> same bar triggers
        res_low_gate = _run(
            panel, ind, sig, signal_mask, enable_climax_exit=True, profit_exit_r_gate=0.5,
        )
        self.assertEqual(len(res_low_gate["profit_exit_events"]), 1)
        self.assertEqual(res_low_gate["profit_exit_events"][0]["rule"], "CLIMAX_EXIT")
        self.assertEqual(res_low_gate["profit_exit_events"][0]["trigger_t"], 5)
        # close 12.0 -> unreal_r 1.6 >= 1.5 triggers; exit next open 11.0
        panel2, ind2, sig2, mask2 = _base_fixture(trigger_close=12.0)
        res = _run(panel2, ind2, sig2, mask2, enable_climax_exit=True)
        self.assertEqual(len(res["profit_exit_events"]), 1)
        ev = res["profit_exit_events"][0]
        self.assertEqual(ev["rule"], "CLIMAX_EXIT")
        self.assertEqual(ev["trigger_t"], 5)
        self.assertEqual(ev["actual_exit_t"], 6)
        self.assertEqual(ev["actual_exit_reason"], "CLIMAX_EXIT")
        self.assertEqual(len(res["trade_records"]), 1)
        self.assertEqual(res["trade_records"][0]["exit_t"], 6)

    def test_rhs_dist_exit_requires_profit_and_two_days(self) -> None:
        panel, ind, sig, signal_mask = _base_fixture(trigger_close=10.8)
        ind["is_3L_vol"][5, 0] = True
        sig["dist_veto"][5, 0] = True
        # unreal_r = 0.8 < 1.0: guard blocks
        res_guard = _run(panel, ind, sig, signal_mask, enable_rhs_dist_exit=True, profit_exit_r_gate=1.0)
        self.assertEqual(res_guard["profit_exit_events"], [])
        # close 11.4 -> unreal_r = 1.12 >= 1.0, days_held=2
        panel2, ind2, sig2, mask2 = _base_fixture(trigger_close=11.4)
        ind2["is_3L_vol"][5, 0] = True
        sig2["dist_veto"][5, 0] = True
        res = _run(panel2, ind2, sig2, mask2, enable_rhs_dist_exit=True, profit_exit_r_gate=1.0)
        self.assertEqual(len(res["profit_exit_events"]), 1)
        self.assertEqual(res["profit_exit_events"][0]["rule"], "RHS_3L_VOL")
        self.assertEqual(res["profit_exit_events"][0]["actual_exit_t"], 6)

    def test_zero_lookahead_trigger_unchanged_by_future_bars(self) -> None:
        panel, ind, sig, signal_mask = _base_fixture()
        base = _run(panel, ind, sig, signal_mask, enable_climax_exit=True)
        # Perturb only bars strictly after the trigger day (t >= 6).
        import copy
        panel2 = copy.deepcopy(panel)
        panel2.open[6:, 0] = 99.0
        panel2.close[6:, 0] = 98.0
        panel2.high[6:, 0] = 101.0
        panel2.low[6:, 0] = 97.0
        alt = _run(panel2, ind, sig, signal_mask, enable_climax_exit=True)
        base_sig = [(e["trigger_t"], e["rule"]) for e in base["profit_exit_events"]]
        alt_sig = [(e["trigger_t"], e["rule"]) for e in alt["profit_exit_events"]]
        self.assertEqual(base_sig, alt_sig)
        self.assertEqual(base_sig, [(5, "CLIMAX_EXIT")])

    def test_one_word_limit_down_defers_pending_exit(self) -> None:
        panel, ind, sig, signal_mask = _base_fixture()
        ind["is_open_limit_down"][6, 0] = True  # exit day open locked
        res = _run(panel, ind, sig, signal_mask, enable_climax_exit=True)
        self.assertEqual(len(res["trade_records"]), 1)
        self.assertEqual(res["trade_records"][0]["exit_t"], 7)
        self.assertEqual(res["profit_exit_events"][0]["actual_exit_t"], 7)

    def test_exp_d_half_lot_protection(self) -> None:
        # Main board 100-share lot and STAR board 200-share lot.
        self.assertEqual(backtest.profit_half_sell_shares(100, 100), 0)
        self.assertEqual(backtest.profit_half_sell_shares(200, 100), 100)
        self.assertEqual(backtest.profit_half_sell_shares(300, 100), 100)
        self.assertEqual(backtest.profit_half_sell_shares(200, 200), 0)
        self.assertEqual(backtest.profit_half_sell_shares(400, 200), 200)
        self.assertEqual(backtest.profit_half_sell_shares(399, 200), 0)

        # Valid half sale with 200-share STAR lot.
        panel, ind, sig, signal_mask = _base_fixture(min_lot=200)
        res = _run(panel, ind, sig, signal_mask, enable_climax_exit=True, profit_exit_half=True,
                   end_date=str(panel.dates[6]))
        self.assertEqual(len(res["profit_exit_events"]), 1)
        self.assertEqual(res["profit_exit_events"][0]["mode"], "half")
        self.assertTrue(res["profit_exit_events"][0]["half_executed"])
        # Invalid half (shares below two lots): consume trigger but do not sell odd lot.
        panel2, ind2, sig2, mask2 = _base_fixture(min_lot=50_000)
        res2 = _run(panel2, ind2, sig2, mask2, enable_climax_exit=True, profit_exit_half=True,
                    end_date=str(panel2.dates[6]))
        self.assertEqual(len(res2["profit_exit_events"]), 1)
        self.assertFalse(res2["profit_exit_events"][0]["half_executed"])
        self.assertEqual(res2["trade_records"], [])

    def test_stop_slippage_optional_and_legacy_default_preserved(self) -> None:
        panel, ind, sig, signal_mask = _base_fixture()
        panel.open[4, 0], panel.close[4, 0], panel.high[4, 0], panel.low[4, 0] = 10.0, 9.5, 10.1, 8.7
        res_legacy = _run(panel, ind, sig, signal_mask, slippage_bps=10.0)
        res_same = _run(panel, ind, sig, signal_mask, slippage_bps=10.0, stop_slippage_bps=10.0)
        self.assertTrue(np.array_equal(res_legacy["nav"], res_same["nav"]))
        res_stop15 = _run(panel, ind, sig, signal_mask, slippage_bps=10.0, stop_slippage_bps=15.0)
        self.assertEqual(res_legacy["trade_records"][0]["reason"], "STOP_INTRADAY")
        self.assertEqual(res_stop15["trade_records"][0]["reason"], "STOP_INTRADAY")
        self.assertEqual(res_legacy["trade_records"][0]["exit_t"], 4)
        stop_active = 10.0 * (1.0 + 0.001) * 0.90  # entry_hfq * 0.90 floor
        self.assertAlmostEqual(res_legacy["trade_records"][0]["exit_hfq"], stop_active * (1.0 - 0.001), places=6)
        self.assertAlmostEqual(res_stop15["trade_records"][0]["exit_hfq"], stop_active * (1.0 - 0.0015), places=6)


if __name__ == "__main__":
    unittest.main()

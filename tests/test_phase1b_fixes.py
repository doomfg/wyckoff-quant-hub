#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 1B fixes (FIX-08, FIX-09, FIX-10 remaining items)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6 import backtest, data_loader, indicators, validate_v61
from src.wyckoff import paper_trade, plan_gen


def _weekdays(n: int, start: date = date(2026, 1, 5)) -> list[str]:
    out: list[str] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_panel(
    dates: list[str],
    codes: list[str],
    o: np.ndarray,
    h: np.ndarray,
    l: np.ndarray,
    c: np.ndarray,
    v: np.ndarray | None = None,
    valid: np.ndarray | None = None,
    in_hs300_pit: np.ndarray | None = None,
    b_close: np.ndarray | None = None,
) -> data_loader.MarketPanel:
    T, N = c.shape
    if v is None:
        v = np.full((T, N), 1e7, dtype=np.float64)
    if valid is None:
        valid = np.isfinite(c) & (c > 0) & np.isfinite(o) & (o > 0) & np.isfinite(v) & (v > 0)
    bc = b_close if b_close is not None else np.full(T, 4000.0, dtype=np.float64)
    b_ret = np.zeros(T, dtype=np.float64)
    if T > 1:
        b_ret[1:] = bc[1:] / bc[:-1] - 1.0
    mask = np.ones(N, dtype=bool)
    amt = c * v
    return data_loader.MarketPanel(
        dates=np.array(dates, dtype=str),
        codes=codes,
        meta=[{"code": cd, "name": cd} for cd in codes],
        open=o,
        high=h,
        low=l,
        close=c,
        vol=v,
        turnover=np.full((T, N), 0.01, dtype=np.float64),
        amount=amt,
        raw_price=c.copy(),
        open_raw=o.copy(),
        valid=valid,
        limit_pct=np.full((T, N), 0.10, dtype=np.float64),
        min_lot=np.array([200 if cd.startswith("sh688") else 100 for cd in codes], dtype=np.int64),
        mask_hs300=mask,
        mask_pool45=np.zeros(N, dtype=bool),
        mask_hs300_excl45=mask,
        b_open=bc.copy(),
        b_high=bc * 1.002,
        b_low=bc * 0.998,
        b_close=bc.copy(),
        b_vol=np.full(T, 1e8, dtype=np.float64),
        b_ret=b_ret,
        ew_hs300_ret=np.zeros(T, dtype=np.float64),
        ew_excl45_ret=np.zeros(T, dtype=np.float64),
        ew_pool45_ret=np.zeros(T, dtype=np.float64),
        in_hs300_pit=in_hs300_pit,
        pit_mode=in_hs300_pit is not None,
    )


def _dummy_ind(panel: data_loader.MarketPanel, b_above_ma60: np.ndarray | None = None) -> dict[str, object]:
    T, N = panel.close.shape
    zeros = np.zeros((T, N), dtype=bool)
    return {
        "is_one_word_up": zeros,
        "is_one_word_down": zeros,
        "is_open_limit_up": zeros,
        "is_open_limit_down": zeros,
        "is_close_limit_down": zeros,
        "atr20": np.full((T, N), 0.4, dtype=np.float64),
        "atr20_prev": np.full((T, N), 0.4, dtype=np.float64),
        "prev3_low": panel.low * 0.98,
        "vr20": np.ones((T, N), dtype=np.float64),
        "close_pos": np.full((T, N), 0.5, dtype=np.float64),
        "rng": panel.high - panel.low,
        "is_VSB": zeros,
        "is_3L_vol": zeros,
        "pos_60": np.full((T, N), 0.5, dtype=np.float64),
        "n_eff_20": np.full((T, N), 12.0, dtype=np.float64),
        "bb_lb_1618": panel.close * 0.85,
        "b_above_ma60": b_above_ma60 if b_above_ma60 is not None else np.ones(T, dtype=bool),
        "rv20": np.full((T, N), 0.2, dtype=np.float64),
        "rv_med250": np.full((T, N), 0.2, dtype=np.float64),
        "rs_down_60": np.zeros((T, N), dtype=np.float64),
    }


def _patch_paper_env(sim: Path, plans: Path, snaps: Path, scans: Path, ckpts: Path, uni: dict, bars_by_code: dict, slip: float = 0.0):
    return (
        mock.patch.object(paper_trade, "SIM_DIR", sim),
        mock.patch.object(paper_trade, "ACC_PATH", sim / "account.json"),
        mock.patch.object(paper_trade, "NAV_PATH", sim / "nav.csv"),
        mock.patch.object(paper_trade, "TRADES_PATH", sim / "trades.jsonl"),
        mock.patch.object(paper_trade, "PLANS_DIR", plans),
        mock.patch.object(paper_trade, "SNAP_DIR", snaps),
        mock.patch.object(paper_trade, "SHADOWS_PATH", sim / "shadows.jsonl"),
        mock.patch.object(paper_trade, "STATE_PATH", sim / "latest_state.json"),
        mock.patch.object(paper_trade, "SCANS_DIR", scans),
        mock.patch.object(paper_trade, "CHECKPOINTS_DIR", ckpts),
        mock.patch.object(paper_trade, "SLIPPAGE_BPS", slip),
        mock.patch.object(paper_trade, "STOP_SLIPPAGE_BPS", slip),
        mock.patch.object(paper_trade, "universe_map", return_value=uni),
        mock.patch.object(paper_trade, "benchmark_code", return_value="sh000300"),
        mock.patch.object(paper_trade, "load_status", return_value={}),
        mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
        mock.patch.object(
            paper_trade,
            "read_csv_bars",
            side_effect=lambda c, drop_intraday=True: [dict(r) for r in bars_by_code.get(c, [])],
        ),
    )


class TestPhase1BFixes(unittest.TestCase):
    # ---------- FIX-10 (1): Pure score ranking & backtest stop widening ----------
    def test_fix10_b1_ranking_and_stop_clamping(self) -> None:
        scan_src = (REPO_ROOT / "src" / "wyckoff" / "scan_v6.py").read_text("utf-8")
        self.assertIn('signals.sort(key=lambda x: (-x["score"], x["code"]))', scan_src)
        self.assertNotIn('0 if "B1" in x["signal"] else 1', scan_src)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            scans, paper = tmp / "scans", tmp / "paper"
            scans.mkdir()
            paper.mkdir()
            # 4 existing positions -> only 1 slot left
            existing = {f"sh60000{i}": {"sector": f"S{i}"} for i in range(4)}
            (paper / "account.json").write_text(
                json.dumps({"cash": 500_000.0, "nav": 1_000_000.0, "positions": existing}),
                encoding="utf-8",
            )
            scan_payload = {
                "version": "v6",
                "date": "2026-12-29",
                "universe_size": 336,
                "scanned_count": 336,
                "vetoed_count": 0,
                "golden_pits_count": 0,
                "regime_slot_scale": 1.0,
                "benchmark": {"regime_slot_scale": 1.0},
                "signals": [
                    {
                        "code": "sh600010", "name": "低分B1", "pool_tag": "HS300", "sector": "X1",
                        "signal": "B1三高确认", "close": 10.0, "low_3d": 9.5, "atr": 0.3,
                        "struct_stop": 9.4, "vr": 1.5, "score": 1.5, "hold_days": 12,
                    },
                    {
                        "code": "sh600020", "name": "高分A", "pool_tag": "HS300", "sector": "X2",
                        "signal": "A起涨点", "close": 10.0, "low_3d": 9.98, "atr": 0.05,
                        "struct_stop": 10.00, "vr": 3.5, "score": 3.5, "hold_days": 12,
                    },
                ],
            }
            (scans / "latest.json").write_text(json.dumps(scan_payload), encoding="utf-8")
            with (
                mock.patch.object(plan_gen, "SCANS_DIR", scans),
                mock.patch.object(plan_gen, "ACC_PATH", paper / "account.json"),
                mock.patch.object(plan_gen, "PLANS_DIR", paper / "plans"),
                mock.patch.object(plan_gen, "universe_map", return_value={}),
            ):
                plan = plan_gen.run()

        self.assertEqual(len(plan["orders"]), 1)
        o = plan["orders"][0]
        # Higher-score A beats lower-score B1
        self.assertEqual(o["code"], "sh600020")
        # struct_stop >= 0.99 * price widens to 0.94 * price (matches backtest.py)
        self.assertAlmostEqual(o["price"], 10.05, places=2)
        self.assertAlmostEqual(o["stop"], round(10.05 * 0.94, 2), places=2)

    # ---------- FIX-10 (2): Benchmark-day hold count & t+1 open exit ----------
    def test_fix10_paper_trade_hold_timing_and_open_exit(self) -> None:
        dates = _weekdays(30)
        bench_rows = [{"date": d, "o": 4000.0, "c": 4000.0, "h": 4010.0, "l": 3990.0, "v": 1e8} for d in dates]
        d_plan, d_buy, d_susp, d_res, d_exp, d_exit = dates[-6], dates[-5], dates[-4], dates[-3], dates[-2], dates[-1]
        stk_rows = [{"date": d, "o": 10.0, "c": 10.0, "h": 10.1, "l": 9.9, "v": 1e7} for d in dates if d != d_susp]
        # Set distinct open price on exit day so we verify OPEN fill (not close!)
        stk_rows[-1] = {"date": d_exit, "o": 10.40, "c": 9.80, "h": 10.45, "l": 9.75, "v": 1e7}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sim, plans, snaps, scans, ckpts = root / "paper", root / "paper/plans", root / "paper/snapshots", root / "scans", root / "paper/checkpoints"
            for p in (plans, snaps, scans, ckpts):
                p.mkdir(parents=True)
            (plans / f"{d_plan}.json").write_text(json.dumps({
                "version": "v6", "plan_id": f"plan-{d_plan}", "date": d_plan, "for_date": d_buy,
                "orders": [{"code": "sh600000", "name": "浦发银行", "type": "limit_buy", "price": 10.05,
                            "amount": 100_000.0, "stop": 9.0, "hold_days": 5}],
            }), encoding="utf-8")
            (sim / "account.json").write_text(json.dumps({
                "cash": 1_000_000.0, "positions": {}, "init_date": d_plan, "last_date": d_plan, "nav": 1_000_000.0,
            }), encoding="utf-8")
            # Override hold_days to 3 after plan load via direct plan update -> days: 0(buy), 1(susp), 2(res), 3(exp->queue), 4(open exit)
            p_obj = json.loads((plans / f"{d_plan}.json").read_text("utf-8"))
            p_obj["orders"][0]["hold_days"] = 5
            (plans / f"{d_plan}.json").write_text(json.dumps(p_obj), encoding="utf-8")

            uni = {"sh600000": {"code": "sh600000", "name": "浦发银行", "limit_pct": 10, "min_lot": 100, "pool_tag": "HS300"}}
            bars = {"sh000300": bench_rows, "sh600000": stk_rows}
            patches = _patch_paper_env(sim, plans, snaps, scans, ckpts, uni, bars, slip=0.0)
            with (patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7],
                  patches[8], patches[9], patches[10], patches[11], patches[12], patches[13], patches[14], patches[15], patches[16]):
                # Patch min hold=5? Set hold=3 in account after buy to test suspension counting precisely with hold=3!
                st_buy = paper_trade.run(target_date=d_buy)
                self.assertEqual(st_buy["positions"][0]["days"], 0)
                acc = json.loads((sim / "account.json").read_text("utf-8"))
                acc["positions"]["sh600000"]["hold"] = 3
                (sim / "account.json").write_text(json.dumps(acc), encoding="utf-8")

                st_susp = paper_trade.run(target_date=d_susp)
                # Suspended day MUST count on benchmark calendar!
                self.assertEqual(st_susp["positions"][0]["days"], 1)

                st_res = paper_trade.run(target_date=d_res)
                self.assertEqual(st_res["positions"][0]["days"], 2)

                st_exp = paper_trade.run(target_date=d_exp)
                # Reaches hold=3 -> queues pending_exit, still held at close!
                self.assertEqual(st_exp["position_count"], 1)
                self.assertEqual(st_exp["positions"][0]["days"], 3)
                acc2 = json.loads((sim / "account.json").read_text("utf-8"))
                self.assertEqual(acc2["positions"]["sh600000"]["pending_exit"], "TIME_EXPIRY")

                st_exit = paper_trade.run(target_date=d_exit)
                self.assertEqual(st_exit["position_count"], 0)
                self.assertEqual(len(st_exit["executed_today"]), 1)
                ex = st_exit["executed_today"][0]
                self.assertEqual(ex["type"], "open_sell")
                self.assertAlmostEqual(ex["price"], 10.40, places=3)

    # ---------- FIX-10 (3): Dense indicators eliminate suspension NaN contagion ----------
    def test_fix10_dense_indicators_no_suspension_nan_contagion(self) -> None:
        T, N = 120, 2
        dates = _weekdays(T)
        base = np.linspace(10.0, 14.0, T)
        c = np.column_stack([base, base * 1.1])
        o = c * 0.995
        h = c * 1.01
        l = c * 0.99
        v = np.full((T, N), 1e6, dtype=np.float64)
        valid = np.ones((T, N), dtype=bool)
        # Inject 1-day suspension on stock 0 at t=70
        o[70, 0] = h[70, 0] = l[70, 0] = c[70, 0] = v[70, 0] = np.nan
        valid[70, 0] = False

        p_full = _make_panel(dates, ["sh600001", "sh600002"], o, h, l, c, v, valid)
        ind_full = indicators.compute_indicators(p_full)
        self.assertIn("box_width", ind_full)
        self.assertTrue(np.isnan(ind_full["ma20"][70, 0]))
        self.assertTrue(np.isfinite(ind_full["ma20"][71, 0]))
        self.assertTrue(np.isfinite(ind_full["ma60"][71, 0]))
        self.assertTrue(np.isfinite(ind_full["atr20"][71, 0]))
        self.assertTrue(np.isfinite(ind_full["ret1"][71, 0]))

        # Truncation invariance on dense indicators
        k = 90
        p_tr = _make_panel(dates[:k], ["sh600001", "sh600002"], o[:k], h[:k], l[:k], c[:k], v[:k], valid[:k])
        ind_tr = indicators.compute_indicators(p_tr)
        for key in ("ma20", "ma60", "atr20", "vr20", "rv20", "ret1", "ret10", "ret60"):
            np.testing.assert_allclose(ind_tr[key], ind_full[key][:k], rtol=1e-12, atol=1e-12, equal_nan=True)

    # ---------- FIX-10 (4): Research vs Production end-to-end parity & intraday 1R ----------
    def test_fix10_research_vs_prod_end_to_end_parity(self) -> None:
        T = 32
        dates = _weekdays(T)
        o = np.full((T, 1), 10.0, dtype=np.float64)
        h = np.full((T, 1), 10.1, dtype=np.float64)
        l = np.full((T, 1), 9.9, dtype=np.float64)
        c = np.full((T, 1), 10.0, dtype=np.float64)
        # Signal at t=24 (close=10.00), entry at t=25 (o=10.00, c=10.02), exit queued at t=30 (days=5), sold at t=31 OPEN=10.60
        c[24, 0] = 10.0
        o[25, 0], h[25, 0], l[25, 0], c[25, 0] = 10.00, 10.10, 9.95, 10.02
        for t in range(26, 31):
            o[t, 0], h[t, 0], l[t, 0], c[t, 0] = 10.10, 10.20, 10.05, 10.15
        o[31, 0], h[31, 0], l[31, 0], c[31, 0] = 10.60, 10.70, 10.15, 10.20

        panel = _make_panel(dates, ["sh600000"], o, h, l, c)
        ind = _dummy_ind(panel)
        sig_m = np.zeros((T, 1), dtype=bool)
        sig_m[24, 0] = True
        stop_ov = np.full((T, 1), 9.50, dtype=np.float64)

        for em, plan_type in (("moo", "open_buy"), ("limit_1005", "limit_buy")):
            res = backtest.simulate_portfolio(
                panel, ind, {"dist_veto": np.zeros((T, 1), dtype=bool)}, sig_m, np.array([True]),
                start_date=dates[23], max_pos=5, hold_days_int=5,
                slippage_bps=10.0, breakeven_buf=1.004, stop_override=stop_ov, entry_mode=em,
            )
            nav_bt = float(res["nav"][-1])

            bench_rows = [{"date": d, "o": 4000.0, "c": 4000.0, "h": 4010.0, "l": 3990.0, "v": 1e8} for d in dates]
            stk_rows = [
                {"date": dates[t], "o": float(o[t, 0]), "h": float(h[t, 0]), "l": float(l[t, 0]), "c": float(c[t, 0]), "v": 1e7}
                for t in range(T)
            ]
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                sim, plans, snaps, scans, ckpts = root / "paper", root / "paper/plans", root / "paper/snapshots", root / "scans", root / "paper/checkpoints"
                for p in (plans, snaps, scans, ckpts):
                    p.mkdir(parents=True)
                (plans / f"{dates[24]}.json").write_text(json.dumps({
                    "version": "v6", "plan_id": f"plan-{dates[24]}", "date": dates[24], "for_date": dates[25],
                    "orders": [{"code": "sh600000", "name": "浦发银行", "type": plan_type, "price": 10.05,
                                "amount": 200_000.0, "stop": 9.50, "hold_days": 5}],
                }), encoding="utf-8")
                (sim / "account.json").write_text(json.dumps({
                    "cash": 1_000_000.0, "positions": {}, "init_date": dates[24], "last_date": dates[24], "nav": 1_000_000.0,
                }), encoding="utf-8")
                uni = {"sh600000": {"code": "sh600000", "name": "浦发银行", "limit_pct": 10, "min_lot": 100, "pool_tag": "HS300"}}
                patches = _patch_paper_env(sim, plans, snaps, scans, ckpts, uni, {"sh000300": bench_rows, "sh600000": stk_rows}, slip=10.0)
                with (patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7],
                      patches[8], patches[9], patches[10], patches[11], patches[12], patches[13], patches[14], patches[15], patches[16]):
                    for t in range(25, T):
                        st_prod = paper_trade.run(target_date=dates[t])
                self.assertEqual(st_prod["position_count"], 0)
                self.assertEqual(st_prod["executed_today"][0]["type"], "open_sell")
                nav_prod = float(st_prod["nav"])
                rel_err = abs(nav_prod - nav_bt) / nav_bt
                self.assertLess(rel_err, 1e-4, f"NAV parity failed for {em}: prod={nav_prod} vs bt={nav_bt}")

        # Intraday limit_buy pre-entry spike MUST NOT falsely arm 1R breakeven on day 2 flat close
        o2, h2, l2, c2 = o.copy(), h.copy(), l.copy(), c.copy()
        o2[25, 0], h2[25, 0], l2[25, 0], c2[25, 0] = 10.50, 11.00, 10.00, 10.05  # intraday fill at 10.05!
        o2[26, 0], h2[26, 0], l2[26, 0], c2[26, 0] = 10.05, 10.10, 10.00, 10.05  # flat day 2
        o2[27, 0], h2[27, 0], l2[27, 0], c2[27, 0] = 10.05, 10.08, 9.95, 10.00   # would stop at false 1R ~10.09!
        p_sp = _make_panel(dates, ["sh600000"], o2, h2, l2, c2)
        ind_sp = _dummy_ind(p_sp)
        res_sp = backtest.simulate_portfolio(
            p_sp, ind_sp, {"dist_veto": np.zeros((T, 1), dtype=bool)}, sig_m, np.array([True]),
            start_date=dates[23], max_pos=5, hold_days_int=5,
            slippage_bps=0.0, breakeven_buf=1.004, stop_override=stop_ov, entry_mode="limit_1005",
        )
        # Must NOT have closed on day 27! Only exits at day 31 open (hold=5)
        self.assertEqual(res_sp["trade_dates"], [dates[31]])

    # ---------- FIX-08: PIT HS300 membership, 2D compute_ew_ret & breadth pct ----------
    def test_fix08_pit_membership_and_breadth_pct(self) -> None:
        T, N = 100, 2
        dates = _weekdays(T)
        dates_arr = np.array(dates, dtype=str)
        codes = ["sh600001", "sh600002"]
        with tempfile.TemporaryDirectory() as td:
            pit_csv = Path(td) / "hs300_pit_membership.csv"
            pit_csv.write_text(
                f"code,in_date,out_date\nsh600001,{dates[0]},{dates[79]}\nsh600002,{dates[40]},\n",
                encoding="utf-8",
            )
            pit_mat, ok = data_loader.load_pit_membership(dates_arr, codes, pit_path=pit_csv)
        self.assertTrue(ok)
        self.assertIsNotNone(pit_mat)
        self.assertTrue(pit_mat[10, 0] and not pit_mat[10, 1])
        self.assertTrue(pit_mat[50, 0] and pit_mat[50, 1])
        self.assertTrue(not pit_mat[90, 0] and pit_mat[90, 1])

        # 2D compute_ew_ret uses only active PIT members per date
        c = np.ones((T, N), dtype=np.float64) * 10.0
        for t in range(1, T):
            c[t, 0] = c[t - 1, 0] * 1.01   # +1%/day
            c[t, 1] = c[t - 1, 1] * 0.99   # -1%/day
        valid = np.ones((T, N), dtype=bool)
        ew = data_loader.compute_ew_ret(c, valid, pit_mat)
        self.assertAlmostEqual(float(ew[10]), 0.01, places=5)   # only stock 0
        self.assertAlmostEqual(float(ew[50]), 0.00, places=5)   # avg(+1%, -1%)
        self.assertAlmostEqual(float(ew[90]), -0.01, places=5)  # only stock 1

        # Breadth 4-line active_cnt & pos2_pct respect 2D PIT mask
        panel = _make_panel(dates, codes, c, c * 1.01, c * 0.99, c, valid=valid, in_hs300_pit=pit_mat)
        ind = indicators.compute_indicators(panel)
        self.assertEqual(float(ind["active_cnt"][10]), 1.0)
        self.assertEqual(float(ind["active_cnt"][50]), 2.0)
        self.assertEqual(float(ind["active_cnt"][90]), 1.0)
        self.assertIn("pos2_pct", ind)

        # simulate_portfolio supports 2D col_mask
        sig_m = np.zeros((T, N), dtype=bool)
        sig_m[85, 0] = True  # stock 0 is OUT of PIT HS300 at t=85 -> must NOT be bought!
        res = backtest.simulate_portfolio(
            panel, _dummy_ind(panel), {"dist_veto": np.zeros((T, N), dtype=bool)}, sig_m, pit_mat,
            start_date=dates[80], max_pos=5, hold_days_int=5,
        )
        self.assertEqual(res["metrics"]["trades"], 0)

    # ---------- FIX-09: Deflated Sharpe Ratio & strict nested Walk-Forward ----------
    def test_fix09_deflated_sharpe_ratio_and_nested_wf(self) -> None:
        rng = np.random.default_rng(7)
        rets = rng.normal(0.001, 0.01, size=500)
        d1 = backtest.deflated_sharpe_ratio(rets, n_trials=1)
        d10 = backtest.deflated_sharpe_ratio(rets, n_trials=10)
        d100 = backtest.deflated_sharpe_ratio(rets, n_trials=100)
        self.assertGreater(d1["dsr_prob"], d10["dsr_prob"])
        self.assertGreater(d10["dsr_prob"], d100["dsr_prob"])
        self.assertLess(d1["sr0_ann"], d10["sr0_ann"])
        self.assertLess(d10["sr0_ann"], d100["sr0_ann"])

        T, N = 120, 2
        dates = _weekdays(T)
        c = np.full((T, N), 10.0, dtype=np.float64)
        for t in range(1, T):
            c[t, 0] = c[t - 1, 0] * 1.003
            c[t, 1] = c[t - 1, 1] * 1.001
        panel = _make_panel(dates, ["sh600001", "sh600002"], c, c * 1.01, c * 0.99, c)
        ind = _dummy_ind(panel)
        sig_m = np.zeros((T, N), dtype=bool)
        sig_m[10::15, 0] = True
        sig_m[15::20, 1] = True
        folds = [(dates[60], dates[89]), (dates[90], dates[119])]
        nwf = validate_v61.run_nested_walk_forward(
            panel, ind, {"dist_veto": np.zeros((T, N), dtype=bool)}, sig_m, np.ones(N, dtype=bool), folds,
            hold_candidates=(5, 10), regime_scale=0.5, slippage_bps=10.0, breakeven_buf=1.004, entry_mode="moo",
        )
        self.assertEqual(len(nwf["folds"]), 2)
        self.assertIn(nwf["folds"][0]["selected_hold"], (5, 10))
        self.assertEqual(nwf["folds"][0]["is_end"], dates[59])
        self.assertIn("dsr_prob", nwf["dsr"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

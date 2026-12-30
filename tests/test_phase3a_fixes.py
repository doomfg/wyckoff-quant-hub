#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 3A fixes (FIX-28..32, FIX-34..37)."""
from __future__ import annotations

import builtins
import datetime
import json
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import date, time as dt_time, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.wyckoff_v6 import backtest, data_loader, indicators
from src.common import json_utils, tz
from src.liquidity import cn_liquidity, us_liquidity
from src.workbench import build_site
from src.wyckoff import intraday_audit, paper_trade, scan_v5


class TestPhase3AFixes(unittest.TestCase):
    # ---------- FIX-28: Atomic writes & staging build ----------
    def test_fix28_atomic_write_preserves_original_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            target.write_text('{"good": 1}', encoding="utf-8")

            with mock.patch("src.common.json_utils.os.fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    json_utils.atomic_write_text(target, '{"corrupt": ')

            self.assertEqual(target.read_text(encoding="utf-8"), '{"good": 1}')
            leftovers = [p for p in Path(td).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            # Non-finite float rejected before overwriting original file
            with self.assertRaises(ValueError):
                with mock.patch("src.common.json_utils.sanitize_json", side_effect=lambda x: x):
                    json_utils.atomic_write_json(target, {"bad": float("nan")})
            self.assertEqual(target.read_text(encoding="utf-8"), '{"good": 1}')

    def test_fix28_build_site_staging_preserves_existing_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_root = root / "data"
            docs_data = root / "docs" / "data"
            (data_root / "bottom" / "data_v2").mkdir(parents=True)
            (docs_data / "bottom").mkdir(parents=True)
            sentinel = docs_data / "bottom" / "2026-12-28.json"
            sentinel.write_text('{"sentinel": true}', encoding="utf-8")
            (data_root / "bottom" / "data_v2" / "2026-12-29.json").write_text(
                json.dumps({"date": "2026-12-29", "total": 50}), encoding="utf-8"
            )

            with (
                mock.patch.object(build_site, "DATA_ROOT", data_root),
                mock.patch.object(build_site, "DOCS_DATA", docs_data),
                mock.patch.object(build_site, "load_status", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaises(RuntimeError):
                    build_site.build()

            self.assertTrue(sentinel.exists())
            self.assertEqual(json.loads(sentinel.read_text("utf-8")), {"sentinel": True})
            staging_dirs = [p for p in (root / "docs").iterdir() if p.name.startswith(".staging_")]
            self.assertEqual(staging_dirs, [])

    # ---------- FIX-29: CI workflow security & concurrency checks ----------
    def test_fix29_ci_workflows_hardened(self) -> None:
        monthly = (REPO_ROOT / ".github" / "workflows" / "monthly_macro.yml").read_text("utf-8")
        daily = (REPO_ROOT / ".github" / "workflows" / "daily_pipeline.yml").read_text("utf-8")
        ci_tests = REPO_ROOT / ".github" / "workflows" / "ci_tests.yml"

        self.assertTrue(ci_tests.exists())
        self.assertNotIn("${{ github.event.inputs.", monthly)
        self.assertIn("type: choice", monthly)
        self.assertIn("group: daily-quant-pipeline", monthly)
        self.assertIn("group: daily-quant-pipeline", daily)
        self.assertIn("git pull --rebase --autostash", monthly)
        self.assertIn("git pull --rebase --autostash", daily)
        self.assertIn("--strict-date", monthly)
        self.assertIn("pytest", ci_tests.read_text("utf-8"))

    # ---------- FIX-30: Backtest col_mask copy equality, calendar CAGR, dirty code ----------
    def test_fix30_dirty_codes_and_copied_mask_benchmark(self) -> None:
        self.assertIn("sh601377", data_loader.EXCLUDED_DIRTY_CODES)

        # Build synthetic 60-day panel where mask_hs300_excl45 != mask_hs300
        T, N = 60, 3
        d0 = date(2025, 1, 2)
        dates_list = []
        d = d0
        while len(dates_list) < T:
            if d.weekday() < 5:
                dates_list.append(d.isoformat())
            d += timedelta(days=1)
        dates = np.array(dates_list, dtype=str)
        close = np.ones((T, N), dtype=np.float64) * 10.0
        for t in range(1, T):
            close[t, 0] = close[t - 1, 0] * 1.002  # excl45 stock A
            close[t, 1] = close[t - 1, 1] * 1.001  # excl45 stock B
            close[t, 2] = close[t - 1, 2] * 1.015  # pool45 stock C (much faster!)
        valid = np.ones((T, N), dtype=bool)
        mask_hs300 = np.array([True, True, True], dtype=bool)
        mask_p45 = np.array([False, False, True], dtype=bool)
        mask_excl45 = np.array([True, True, False], dtype=bool)
        panel = data_loader.MarketPanel(
            dates=dates, codes=["sh600001", "sh600002", "sh600003"],
            meta=[{}, {}, {}],
            open=close, high=close * 1.01, low=close * 0.99, close=close,
            vol=np.full((T, N), 1e6), turnover=np.full((T, N), 0.01),
            amount=np.full((T, N), 1e7), raw_price=close, open_raw=close,
            valid=valid, limit_pct=np.full((T, N), 0.10),
            min_lot=np.array([100, 100, 100], dtype=np.int64),
            mask_hs300=mask_hs300, mask_pool45=mask_p45, mask_hs300_excl45=mask_excl45,
            b_open=np.full(T, 4000.0), b_high=np.full(T, 4010.0), b_low=np.full(T, 3990.0),
            b_close=np.full(T, 4000.0), b_vol=np.full(T, 1e8), b_ret=np.zeros(T),
            ew_hs300_ret=data_loader.compute_ew_ret(close, valid, mask_hs300),
            ew_excl45_ret=data_loader.compute_ew_ret(close, valid, mask_excl45),
            ew_pool45_ret=data_loader.compute_ew_ret(close, valid, mask_p45),
        )
        ones = np.ones((T, N), dtype=np.float64)
        zeros = np.zeros((T, N), dtype=bool)
        ind = {
            "is_one_word_up": zeros, "is_one_word_down": zeros,
            "is_open_limit_up": zeros, "is_open_limit_down": zeros, "is_close_limit_down": zeros,
            "atr20": ones * 0.2, "atr20_prev": ones * 0.2, "prev3_low": close * 0.95,
            "vr20": ones, "close_pos": ones * 0.5, "rng": ones * 0.2,
            "is_VSB": zeros, "is_3L_vol": zeros, "pos_60": ones * 0.5,
            "n_eff_20": ones * 12, "bb_lb_1618": close * 0.9,
            "b_above_ma60": np.ones(T, dtype=bool), "rv20": ones * 0.2, "rv_med250": ones * 0.2,
            "rs_down_60": np.zeros((T, N)),
        }
        sig = {"dist_veto": zeros}
        r_orig = backtest.simulate_portfolio(panel, ind, sig, zeros, panel.mask_hs300_excl45)
        r_copy = backtest.simulate_portfolio(panel, ind, sig, zeros, panel.mask_hs300_excl45.copy())
        self.assertEqual(r_orig["metrics"]["ew_cagr_pct"], r_copy["metrics"]["ew_cagr_pct"])

        # Calendar-year CAGR check on known NAV curve
        nav = np.linspace(1_000_000.0, 1_100_000.0, T)
        m = backtest._compute_metrics(
            nav, dates, panel.b_close, panel.ew_excl45_ret,
            [], [], [], 0.0, np.zeros(T), 0, T - 1,
        )
        expected_yrs = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days / 365.25
        expected_cagr = round(((1.1) ** (1.0 / expected_yrs) - 1.0) * 100.0, 2)
        self.assertAlmostEqual(m["cagr_pct"], expected_cagr, places=2)

    # ---------- FIX-31: Real causal P&F X/O reversal-column state machine ----------
    def test_fix31_pf_columns_discriminates_and_is_causal(self) -> None:
        T = 60
        # Col 0: monotonic uptrend (single X column); Col 1: oscillating range (many reversals)
        h = np.zeros((T, 2), dtype=np.float64)
        l = np.zeros((T, 2), dtype=np.float64)
        for t in range(T):
            h[t, 0] = 10.0 + t * 0.5 + 0.1
            l[t, 0] = 10.0 + t * 0.5 - 0.1
            swing = 0.30 if (t % 2 == 0) else -0.30
            h[t, 1] = 10.0 + swing + 0.05
            l[t, 1] = 10.0 + swing - 0.05
        valid = np.ones((T, 2), dtype=bool)
        bx = np.full((T, 2), 0.3, dtype=np.float64)

        cols_1 = indicators._compute_pf_columns(h, l, valid, bx, reversal_boxes=1, window=40)
        cols_3 = indicators._compute_pf_columns(h, l, valid, bx, reversal_boxes=3, window=40)
        self.assertEqual(cols_1[-1, 0], 1.0)
        self.assertGreater(cols_1[-1, 1], cols_3[-1, 1])

        # Prefix invariance (strict causality)
        h_mod = h.copy()
        l_mod = l.copy()
        h_mod[30:, :] += 50.0
        l_mod[30:, :] += 45.0
        cols_mod = indicators._compute_pf_columns(h_mod, l_mod, valid, bx, reversal_boxes=3, window=40)
        np.testing.assert_array_equal(cols_3[:30], cols_mod[:30])

    # ---------- FIX-32: Mixed plan sells-before-buys, invalid sell shares, cash step-down, scan_v5 isolation ----------
    def test_fix32_paper_trade_boundaries_and_scan_v5_isolation(self) -> None:
        self.assertNotEqual(scan_v5.SCANS_DIR.name, "scans")
        self.assertIn("scans_v5", str(scan_v5.SCANS_DIR))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sim = root / "paper"
            plans = sim / "plans"
            snaps = sim / "snapshots"
            scans = root / "scans"
            ckpts = sim / "checkpoints"
            for p in (plans, snaps, scans, ckpts):
                p.mkdir(parents=True)

            dates = ["2026-01-05", "2026-01-06", "2026-01-07"]
            bench_rows = [{"date": dt, "o": 4000.0, "c": 4000.0, "h": 4010.0, "l": 3990.0, "v": 1e8} for dt in dates]
            # Short-history stock (only 3 bars < 20!) still loaded for held position
            short_rows = [{"date": dt, "o": 10.0, "c": 10.0, "h": 10.1, "l": 9.9, "v": 1e7} for dt in dates]
            buy_rows = [{"date": dt, "o": 10.0, "c": 10.0, "h": 10.1, "l": 9.9, "v": 1e7} for dt in dates]

            # Account holds 1 position (sh600001) + tiny cash; mixed plan puts limit_buy BEFORE sell!
            (sim / "account.json").write_text(json.dumps({
                "cash": 1005.0,  # just enough for 100 shares at 10.00? 1000+5=1005 exact!
                "positions": {
                    "sh600001": {
                        "name": "旧仓", "limit_pct": 10, "min_lot": 100, "shares": 1000,
                        "cost": 10.0, "entry_fee": 5.0, "entry_date": dates[0], "days": 1,
                        "stop": 8.0, "init_stop": 8.0, "highest": 10.0, "hold": 12,
                    }
                },
                "init_date": dates[0], "last_date": dates[1], "nav": 11005.0,
            }), encoding="utf-8")

            # Invalid sell shares (-200, 0, odd-lot 950 leaving 50) + valid buy after valid sell
            (plans / f"{dates[1]}.json").write_text(json.dumps({
                "version": "v6", "plan_id": f"plan-{dates[1]}", "date": dates[1], "for_date": dates[2],
                "orders": [
                    {"code": "sh600002", "name": "新买", "type": "limit_buy", "price": 10.0, "amount": 5000.0, "stop": 9.0, "hold_days": 12},
                    {"code": "sh600001", "name": "负股卖", "type": "close_sell", "shares": -200},
                    {"code": "sh600001", "name": "零股卖", "type": "close_sell", "shares": 0},
                    {"code": "sh600001", "name": "余零卖", "type": "close_sell", "shares": 950},
                ],
            }), encoding="utf-8")

            uni = {
                "sh600001": {"code": "sh600001", "name": "旧仓", "limit_pct": 10, "min_lot": 100, "pool_tag": "HS300"},
                "sh600002": {"code": "sh600002", "name": "新买", "limit_pct": 10, "min_lot": 100, "pool_tag": "HS300"},
            }
            with (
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
                mock.patch.object(paper_trade, "SLIPPAGE_BPS", 0.0),
                mock.patch.object(paper_trade, "universe_map", return_value=uni),
                mock.patch.object(paper_trade, "benchmark_code", return_value="sh000300"),
                mock.patch.object(paper_trade, "load_status", return_value={}),
                mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                mock.patch.object(
                    paper_trade, "read_csv_bars",
                    side_effect=lambda c, drop_intraday=True: [dict(r) for r in (bench_rows if c == "sh000300" else (short_rows if c == "sh600001" else buy_rows))],
                ),
            ):
                # Also make sh600002 have >20 bars so it loads as buy candidate
                buy_rows_long = [
                    {"date": (date(2025, 11, 1) + timedelta(days=i)).isoformat(), "o": 10.0, "c": 10.0, "h": 10.1, "l": 9.9, "v": 1e7}
                    for i in range(25)
                ] + buy_rows
                with mock.patch.object(
                    paper_trade, "read_csv_bars",
                    side_effect=lambda c, drop_intraday=True: [dict(r) for r in (bench_rows if c == "sh000300" else (short_rows if c == "sh600001" else buy_rows_long))],
                ):
                    st = paper_trade.run(target_date=dates[2])

            # Invalid sells (-200, 0, 950) all rejected; sh600001 stays 1000 shares (short history loaded!)
            pos_map = {p["code"]: p for p in st["positions"]}
            self.assertEqual(pos_map["sh600001"]["shares"], 1000)
            # Buy stepped down from 5000 RMB budget to 100 shares (1000 + 5.01 = 1005.01 > 1005.0 -> 0 shares)
            # Wait: verify with cash=1010 next!
            self.assertEqual(len([t for t in st["executed_today"] if t["code"] == "sh600001"]), 0)

            # Verify valid sell-before-buy + tight cash step-down on a clean run
            (sim / "account.json").write_text(json.dumps({
                "cash": 1500.0,
                "positions": {
                    "sh600001": {
                        "name": "旧仓", "limit_pct": 10, "min_lot": 100, "shares": 100,
                        "cost": 10.0, "entry_fee": 5.0, "entry_date": dates[0], "days": 1,
                        "stop": 8.0, "init_stop": 8.0, "highest": 10.0, "hold": 12,
                    }
                },
                "init_date": dates[0], "last_date": dates[1],
                "nav": 50_000.0, "peak_nav": 50_000.0,
            }), encoding="utf-8")
            (plans / f"{dates[1]}.json").write_text(json.dumps({
                "version": "v6", "plan_id": f"plan-step-{dates[1]}", "date": dates[1], "for_date": dates[2],
                "orders": [
                    # limit_buy intentionally placed BEFORE close_sell; cash=1500 only covers 100 sh,
                    # sell releases ~994.9 RMB (total ~2494.9 -> steps down from 5000 RMB order to 200 sh!)
                    {"code": "sh600002", "name": "新买", "type": "limit_buy", "price": 10.0, "amount": 5000.0, "stop": 9.0, "hold_days": 12},
                    {"code": "sh600001", "name": "旧仓", "type": "close_sell", "shares": "all"},
                ],
            }), encoding="utf-8")
            with (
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
                mock.patch.object(paper_trade, "SLIPPAGE_BPS", 0.0),
                mock.patch.object(paper_trade, "universe_map", return_value=uni),
                mock.patch.object(paper_trade, "benchmark_code", return_value="sh000300"),
                mock.patch.object(paper_trade, "load_status", return_value={}),
                mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                mock.patch.object(
                    paper_trade, "read_csv_bars",
                    side_effect=lambda c, drop_intraday=True: [dict(r) for r in (bench_rows if c == "sh000300" else (short_rows if c == "sh600001" else buy_rows_long))],
                ),
            ):
                st2 = paper_trade.run(target_date=dates[2], force=True)
            self.assertEqual(st2["executed_today"][0]["side"], "sell")
            self.assertEqual(st2["executed_today"][1]["side"], "buy")
            self.assertEqual(st2["position_count"], 1)
            self.assertEqual(st2["positions"][0]["code"], "sh600002")
            self.assertEqual(st2["positions"][0]["shares"], 200)

    # ---------- FIX-34: VIX in US Stage 5, NCD in CN stance, lazy bs4 ----------
    def test_fix34_liquidity_aggregation_and_lazy_bs4(self) -> None:
        self.assertNotIn("TGCRRATE", us_liquidity.FRED_SERIES)
        self.assertNotIn("DGS1MO", us_liquidity.FRED_SERIES)
        self.assertNotIn("DGS3MO", us_liquidity.FRED_SERIES)

        # VIX=40 must trigger US Stage 5 alert and overall alert
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            us_dir = out_dir / "us"
            us_dir.mkdir()

            def fake_fred(sid: str, cosd: str):
                if sid == "SOFR":
                    return [("2026-12-28", 4.00)]
                if sid == "IORB":
                    return [("2026-12-28", 4.10)]
                if sid == "VIXCLS":
                    return [("2026-12-28", 40.0)]
                if sid == "EFFR":
                    return [("2026-12-28", 4.00)]
                if sid == "STLFSI4":
                    return [("2026-12-28", 0.0)]
                return []

            with (
                mock.patch.object(us_liquidity, "OUT_DIR", out_dir),
                mock.patch.object(us_liquidity, "US_DIR", us_dir),
                mock.patch.object(us_liquidity, "_fetch_fred_csv", side_effect=fake_fred),
                mock.patch.object(us_liquidity, "_fetch_json", return_value={}),
            ):
                p = us_liquidity.run()
            s5 = next(s for s in p["stages"] if s["id"] == 5)
            self.assertEqual(s5["status"], "alert")
            self.assertEqual(p["overall_status"], "alert")

        # CN stance includes NCD spread and uses >= consistently
        self.assertEqual(cn_liquidity.evaluate_cn_stance(1.50, 1.50, 5.0, 10.0, ncd_dr_bp=65.0), ("alert", "偏紧"))
        self.assertEqual(cn_liquidity.evaluate_cn_stance(1.50, 1.50, 5.0, 10.0, ncd_dr_bp=35.0), ("warn", "边际偏紧"))
        self.assertEqual(cn_liquidity.evaluate_cn_stance(1.70, 1.50, 5.0, 10.0), ("warn", "边际偏紧"))
        self.assertEqual(cn_liquidity.evaluate_cn_stance(1.90, 1.50, 5.0, 10.0), ("alert", "偏紧"))

        # Verify cn_liquidity imports cleanly even when bs4 is blocked
        orig_import = builtins.__import__

        def block_bs4(name, *args, **kwargs):
            if name == "bs4" or name.startswith("bs4."):
                raise ImportError("bs4 blocked")
            return orig_import(name, *args, **kwargs)

        cn_mod_backup = sys.modules.pop("src.liquidity.cn_liquidity", None)
        try:
            with mock.patch("builtins.__import__", side_effect=block_bs4):
                import importlib
                mod = importlib.import_module("src.liquidity.cn_liquidity")
                self.assertTrue(hasattr(mod, "evaluate_cn_stance"))
        finally:
            if cn_mod_backup is not None:
                sys.modules["src.liquidity.cn_liquidity"] = cn_mod_backup

    # ---------- FIX-35: EOD 15:20 cutoff & half-tick limit-up & down-day tail30 ----------
    def test_fix35_eod_cutoff_and_intraday_audit_half_tick(self) -> None:
        dt_1510 = datetime.datetime(2026, 12, 29, 15, 10, tzinfo=tz.SH_TZ)
        dt_1520 = datetime.datetime(2026, 12, 29, 15, 20, tzinfo=tz.SH_TZ)
        with mock.patch.object(tz, "sh_now", return_value=dt_1510):
            self.assertFalse(tz.is_market_closed_sh())
        with mock.patch.object(tz, "sh_now", return_value=dt_1520):
            self.assertTrue(tz.is_market_closed_sh())

        # prev_close=1.17 (limit-up=1.29), high=1.28 must NOT trigger limit_touch
        bars = [{"t": f"20261229{i:04d}", "o": 1.20, "c": 1.22, "h": 1.28 if i == 10 else 1.23, "l": 1.19, "v": 100.0} for i in range(48)]
        res = intraday_audit.analyze_m5_bars(bars, prev_close=1.17, limit_pct=10.0)
        self.assertIsNotNone(res)
        self.assertEqual(res["limit_touch_count"], 0)
        self.assertEqual(res["limit_open_count"], 0)

        # Down day -> tail30_ret_share_pct is None
        down_bars = [{"t": f"20261229{i:04d}", "o": 10.0 - i * 0.01, "c": 9.9 - i * 0.01, "h": 10.05 - i * 0.01, "l": 9.85 - i * 0.01, "v": 100.0} for i in range(48)]
        res_dn = intraday_audit.analyze_m5_bars(down_bars, prev_close=10.0, limit_pct=10.0)
        self.assertIsNotNone(res_dn)
        self.assertIsNone(res_dn["tail30_ret_share_pct"])

    # ---------- FIX-37: HTTPS, SRI integrity, and app.js esc() ----------
    def test_fix37_https_sri_and_app_js_esc(self) -> None:
        cn_src = (REPO_ROOT / "src" / "liquidity" / "cn_liquidity.py").read_text("utf-8")
        wl_src = (REPO_ROOT / "src" / "watchlist" / "screen.py").read_text("utf-8")
        idx_html = (REPO_ROOT / "docs" / "index.html").read_text("utf-8")
        app_js = (REPO_ROOT / "docs" / "assets" / "app.js").read_text("utf-8")

        self.assertNotIn("http://www.pbc.gov.cn", cn_src)
        self.assertNotIn("http://qt.gtimg.cn", wl_src)
        self.assertIn('integrity="sha384-', idx_html)
        self.assertIn('crossorigin="anonymous"', idx_html)
        self.assertIn('<option value="${esc(dt)}">${esc(dt)}</option>', app_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)

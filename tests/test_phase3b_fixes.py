#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 3B fixes (FIX-33 residual, FIX-38..42, Watchlist v2.1 FIX-43..49)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research import fetch_hs300_universe
from research.wyckoff_v6 import backtest, data_loader
from src.bottom_model import bottom_model_v2, fetch_industry
from src.watchlist import screen
from src.wyckoff import paper_trade, scan_v6


class TestPhase3BFixes(unittest.TestCase):
    # ---------- FIX-43: compute_wyckoff_context captures exceptions ----------
    def test_fix43_wyckoff_context_records_errors(self) -> None:
        with (
            mock.patch("src.common.market_data.benchmark_code", return_value="sh000300"),
            mock.patch("src.wyckoff.scan_v6.build_benchmark_regime", side_effect=RuntimeError("bench fail")),
            mock.patch("src.common.market_data.read_csv_bars", side_effect=ValueError("bad csv")),
        ):
            bench_info, ctx = screen.compute_wyckoff_context(["600183"])
        self.assertIn("err", bench_info)
        self.assertIn("bench fail", bench_info["err"])
        self.assertFalse(ctx["600183"]["available"])
        self.assertIn("ValueError:bad csv", ctx["600183"]["err"])

    # ---------- FIX-44: finite checks in _to_float & fetch_quotes ----------
    def test_fix44_to_float_and_fetch_quotes_reject_nonfinite(self) -> None:
        self.assertIsNone(screen._to_float(float("nan")))
        self.assertIsNone(screen._to_float(float("inf")))
        self.assertIsNone(screen._to_float("nan"))
        self.assertEqual(screen._to_float("12.5"), 12.5)

        def _qq_line(code: str, name: str, price: str) -> str:
            fields = [""] * 52
            fields[1] = name
            fields[2] = code
            fields[3] = price
            fields[30] = "20261229150000"
            fields[32] = "1.2"
            fields[39] = "15.0"
            fields[45] = "100.0"
            fields[46] = "2.5"
            return f'v_sh{code}="' + "~".join(fields) + '";'

        raw = "\n".join([
            _qq_line("600001", "正常", "10.5"),
            _qq_line("600002", "零价", "0"),
            _qq_line("600003", "负价", "-5.0"),
            _qq_line("600004", "NaN价", "NaN"),
        ])
        with mock.patch.object(screen, "fetch", return_value=raw):
            q = screen.fetch_quotes(["600001", "600002", "600003", "600004"])
        self.assertEqual(list(q.keys()), ["600001"])

    # ---------- FIX-45: refinancing excludes unimplemented plans & paginates ----------
    def test_fix45_refinancing_filters_unimplemented_and_paginates(self) -> None:
        calls: list[str] = []

        def fake_fetch_json_paginated(base_url: str, page_size: int = 100, max_pages: int = 5, allow_empty: bool = True):
            calls.append(base_url)
            if "RPT_SEO_DETAIL" in base_url:
                return [
                    {"ISSUE_DATE": "2025-06-01", "TOTAL_RAISE_FUNDS": 10e8, "ISSUE_PROGRESS": "实施完成"},
                    {"ISSUE_DATE": "2025-07-01", "TOTAL_RAISE_FUNDS": 50e8, "ISSUE_PROGRESS": "董事会预案"},
                    {"ISSUE_DATE": "2025-08-01", "TOTAL_RAISE_FUNDS": 30e8, "ISSUE_PROGRESS": "终止实施"},
                ], True, None
            return [
                {"VALUE_DATE": "2024-03-01", "ACTUAL_ISSUE_SCALE": 5.0, "PROGRESS": "已实施"},
                {"VALUE_DATE": "2024-04-01", "ACTUAL_ISSUE_SCALE": 20.0, "PROGRESS": "未实施"},
            ], True, None

        with mock.patch.object(screen, "fetch_json_paginated", side_effect=fake_fetch_json_paginated):
            res = screen.fetch_refinancing_5y("600183", 2026)
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(res["refi_5y_yi"], 15.0, places=2)
        self.assertEqual(len(res["events"]), 2)
        self.assertEqual(len(calls), 2)

        # Verify fetch_json_paginated stops cleanly across 2 pages
        p1 = json.dumps({"code": 0, "result": {"pages": 2, "data": [{"i": 1}, {"i": 2}]}})
        p2 = json.dumps({"code": 0, "result": {"pages": 2, "data": [{"i": 3}]}})
        with mock.patch.object(screen, "fetch", side_effect=[p1, p2]):
            rows, ok, err = screen.fetch_json_paginated("https://example.com/api", page_size=2, max_pages=5)
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(len(rows), 3)

    # ---------- FIX-46: pos_yrs == 0 fails gate, missing fields mark data_incomplete, eff_growth=None -> 40 ----------
    def test_fix46_zero_profit_years_and_incomplete_data_flag(self) -> None:
        # Keep this synthetic test year-independent: with empty annual data use_yr falls back to sh_today().year.
        current_year = screen.sh_today().year
        scores = screen.compute_scores(
            dist_pct=0.0, typ="半导体", peg=None, div_yield_pct=None, target_div_yield_pct=2.0,
            positive_profit_years=0, min_positive_years=3, roe_pct=None, min_roe_pct=10.0,
            debt_ratio_pct=None, max_debt_ratio_pct=65.0, payout_ratio_pct=None, min_payout_pct=20.0,
            dividend_years=0, min_dividend_years=3, fcf_div_cover_3y=None, min_fcf_div_cover_3y=0.8,
            refi_5y_yi=None, div_5y_cash_yi=0.0, max_refi_ratio=1.0,
            eff_growth_pct=None, rev_yoy_pct=None, min_yoy_pct=0.0,
            wyckoff_stage=None, rs_ok=None, weights=screen.DEFAULT_RULES["score_weights"],
        )
        # fund_g = 40.0, wy_score = 55.0 -> t_score = 0.6*40 + 0.4*55 = 46.0 (NOT 0.6*55+0.4*55=55.0)
        self.assertAlmostEqual(scores["score_trend"], 46.0, places=1)

        row = screen.evaluate_stock(
            s={"code": "688001", "name": "测试股", "type": "芯片设计", "pe_low": 20, "pe_high": 30},
            qq={"price": 20.0, "mcap_yi": 100.0, "chg_pct": 0.0, "pb": 2.0},
            income={"ok": True, "annual": {}, "positive_profit_years": 0},
            balance={"ok": False},
            cashflow={"ok": False},
            cpd={"ok": False},
            div_info={"ok": False},
            refi_info={"ok": False},
            wyckoff=None,
            rules=screen.DEFAULT_RULES,
            ovr_year=current_year,
            ovr_vals={"688001": 5.0},
            status="active",
            ref_date_str=screen.sh_today_str(),
        )
        self.assertIsNotNone(row)
        self.assertFalse(row["gate_pass"])
        self.assertTrue(any("连续正盈利仅0年" in r for r in row["gate_reasons"]))
        self.assertTrue(row["data_incomplete"])
        self.assertIn("数据待核", row["flags"])

    # ---------- FIX-47: renderHealth detects wyckoff_ok < wlTotal and missing counts ----------
    def test_fix47_health_pill_checks_watchlist_wyckoff_and_missing(self) -> None:
        js_probe = r"""
const fs = require('fs');
const src = fs.readFileSync('docs/assets/app.js', 'utf8');
const m = src.match(/function renderHealth\(\) \{[\s\S]*?\n  \}/);
if (!m) throw new Error('renderHealth not found');
function evalCase(manifest) {
  const els = { healthPill: { className: '', textContent: '', title: '' }, footerMeta: { textContent: '' } };
  const fn = new Function('state', '$', m[0] + '\nreturn renderHealth();');
  fn({ manifest }, (id) => els[id]);
  return els.healthPill;
}
const p1 = evalCase({ data_health: { market_canonical_date: '2026-12-29', market_total: 337, market_stale_count: 0, market_failed_count: 0, watchlist_health: { total_stocks: 12, quotes_ok: 12, income_ok: 12, balance_ok: 12, cashflow_ok: 12, cpd_ok: 12, dividend_ok: 12, refi_ok: 12, wyckoff_ok: 0 } } });
if (p1.className !== 'pill pill-warn') throw new Error('wyckoff_ok=0 should warn, got ' + JSON.stringify(p1));
const p2 = evalCase({ data_health: { market_canonical_date: '2026-12-29', market_total: 337, market_stale_count: 0, market_failed_count: 0, watchlist_health: { total_stocks: 12, quotes_ok: 12 } } });
if (p2.className !== 'pill pill-warn') throw new Error('missing counts should warn, got ' + JSON.stringify(p2));
const p3 = evalCase({ data_health: { market_canonical_date: '2026-12-29', market_total: 337, market_stale_count: 0, market_failed_count: 0, watchlist_health: { total_stocks: 12, quotes_ok: 12, income_ok: 12, balance_ok: 12, cashflow_ok: 12, cpd_ok: 12, dividend_ok: 12, refi_ok: 12, wyckoff_ok: 12 } } });
if (p3.className !== 'pill pill-ok') throw new Error('all ok should be ok, got ' + JSON.stringify(p3));
console.log('NODE_FIX47_OK');
"""
        proc = subprocess.run(["node", "-e", js_probe], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
        self.assertIn("NODE_FIX47_OK", proc.stdout)

    # ---------- FIX-49: parse_dividend_rows deduplicates duplicate announcements ----------
    def test_fix49_dividend_deduplication(self) -> None:
        rows = [
            {"REPORT_DATE": "2025-12-31", "PRETAX_BONUS_RMB": 5.0, "TOTAL_SHARES": 1e8, "ASSIGN_PROGRESS": "股东大会通过"},
            {"REPORT_DATE": "2025-12-31", "PRETAX_BONUS_RMB": 5.0, "TOTAL_SHARES": 1e8, "ASSIGN_PROGRESS": "实施分配", "EX_DIVIDEND_DATE": "2026-06-01"},
        ]
        parsed = screen.parse_dividend_rows(rows, "2026-12-29")
        # Must count 0.5 yi once (NOT 1.0 yi!)
        self.assertAlmostEqual(parsed["fy_div_cash_yi"], 0.5, places=4)
        self.assertAlmostEqual(parsed["ttm_cash_yi"], 0.5, places=4)

    # ---------- FIX-38: breadth_4line forward-fills suspended stock & adds percentages ----------
    def test_fix38_breadth_4line_forward_fill_and_pct(self) -> None:
        bench_dates = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
        rows = []
        t_5 = bench_dates[-6]
        for d in bench_dates:
            if d == t_5:
                continue  # simulate suspension on t-5
            rows.append({"date": d, "c": 20.0, "ma60": 15.0, "ma10": 18.0, "ret60": 0.20, "ret10": 0.05})
        br = scan_v6.compute_breadth_4line({"sh600001": rows}, bench_dates, bench_dates[-1])
        self.assertEqual(br["pos2"], 1)
        self.assertEqual(br["delta_b5"], 0)
        self.assertEqual(br["pos2_pct"], 100.0)
        self.assertEqual(br["active_count"], 1)

    # ---------- FIX-39: aligned (m1, m2) pairs & amt_ratio excluding today ----------
    def test_fix39_bottom_model_source_fixes(self) -> None:
        src = (REPO_ROOT / "src" / "bottom_model" / "bottom_model_v2.py").read_text("utf-8")
        self.assertIn("m1_m2_pairs", src)
        self.assertIn("amts[-61:-1]", src)

    # ---------- FIX-40: odd-lot half-sell init_cost_cash & sz302 ----------
    def test_fix40_backtest_init_cost_cash_and_sz302(self) -> None:
        self.assertIn("sz302", (REPO_ROOT / "research" / "fetch_hs300_universe.py").read_text("utf-8"))
        # Construct panel where 300 shares bought at 100 (cost ~30009), half=100 sold at 120, rem=200 sold at 120
        T, N = 12, 1
        dates = np.array([(date(2026, 1, 5) + timedelta(days=i)).isoformat() for i in range(T)], dtype=str)
        close = np.full((T, N), 100.0, dtype=np.float64)
        open_p = np.full((T, N), 100.0, dtype=np.float64)
        high = np.full((T, N), 101.0, dtype=np.float64)
        low = np.full((T, N), 99.0, dtype=np.float64)
        # Day 2 open entry at 100; Day 3 closes at 120 (>= 2R with stop=90 -> triggers half sale at Day 4 open)
        close[3, 0] = 120.0
        high[3, 0] = 121.0
        open_p[4:, 0] = 120.0
        close[4:, 0] = 120.0
        high[4:, 0] = 121.0
        low[4:, 0] = 119.0
        valid = np.ones((T, N), dtype=bool)
        mask = np.array([True], dtype=bool)
        panel = data_loader.MarketPanel(
            dates=dates, codes=["sh600001"], meta=[{}],
            open=open_p, high=high, low=low, close=close,
            vol=np.full((T, N), 1e7), turnover=np.full((T, N), 0.01),
            amount=np.full((T, N), 1e9), raw_price=close, open_raw=open_p,
            valid=valid, limit_pct=np.full((T, N), 0.30),
            min_lot=np.array([100], dtype=np.int64),
            mask_hs300=mask, mask_pool45=np.array([False]), mask_hs300_excl45=mask,
            b_open=np.full(T, 4000.0), b_high=np.full(T, 4010.0), b_low=np.full(T, 3990.0),
            b_close=np.full(T, 4000.0), b_vol=np.full(T, 1e8), b_ret=np.zeros(T),
            ew_hs300_ret=np.zeros(T), ew_excl45_ret=np.zeros(T), ew_pool45_ret=np.zeros(T),
        )
        zeros = np.zeros((T, N), dtype=bool)
        sig_m = np.zeros((T, N), dtype=bool)
        sig_m[1, 0] = True
        stop_ov = np.full((T, N), 90.0)
        ind = {
            "is_one_word_up": zeros, "is_one_word_down": zeros,
            "is_open_limit_up": zeros, "is_open_limit_down": zeros, "is_close_limit_down": zeros,
            "atr20": np.full((T, N), 2.0), "atr20_prev": np.full((T, N), 2.0), "prev3_low": close * 0.9,
            "vr20": np.ones((T, N)), "close_pos": np.full((T, N), 0.5), "rng": np.full((T, N), 2.0),
            "is_VSB": zeros, "is_3L_vol": zeros, "pos_60": np.full((T, N), 0.5),
            "n_eff_20": np.full((T, N), 5), "bb_lb_1618": close * 0.85,
            "b_above_ma60": np.ones(T, dtype=bool), "rv20": np.full((T, N), 0.2),
            "rv_med250": np.full((T, N), 0.2), "rs_down_60": np.zeros((T, N)),
        }
        res = backtest.simulate_portfolio(
            panel, ind, {"dist_veto": zeros}, sig_m, mask,
            start_date=dates[1], max_pos=5, hold_days_int=5, fixed_1r_half2r=True, stop_override=stop_ov,
        )
        self.assertEqual(len(res["closed_rets"]), 1)
        # Bought ~1900 shares (~190k RMB) -> gained ~20% gross minus tiny fees -> ~19.8% (NOT distorted!)
        self.assertGreater(res["closed_rets"][0], 0.19)
        self.assertLess(res["closed_rets"][0], 0.205)

    # ---------- FIX-41 & FIX-42: zero bare open(), argparse, 持平, delta_b5=None ----------
    def test_fix41_and_fix42_hygiene_and_edge_cases(self) -> None:
        bare_re = re.compile(r"(?:json\.load|csv\.DictReader)\(open\(|for\s+\w+\s+in\s+open\(")
        offenders: list[str] = []
        for p in (REPO_ROOT / "src").rglob("*.py"):
            txt = p.read_text("utf-8")
            if bare_re.search(txt):
                offenders.append(str(p.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [], f"Found bare open() calls in src/: {offenders}")

        # fetch_industry handles 持平 -> 0.0%
        m, _, rev_yoy, _, inv_yoy = fetch_industry.parse(
            "2026年1—11月全国规模以上工业企业利润",
            "1—11月份，营业收入100.5万亿元，同比持平。产成品存货6.2万亿元，持平。",
        )
        self.assertEqual(m, "202611")
        self.assertEqual(rev_yoy, 0.0)
        self.assertEqual(inv_yoy, 0.0)

        # argparse exits 2 on missing argument value
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "src" / "wyckoff" / "scan_v6.py"), "--date"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

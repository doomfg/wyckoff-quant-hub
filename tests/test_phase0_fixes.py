#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 0 P0 fixes (FIX-01, FIX-02, FIX-07, FIX-16, FIX-17, FIX-23, FIX-27)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import market_data
from src.watchlist import screen
from src.wyckoff import paper_trade, scan_v6, selfcheck


def _gen_bars(n: int = 260, start_px: float = 20.0, vol: float = 1_000_000.0) -> list[dict]:
    rows = []
    d = date(2025, 1, 2)
    px = start_px
    for i in range(n):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        px = px * (1.0 + (0.002 if i % 3 else -0.001))
        rows.append({
            "date": d.isoformat(),
            "o": px * 0.995,
            "c": px,
            "h": px * 1.01,
            "l": px * 0.99,
            "v": vol,
        })
        d += timedelta(days=1)
    return rows


class TestPhase0Fixes(unittest.TestCase):
    # ---------- FIX-01 ----------
    def test_fix01_d_bc_timeout_resets_and_secondary_veto_fires(self) -> None:
        rows = _gen_bars(300)
        # Rising trend into BC1 at 200
        for k in range(160, 200):
            rows[k]["h"] = rows[k - 1]["h"] * 1.008
            rows[k]["c"] = rows[k]["h"] * 0.998
            rows[k]["l"] = rows[k]["h"] * 0.985
            rows[k]["o"] = rows[k]["h"] * 0.990
        rows[200]["o"] = rows[199]["c"]
        rows[200]["c"] = rows[199]["c"] * 1.08
        rows[200]["h"] = rows[200]["c"] * 1.01
        rows[200]["l"] = rows[200]["o"] * 0.995
        rows[200]["v"] = 5_000_000.0
        # 20 bars drifting gently UP without a 4% drop -> must reset to D_IDLE at day 13
        for k in range(201, 221):
            rows[k]["o"] = rows[k - 1]["c"] * 1.001
            rows[k]["c"] = rows[k - 1]["c"] * 1.003
            rows[k]["h"] = rows[k]["c"] * 1.004
            rows[k]["l"] = rows[k]["o"] * 0.996
            rows[k]["v"] = 900_000.0
        # Continue rising trend on 221..239 so bar 240 stays near 60-day high (pos_60 >= 0.80)
        for k in range(221, 240):
            rows[k]["o"] = rows[k - 1]["c"] * 1.001
            rows[k]["c"] = rows[k - 1]["c"] * 1.004
            rows[k]["h"] = rows[k]["c"] * 1.005
            rows[k]["l"] = rows[k]["o"] * 0.996
            rows[k]["v"] = 900_000.0
        # Secondary BC -> AR -> RHS at 240..248
        rows[240]["o"] = rows[239]["c"]
        rows[240]["c"] = rows[239]["c"] * 1.08
        rows[240]["h"] = rows[240]["c"] * 1.01
        rows[240]["l"] = rows[240]["o"] * 0.995
        rows[240]["v"] = 6_000_000.0
        bc2_h = rows[240]["h"]
        for k in range(241, 246):
            rows[k]["c"] = bc2_h * 0.92
            rows[k]["o"] = bc2_h * 0.94
            rows[k]["h"] = bc2_h * 0.95
            rows[k]["l"] = bc2_h * 0.90
            rows[k]["v"] = 1_200_000.0
        rows[248]["h"] = bc2_h * 0.98
        rows[248]["c"] = bc2_h * 0.96
        rows[248]["o"] = bc2_h * 0.95
        rows[248]["l"] = bc2_h * 0.94
        rows[248]["v"] = 1_800_000.0

        scan_v6.prep_indicators(rows)
        dv = scan_v6.compute_dist_veto_series(rows)
        self.assertEqual(dv[200][1], 1)  # D_BC
        self.assertEqual(dv[213][1], 0)  # reset to D_IDLE after 12 bars
        self.assertTrue(dv[248][0])      # secondary D_RHS veto fires

    def test_fix01_no_stock_stuck_in_d_bc_over_25_bars(self) -> None:
        stuck = []
        for csv_path in sorted((REPO_ROOT / "data" / "market").glob("*.csv")):
            code = csv_path.stem
            if code == "sh000300":
                continue
            bars = market_data.read_csv_bars(code, drop_intraday=True)
            if len(bars) < 60:
                continue
            scan_v6.prep_indicators(bars)
            dv = scan_v6.compute_dist_veto_series(bars)
            run_len = 0
            for _, st in dv:
                if st == 1:
                    run_len += 1
                    if run_len > 25:  # legitimate <=3-bar bc_t extensions possible; never stuck forever
                        stuck.append((code, run_len))
                        break
                else:
                    run_len = 0
        self.assertEqual(stuck, [], f"Stocks still stuck in D_BC: {stuck[:5]}")

    # ---------- FIX-02 & FIX-16 ----------
    def test_fix02_corruption_detector_and_index_volume_aligned(self) -> None:
        idx_bars = market_data.read_csv_bars("sh000300")
        self.assertFalse(market_data._has_corrupted_history(idx_bars, "sh000300", is_index=True))
        for i in range(1, len(idx_bars)):
            vp, vc = idx_bars[i - 1]["v"], idx_bars[i]["v"]
            if vp > 0 and vc > 0:
                self.assertLess(max(vc / vp, vp / vc), 10.0, f"Index vol jump at {idx_bars[i]['date']}")

        flagged = [
            p.stem
            for p in sorted((REPO_ROOT / "data" / "market").glob("*.csv"))
            if p.stem != "sh000300"
            and market_data._has_corrupted_history(market_data.read_csv_bars(p.stem), p.stem, is_index=False)
        ]
        # The 2026-12-30 daily pipeline auto-healed all 18 previously Sina-truncated CSVs.
        self.assertEqual(flagged, [], f"Expected 0 corrupted CSVs in data/market/, got {len(flagged)}: {flagged}")

        # Verify corruption detector synthetically across all 3 failure modes
        trunc_bars = _gen_bars(240, start_px=10.0)
        self.assertTrue(market_data._has_corrupted_history(trunc_bars, "sh600001", is_index=False))

        cliff_bars = _gen_bars(300, start_px=10.0)
        cliff_bars[280]["c"] = cliff_bars[279]["c"] * 0.70
        self.assertTrue(market_data._has_corrupted_history(cliff_bars, "sh600001", is_index=False))

        idx_seam = _gen_bars(20, start_px=4000.0)
        for b in idx_seam[10:]:
            b["v"] = b["v"] / 100.0
        self.assertTrue(market_data._has_corrupted_history(idx_seam, "sh000300", is_index=True))

    def test_fix16_tencent_index_mult_and_canonical_date_and_no_amount_fallback(self) -> None:
        payload = {
            "data": {
                "sh000300": {
                    "day": [["2026-12-29", "3900", "3912", "3922", "3897", "150183287"]]
                }
            }
        }
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = json.dumps(payload).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            rows = market_data._fetch_tencent_kline("sh000300", count=5, is_index=True)
        self.assertEqual(rows[0][5], 15018328700.0)

        # Outlier future date must not hijack canonical_date
        latest_map = {"sh000300": "2026-12-29", "sh600000": "2026-12-29", "sz000001": "2099-01-01"}
        self.assertEqual(market_data._pick_canonical_date(latest_map, "sh000300"), "2026-12-29")
        latest_no_idx = {"sh600000": "2026-12-29", "sz000001": "2026-12-29", "sz000002": "2099-01-01"}
        self.assertEqual(market_data._pick_canonical_date(latest_no_idx, "sh000300"), "2026-12-29")

        # _fetch_ak_hist_tx must raise when only 'amount' column exists (no volume/vol)
        class _FakeDF:
            columns = ["date", "open", "close", "high", "low", "amount"]
            def __len__(self) -> int:
                return 1

        fake_ak = types.ModuleType("akshare")
        fake_ak.stock_zh_a_hist_tx = lambda **kw: _FakeDF()
        fake_ak.stock_zh_index_daily_tx = lambda **kw: []
        with mock.patch.dict(sys.modules, {"akshare": fake_ak}):
            self.assertEqual(market_data._fetch_ak_hist_tx("sh000300", "20261201", "20261229", is_index=True), [])
            with self.assertRaises(ValueError):
                market_data._fetch_ak_hist_tx("sh600000", "20261201", "20261229", is_index=False)

    # ---------- FIX-07 & FIX-17 ----------
    def test_fix07_and_fix17_paper_trade_day1_idempotent_force_and_selfcheck(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sim = tmp / "paper"
            scans = tmp / "scans"
            plans = sim / "plans"
            snaps = sim / "snapshots"
            sim.mkdir(parents=True)
            scans.mkdir(parents=True)
            plans.mkdir(parents=True)
            snaps.mkdir(parents=True)

            # Build synthetic bars for sh000300 and sh600519
            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=100.0)
            d_prev = bars_idx[-2]["date"]
            d_today = bars_idx[-1]["date"]
            bars_stk[-1]["o"] = 100.0
            bars_stk[-1]["l"] = 99.0
            bars_stk[-1]["h"] = 102.0
            bars_stk[-1]["c"] = 101.0

            (plans / f"{d_prev}.json").write_text(
                json.dumps({
                    "date": d_prev,
                    "orders": [{
                        "code": "sh600519",
                        "type": "limit_buy",
                        "price": 100.0,
                        "stop": 94.0,
                        "amount": 100_000.0,
                        "hold_days": 12,
                        "note": "test-plan-order",
                    }],
                }),
                encoding="utf-8",
            )
            (scans / f"{d_today}.json").write_text(json.dumps({"date": d_today, "signals": []}), encoding="utf-8")
            (plans / f"{d_today}.json").write_text(json.dumps({"date": d_today, "orders": []}), encoding="utf-8")

            def _fake_read(code: str, drop_intraday: bool = True):
                return [dict(b) for b in (bars_idx if code == "sh000300" else bars_stk)]

            def _fake_uni():
                return {"sh600519": {"code": "sh600519", "name": "贵州茅台", "min_lot": 100, "limit_pct": 10}}

            with (
                mock.patch.object(paper_trade, "SIM_DIR", sim),
                mock.patch.object(paper_trade, "ACC_PATH", sim / "account.json"),
                mock.patch.object(paper_trade, "PLANS_DIR", plans),
                mock.patch.object(paper_trade, "SNAP_DIR", snaps),
                mock.patch.object(paper_trade, "TRADES_PATH", sim / "trades.jsonl"),
                mock.patch.object(paper_trade, "NAV_PATH", sim / "nav.csv"),
                mock.patch.object(paper_trade, "SHADOWS_PATH", sim / "shadows.jsonl"),
                mock.patch.object(paper_trade, "STATE_PATH", sim / "latest_state.json"),
                mock.patch.object(paper_trade, "CHECKPOINTS_DIR", sim / "checkpoints"),
                mock.patch.object(paper_trade, "SCANS_DIR", scans),
                mock.patch.object(paper_trade, "read_csv_bars", side_effect=_fake_read),
                mock.patch.object(paper_trade, "universe_map", side_effect=_fake_uni),
                mock.patch.object(selfcheck, "SIM_DIR", sim),
                mock.patch.object(selfcheck, "ACC_PATH", sim / "account.json"),
                mock.patch.object(selfcheck, "NAV_PATH", sim / "nav.csv"),
                mock.patch.object(selfcheck, "TRADES_PATH", sim / "trades.jsonl"),
                mock.patch.object(selfcheck, "PLANS_DIR", plans),
                mock.patch.object(sys, "argv", ["selfcheck.py", "--stage", "post-plan"]),
            ):
                # 1. Day-1 executes order instead of skipping
                st1 = paper_trade.run(target_date=d_today)
                self.assertFalse(st1["idempotent_skip"])
                self.assertEqual(len(st1["executed_today"]), 1)
                self.assertEqual(st1["positions"][0]["days"], 0)

                # 2. Idempotent rerun preserves executed_today & does not duplicate trades.jsonl
                st2 = paper_trade.run(target_date=d_today)
                self.assertTrue(st2["idempotent_skip"])
                self.assertEqual(len(st2["executed_today"]), 1)
                trades_lines = [l for l in (sim / "trades.jsonl").read_text("utf-8").splitlines() if l.strip()]
                self.assertEqual(len(trades_lines), 1)

                # 3. --force rerun rolls back checkpoint & keeps identical ledger + selfcheck == 0
                st3 = paper_trade.run(target_date=d_today, force=True)
                self.assertFalse(st3["idempotent_skip"])
                self.assertEqual(st3["cash"], st1["cash"])
                self.assertEqual(st3["positions"][0]["days"], 0)
                self.assertEqual(len([l for l in (sim / "trades.jsonl").read_text("utf-8").splitlines() if l.strip()]), 1)
                self.assertEqual(selfcheck.main(), 0)

                # 4. Dirty test trade causes selfcheck == 1
                with open(sim / "trades.jsonl", "a", encoding="utf-8") as fp:
                    fp.write(json.dumps({
                        "date": d_today, "code": "sh688981", "side": "buy",
                        "shares": 400, "price": 120.0, "gross": 48000.0, "fee": 14.4,
                        "note": "测试单",
                    }, ensure_ascii=False) + "\n")
                self.assertEqual(selfcheck.main(), 1)

    # ---------- FIX-23 ----------
    def test_fix23_infer_trade_date_and_immutable_archive_guard(self) -> None:
        quotes = {
            "600183": {"trade_time": "20261229"},
            "002415": {"trade_time": "20261229"},
            "300458": {"trade_time": "20261228"},
        }
        self.assertEqual(screen._infer_trade_date(quotes, "2026-12-30"), "2026-12-29")
        self.assertEqual(screen._infer_trade_date({}, "2026-12-30"), "2026-12-30")

        # Verify bottom_model_v2 refuses to overwrite existing archived snapshot (dstr < today_s)
        stubs: dict[str, types.ModuleType] = {}
        for mod_name in ("requests", "pandas", "bs4"):
            if mod_name not in sys.modules:
                try:
                    __import__(mod_name)
                except ImportError:
                    m = types.ModuleType(mod_name)
                    if mod_name == "bs4":
                        m.BeautifulSoup = object
                    stubs[mod_name] = m
        with mock.patch.dict(sys.modules, stubs):
            from src.bottom_model import bottom_model_v2
            with tempfile.TemporaryDirectory() as td:
                ddir = Path(td)
                arch = ddir / "2026-12-28.json"
                arch.write_text('{"sentinel": true}', encoding="utf-8")
                with (
                    mock.patch.object(bottom_model_v2, "DATA_DIR", ddir),
                    mock.patch.object(bottom_model_v2, "fetch_csi300_history", return_value=([{"date": "20261228", "amount": 1.0}], False)),
                    mock.patch.object(bottom_model_v2, "sh_today", return_value=date(2026, 12, 29)),
                ):
                    rc = bottom_model_v2.run(strict_date=False)
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(arch.read_text("utf-8")), {"sentinel": True})

    # ---------- FIX-27 ----------
    def test_fix27_health_pill_detects_liquidity_and_intraday_failures(self) -> None:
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
const p1 = evalCase({ data_health: { market_canonical_date: '2026-12-29', market_total: 337, market_stale_count: 0, market_failed_count: 0, liquidity_health: { us_ok: 31, us_total: 31, cn_ok: 12, cn_total: 13, errors: {} }, wyckoff_intraday_health: { failed_count: 0, target_count: 2 } } });
if (p1.className !== 'pill pill-warn' || !p1.textContent.includes('流动性缺1')) {
  throw new Error('Case 1 failed: ' + JSON.stringify(p1));
}
const p2 = evalCase({ data_health: { market_canonical_date: '2026-12-29', market_total: 337, market_stale_count: 0, market_failed_count: 0, liquidity_health: { us_ok: 0, us_total: 31, cn_ok: 0, cn_total: 13, errors: {} }, wyckoff_intraday_health: { failed_count: 10, target_count: 10 } } });
if (p2.className !== 'pill pill-err' || !p2.textContent.includes('严重故障') || !p2.textContent.includes('分钟体检失败10')) {
  throw new Error('Case 2 failed: ' + JSON.stringify(p2));
}
const p3 = evalCase({ data_health: { market_canonical_date: '2026-12-29', market_total: 337, market_stale_count: 0, market_failed_count: 0, liquidity_health: { us_ok: 31, us_total: 31, cn_ok: 13, cn_total: 13, errors: {} }, wyckoff_intraday_health: { failed_count: 0, target_count: 2 } } });
if (p3.className !== 'pill pill-ok') {
  throw new Error('Case 3 failed: ' + JSON.stringify(p3));
}
console.log('NODE_FIX27_OK');
"""
        proc = subprocess.run(["node", "-e", js_probe], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
        self.assertIn("NODE_FIX27_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)

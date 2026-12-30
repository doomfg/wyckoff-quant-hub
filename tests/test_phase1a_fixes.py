#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 1A fixes (FIX-03/04/05/06/10/15/19/26)."""
from __future__ import annotations

import json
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

from src.common import json_utils, market_data
from src.wyckoff import paper_trade, scan_v6, selfcheck


def _gen_bars(n: int = 80, start_px: float = 100.0, vol: float = 1_000_000.0) -> list[dict]:
    rows = []
    d = date(2025, 1, 2)
    px = start_px
    for i in range(n):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        px = px * (1.0 + (0.001 if i % 2 else -0.0005))
        rows.append({
            "date": d.isoformat(),
            "o": round(px, 4),
            "c": round(px, 4),
            "h": round(px * 1.005, 4),
            "l": round(px * 0.995, 4),
            "v": vol,
        })
        d += timedelta(days=1)
    return rows


def _paper_patches(sim: Path, scans: Path, plans: Path, snaps: Path, fake_read, fake_uni):
    return [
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
        mock.patch.object(paper_trade, "read_csv_bars", side_effect=fake_read),
        mock.patch.object(paper_trade, "universe_map", side_effect=fake_uni),
        mock.patch.object(paper_trade, "load_status", return_value={}),
        mock.patch.object(selfcheck, "SIM_DIR", sim),
        mock.patch.object(selfcheck, "ACC_PATH", sim / "account.json"),
        mock.patch.object(selfcheck, "NAV_PATH", sim / "nav.csv"),
        mock.patch.object(selfcheck, "TRADES_PATH", sim / "trades.jsonl"),
        mock.patch.object(selfcheck, "PLANS_DIR", plans),
        mock.patch.object(selfcheck, "load_status", return_value={}),
    ]


class TestPhase1AFixes(unittest.TestCase):
    # ---------- FIX-03 ----------
    def test_fix03_split_and_div_keep_nav_invariant_and_no_false_stop(self) -> None:
        old = [{"date": "2025-04-22", "o": 20.0, "c": 20.0, "h": 20.2, "l": 19.8, "v": 1e6}]
        new_split = [("2025-04-22", 10.0, 10.0, 10.1, 9.9, 1e6)]
        adj = market_data._compute_qfq_ratio(old, new_split)
        self.assertIsNotNone(adj)
        self.assertAlmostEqual(adj[1], 0.5, places=6)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sim, scans = tmp / "paper", tmp / "scans"
            plans, snaps = sim / "plans", sim / "snapshots"
            for d in (sim, scans, plans, snaps):
                d.mkdir(parents=True)

            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=20.0)
            d1, d2 = bars_idx[-2]["date"], bars_idx[-1]["date"]
            # Day 1 close = 20.0 (unadjusted pre-split)
            bars_stk[-2].update(o=20.0, c=20.0, h=20.1, l=19.9)
            # Day 2 flat ex-split price = 10.0
            bars_stk[-1].update(o=10.0, c=10.0, h=10.05, l=9.95)

            acc = {
                "cash": 800_000.0,
                "nav": 1_000_000.0,
                "init_date": d1,
                "last_date": d1,
                "positions": {
                    "sh600036": {
                        "name": "招商银行", "limit_pct": 10, "min_lot": 100,
                        "shares": 10_000, "cost": 20.0, "entry_fee": 60.0,
                        "entry_date": d1, "days": 1, "stop": 19.0, "init_stop": 19.0,
                        "protected_1r": False, "qfq_factor": 1.0, "applied_adj": [],
                        "highest": 20.1, "hold": 12, "pool_tag": "HS300",
                    }
                },
            }
            (sim / "account.json").write_text(json.dumps(acc), encoding="utf-8")
            (sim / "trades.jsonl").write_text(
                json.dumps({
                    "date": d1, "code": "sh600036", "side": "buy",
                    "shares": 10_000, "price": 20.0, "gross": 200_000.0, "fee": 0.0,
                }) + "\n",
                encoding="utf-8",
            )
            (sim / "nav.csv").write_text(f"date,nav,cash,mv\n{d1},1000000.0,800000.0,200000.0\n", encoding="utf-8")
            (scans / f"{d2}.json").write_text(json.dumps({"date": d2, "signals": []}), encoding="utf-8")
            (plans / f"{d2}.json").write_text(json.dumps({"date": d2, "orders": []}), encoding="utf-8")

            adj_map = {"sh600036": [{"code": "sh600036", "ref_date": d1, "ratio": 0.5, "ex_date": d2}]}
            fake_read = lambda code, drop_intraday=True: [dict(b) for b in (bars_idx if code == "sh000300" else bars_stk)]
            fake_uni = lambda: {"sh600036": {"code": "sh600036", "name": "招商银行", "min_lot": 100, "limit_pct": 10}}

            patches = _paper_patches(sim, scans, plans, snaps, fake_read, fake_uni) + [
                mock.patch.object(paper_trade, "load_qfq_adjustments", return_value=adj_map),
                mock.patch.object(sys, "argv", ["selfcheck.py", "--stage", "post-plan"]),
            ]
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                st = paper_trade.run(target_date=d2)
                self.assertEqual(len(st["positions"]), 1)
                self.assertEqual(len(st["executed_today"]), 0)  # NO false stop-loss
                self.assertLess(abs(st["nav"] - 1_000_000.0) / 1_000_000.0, 1e-4)
                self.assertEqual(selfcheck.main(), 0)

    # ---------- FIX-04 ----------
    def test_fix04_gap_down_below_stop_rejects_limit_buy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sim, scans = tmp / "paper", tmp / "scans"
            plans, snaps = sim / "plans", sim / "snapshots"
            for d in (sim, scans, plans, snaps):
                d.mkdir(parents=True)

            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=24.0)
            d_prev, d_today = bars_idx[-2]["date"], bars_idx[-1]["date"]
            # Gap down through stop=22.15
            bars_stk[-1].update(o=21.90, h=22.30, l=21.85, c=21.88)

            (plans / f"{d_prev}.json").write_text(
                json.dumps({
                    "plan_id": f"plan-{d_prev}", "date": d_prev, "for_date": "next_trading_day",
                    "orders": [{"code": "sz000938", "type": "limit_buy", "price": 24.38, "stop": 22.15, "amount": 100_000.0, "hold_days": 12}],
                }),
                encoding="utf-8",
            )
            (scans / f"{d_today}.json").write_text(json.dumps({"date": d_today, "signals": []}), encoding="utf-8")
            (plans / f"{d_today}.json").write_text(json.dumps({"date": d_today, "orders": []}), encoding="utf-8")

            fake_read = lambda code, drop_intraday=True: [dict(b) for b in (bars_idx if code == "sh000300" else bars_stk)]
            fake_uni = lambda: {"sz000938": {"code": "sz000938", "name": "紫光股份", "min_lot": 100, "limit_pct": 10}}

            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in _paper_patches(sim, scans, plans, snaps, fake_read, fake_uni) + [
                    mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                    mock.patch.object(sys, "argv", ["selfcheck.py", "--stage", "post-plan"]),
                ]:
                    stack.enter_context(p)
                st = paper_trade.run(target_date=d_today)
                self.assertEqual(len(st["executed_today"]), 0)
                self.assertEqual(st["cash"], 1_000_000.0)
                self.assertEqual(selfcheck.main(), 0)

    # ---------- FIX-05 ----------
    def test_fix05_health_gate_and_paper_trade_abort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            acc_p = tmp / "account.json"
            plans_d = tmp / "plans"
            plans_d.mkdir()
            acc_p.write_text(json.dumps({"positions": {"sh600036": {"shares": 100}}}), encoding="utf-8")

            st_bad = {
                "total_count": 337,
                "failed_count": 2,
                "failed_codes": {"sh000300": "timeout", "sh600036": "timeout"},
            }
            reasons = market_data._check_update_health(st_bad, acc_path=acc_p, plans_dir=plans_d)
            self.assertGreaterEqual(len(reasons), 2)

            st_many = {
                "total_count": 337,
                "failed_count": 20,
                "failed_codes": {f"sz0000{i:02d}": "err" for i in range(20)},
            }
            self.assertTrue(any("exceeds threshold" in r for r in market_data._check_update_health(st_many, acc_p, plans_d)))

            # paper_trade must abort without advancing last_date if held code is in failed_codes
            sim, scans, snaps = tmp / "paper", tmp / "scans", tmp / "paper" / "snapshots"
            sim.mkdir(); scans.mkdir(); snaps.mkdir()
            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=20.0)
            d1, d2 = bars_idx[-2]["date"], bars_idx[-1]["date"]
            (sim / "account.json").write_text(
                json.dumps({
                    "cash": 900_000.0, "nav": 1_000_000.0, "init_date": d1, "last_date": d1,
                    "positions": {"sh600036": {"name": "招商银行", "shares": 5000, "cost": 20.0, "entry_date": d1, "days": 1, "stop": 19.0, "init_stop": 19.0, "hold": 12}},
                }),
                encoding="utf-8",
            )
            fake_read = lambda code, drop_intraday=True: [dict(b) for b in (bars_idx if code == "sh000300" else bars_stk)]
            fake_uni = lambda: {"sh600036": {"code": "sh600036", "name": "招商银行", "min_lot": 100, "limit_pct": 10}}
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in _paper_patches(sim, scans, plans_d, snaps, fake_read, fake_uni) + [
                    mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                ]:
                    stack.enter_context(p)
                stack.enter_context(mock.patch.object(paper_trade, "load_status", return_value={
                    "canonical_latest_date": d2, "shanghai_today": d2, "failed_codes": {"sh600036": "network"},
                }))
                with self.assertRaises(RuntimeError):
                    paper_trade.run(target_date=d2)
            saved = json.loads((sim / "account.json").read_text("utf-8"))
            self.assertEqual(saved["last_date"], d1)

    # ---------- FIX-06 ----------
    def test_fix06_catchup_missed_day_and_no_stale_plan_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sim, scans = tmp / "paper", tmp / "scans"
            plans, snaps = sim / "plans", sim / "snapshots"
            for d in (sim, scans, plans, snaps):
                d.mkdir(parents=True)

            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=20.0)
            bars_new = _gen_bars(80, start_px=25.0)
            d_t2, d_t1, d_t = bars_idx[-3]["date"], bars_idx[-2]["date"], bars_idx[-1]["date"]
            # Held sh600036 triggers stop=19.0 on T-1 and rebounds on T
            bars_stk[-2].update(o=18.8, h=19.2, l=18.5, c=18.9)
            bars_stk[-1].update(o=20.5, h=21.0, l=20.3, c=20.8)

            (sim / "account.json").write_text(
                json.dumps({
                    "cash": 800_000.0, "nav": 1_000_000.0, "init_date": d_t2, "last_date": d_t2,
                    "positions": {"sh600036": {"name": "招商银行", "limit_pct": 10, "min_lot": 100, "shares": 10_000, "cost": 20.0, "entry_fee": 60.0, "entry_date": d_t2, "days": 1, "stop": 19.0, "init_stop": 19.0, "hold": 12}},
                }),
                encoding="utf-8",
            )
            # Stale plan from T-2 exists; T-1 plan is missing!
            (plans / f"{d_t2}.json").write_text(
                json.dumps({"plan_id": f"plan-{d_t2}", "date": d_t2, "orders": [{"code": "sz000938", "type": "limit_buy", "price": 30.0, "stop": 22.0, "amount": 100_000.0, "hold_days": 12}]}),
                encoding="utf-8",
            )
            (scans / f"{d_t1}.json").write_text(json.dumps({"date": d_t1, "signals": []}), encoding="utf-8")
            (scans / f"{d_t}.json").write_text(json.dumps({"date": d_t, "signals": []}), encoding="utf-8")

            def _fake_read(code: str, drop_intraday: bool = True):
                if code == "sh000300":
                    return [dict(b) for b in bars_idx]
                return [dict(b) for b in (bars_stk if code == "sh600036" else bars_new)]

            fake_uni = lambda: {
                "sh600036": {"code": "sh600036", "name": "招商银行", "min_lot": 100, "limit_pct": 10},
                "sz000938": {"code": "sz000938", "name": "紫光股份", "min_lot": 100, "limit_pct": 10},
            }
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in _paper_patches(sim, scans, plans, snaps, _fake_read, fake_uni) + [
                    mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                ]:
                    stack.enter_context(p)
                st = paper_trade.run(target_date=d_t)
                # T-1 catch-up stops out sh600036; stale T-2 plan is NEVER replayed on T
                self.assertNotIn("sh600036", {p["code"] for p in st["positions"]})
                self.assertEqual(st["executed_today"], [])
                nav_text = (sim / "nav.csv").read_text("utf-8")
                self.assertIn(d_t1, nav_text)
                self.assertIn(d_t, nav_text)
                trades = [json.loads(l) for l in (sim / "trades.jsonl").read_text("utf-8").splitlines() if l.strip()]
                self.assertTrue(all(t["date"] == d_t1 for t in trades), f"Unexpected trade dates: {trades}")
                self.assertIn("sh600036", [t["code"] for t in trades])

    # ---------- FIX-10 ----------
    def test_fix10_intraday_entry_no_1r_lookahead_and_rs60_double_missing(self) -> None:
        # RS_60 double-missing -> False
        bars = _gen_bars(30, start_px=10.0)
        scan_v6.prep_indicators(bars)
        _, _, ok = scan_v6.compute_rs_60(bars, 20, {})
        self.assertFalse(ok)

        # Intraday entry (o > limit price): morning high=11.00 must NOT arm 1R on Day 2
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sim, scans = tmp / "paper", tmp / "scans"
            plans, snaps = sim / "plans", sim / "snapshots"
            for d in (sim, scans, plans, snaps):
                d.mkdir(parents=True)
            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=10.0)
            d_prev, d1, d2 = bars_idx[-3]["date"], bars_idx[-2]["date"], bars_idx[-1]["date"]
            bars_stk[-2].update(o=10.80, h=11.00, l=10.00, c=10.06)
            bars_stk[-1].update(o=10.05, h=10.10, l=9.98, c=10.02)
            (plans / f"{d_prev}.json").write_text(
                json.dumps({"plan_id": f"plan-{d_prev}", "date": d_prev, "orders": [{"code": "sh600000", "type": "limit_buy", "price": 10.05, "stop": 9.50, "amount": 50_000.0, "hold_days": 12}]}),
                encoding="utf-8",
            )
            (scans / f"{d1}.json").write_text(json.dumps({"date": d1, "signals": []}), encoding="utf-8")
            (scans / f"{d2}.json").write_text(json.dumps({"date": d2, "signals": []}), encoding="utf-8")
            fake_read = lambda code, drop_intraday=True: [dict(b) for b in (bars_idx if code == "sh000300" else bars_stk)]
            fake_uni = lambda: {"sh600000": {"code": "sh600000", "name": "浦发银行", "min_lot": 100, "limit_pct": 10}}
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in _paper_patches(sim, scans, plans, snaps, fake_read, fake_uni) + [
                    mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                ]:
                    stack.enter_context(p)
                st1 = paper_trade.run(target_date=d1)
                self.assertEqual(len(st1["positions"]), 1)
                st2 = paper_trade.run(target_date=d2)
                self.assertFalse(st2["positions"][0]["protected_1r"])

    # ---------- FIX-15 ----------
    def test_fix15_removed_stock_stop_loss_and_null_stop_in_selfcheck(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sim, scans = tmp / "paper", tmp / "scans"
            plans, snaps = sim / "plans", sim / "snapshots"
            for d in (sim, scans, plans, snaps):
                d.mkdir(parents=True)
            bars_idx = _gen_bars(80, start_px=4000.0)
            bars_stk = _gen_bars(80, start_px=20.0)
            d1, d2 = bars_idx[-2]["date"], bars_idx[-1]["date"]
            bars_stk[-1].update(o=18.5, h=19.0, l=18.2, c=18.4)
            (sim / "account.json").write_text(
                json.dumps({
                    "cash": 900_000.0, "nav": 1_000_000.0, "init_date": d1, "last_date": d1,
                    "positions": {"sh600999": {"name": "旧成分股", "limit_pct": 10, "min_lot": 100, "shares": 5000, "cost": 20.0, "entry_fee": 30.0, "entry_date": d1, "days": 1, "stop": 19.0, "init_stop": 19.0, "hold": 12}},
                }),
                encoding="utf-8",
            )
            (scans / f"{d2}.json").write_text(json.dumps({"date": d2, "signals": []}), encoding="utf-8")
            (plans / f"{d2}.json").write_text(json.dumps({"date": d2, "orders": [{"code": "sh600000", "type": "limit_buy", "price": 10.0, "stop": None, "hold_days": 12}]}), encoding="utf-8")
            fake_read = lambda code, drop_intraday=True: [dict(b) for b in (bars_idx if code == "sh000300" else bars_stk)]
            fake_uni = lambda: {}  # rotated out of universe!
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in _paper_patches(sim, scans, plans, snaps, fake_read, fake_uni) + [
                    mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                    mock.patch.object(sys, "argv", ["selfcheck.py", "--stage", "post-plan"]),
                ]:
                    stack.enter_context(p)
                st = paper_trade.run(target_date=d2)
                self.assertEqual(len(st["positions"]), 0)  # no KeyError, stop executed!
                rc = selfcheck.main()
                self.assertEqual(rc, 1)  # handles stop: null cleanly without TypeError

    # ---------- FIX-19 ----------
    def test_fix19_safe_float_and_dump_json_no_nan(self) -> None:
        self.assertIsNone(json_utils.safe_float(float("nan")))
        self.assertIsNone(json_utils.safe_float(float("inf")))
        self.assertIsNone(json_utils.safe_float(""))
        self.assertEqual(json_utils.safe_float("3.14"), 3.14)
        import io
        buf = io.StringIO()
        json_utils.dump_json({"a": float("nan"), "b": [1.0, float("-inf")]}, buf)
        parsed = json.loads(buf.getvalue(), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        self.assertEqual(parsed, {"a": None, "b": [1.0, None]})

    # ---------- FIX-26 ----------
    def test_fix26_backward_date_non_trading_day_and_latest_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            lp = tmp / "latest.json"
            lp.write_text(json.dumps({"date": "2026-12-29"}), encoding="utf-8")
            self.assertFalse(json_utils.should_update_latest(lp, "2026-12-20", "2026-12-20"))
            self.assertTrue(json_utils.should_update_latest(lp, "2026-12-29", "2026-12-29"))
            self.assertTrue(json_utils.should_update_latest(lp, "2026-12-20", None))

            # scan_v6 rejects non-trading holiday date
            with self.assertRaises(ValueError):
                scan_v6.scan(target_date="2026-10-01")

            # paper_trade rejects backward target_date < account.last_date
            sim, scans = tmp / "paper", tmp / "scans"
            plans, snaps = sim / "plans", sim / "snapshots"
            for d in (sim, scans, plans, snaps):
                d.mkdir(parents=True)
            bars_idx = _gen_bars(80, start_px=4000.0)
            d_old, d_new = bars_idx[-3]["date"], bars_idx[-1]["date"]
            (sim / "account.json").write_text(json.dumps({"cash": 1_000_000.0, "nav": 1_000_000.0, "init_date": d_old, "last_date": d_new, "positions": {}}), encoding="utf-8")
            fake_read = lambda code, drop_intraday=True: [dict(b) for b in bars_idx]
            from contextlib import ExitStack
            with ExitStack() as stack:
                for p in _paper_patches(sim, scans, plans, snaps, fake_read, lambda: {}) + [
                    mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
                ]:
                    stack.enter_context(p)
                with self.assertRaises(ValueError):
                    paper_trade.run(target_date=d_old, force=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)

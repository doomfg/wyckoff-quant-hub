#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Production unit tests for Wyckoff v6 (scan_v6, plan_gen, paper_trade, selfcheck)."""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src.common.market_data import load_universe, universe_map
from src.wyckoff import paper_trade, plan_gen, scan_v6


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


def test_universe_336_and_sz302() -> None:
    u = load_universe()
    assert u["count"] == 336, f"Expected 336, got {u['count']}"
    assert u["hs300_count"] == 300
    assert u["pool45_count"] == 45
    um = universe_map()
    assert um["sz302132"]["board"] == "创业板"
    assert um["sz302132"]["limit_pct"] == 20
    assert um["sh688981"]["min_lot"] == 200
    assert sum(1 for s in u["stocks"] if s["pool_tag"] == "HS300+Pool45") == 9


def test_adaptive_12_bounds_and_dist_veto() -> None:
    rows = _gen_bars(280)
    # Inject a distribution sequence near end: high pos60, climax bar, AR drop, low-vol ST
    for k in range(200, 240):
        rows[k]["h"] = rows[k - 1]["h"] * 1.008
        rows[k]["c"] = rows[k]["h"] * 0.998
        rows[k]["l"] = rows[k]["h"] * 0.985
        rows[k]["o"] = rows[k]["h"] * 0.990
    # BC climax at 240
    rows[240]["o"] = rows[239]["c"]
    rows[240]["c"] = rows[239]["c"] * 1.08
    rows[240]["h"] = rows[240]["c"] * 1.01
    rows[240]["l"] = rows[240]["o"] * 0.995
    rows[240]["v"] = 5_000_000.0
    bc_h = rows[240]["h"]
    # AR drop at 243..245
    for k in range(241, 246):
        rows[k]["c"] = bc_h * 0.92
        rows[k]["o"] = bc_h * 0.94
        rows[k]["h"] = bc_h * 0.95
        rows[k]["l"] = bc_h * 0.90
        rows[k]["v"] = 1_200_000.0
    # ST at 248 (retest high with v < bc_vol -> D_RHS)
    rows[248]["h"] = bc_h * 0.98
    rows[248]["c"] = bc_h * 0.96
    rows[248]["o"] = bc_h * 0.95
    rows[248]["l"] = bc_h * 0.94
    rows[248]["v"] = 1_800_000.0

    scan_v6.prep_indicators(rows)
    for r in rows:
        assert 5 <= r["hold_days"] <= 25, f"hold_days out of bounds: {r['hold_days']}"
    dv = scan_v6.compute_dist_veto_series(rows)
    assert dv[248][0] is True, f"Expected D_RHS veto at 248, got {dv[248]}"


def test_rs_60_and_breadth_4line() -> None:
    rows = _gen_bars(100, start_px=10.0)
    scan_v6.prep_indicators(rows)
    # Create benchmark falling -1% on half days while stock rises +0.2%
    b_ret = {rows[i]["date"]: (-0.01 if i % 2 == 0 else 0.001) for i in range(1, len(rows))}
    rs_dn, _rs_up, ok = scan_v6.compute_rs_60(rows, 99, b_ret)
    assert rs_dn is not None and rs_dn > 0 and ok is True

    # Test 4-line breadth exclusion & non-downgrade
    dates = [r["date"] for r in rows]
    br = scan_v6.compute_breadth_4line({"sh600000": rows}, dates, dates[-1])
    assert br["sample_size"] == 1
    assert br["pos1"] + br["pos3"] <= 1  # (1,3) mutually exclusive
    assert br["pos2"] + br["pos4"] <= 1  # (2,4) mutually exclusive


def test_plan_gen_soft_scaling_and_adaptive_hold() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        scans = tmp / "scans"
        paper = tmp / "paper"
        scans.mkdir()
        paper.mkdir()
        (paper / "account.json").write_text(
            json.dumps({"cash": 1_000_000.0, "nav": 1_000_000.0, "positions": {}}),
            encoding="utf-8",
        )
        scan_payload = {
            "version": "v6",
            "date": "2026-12-29",
            "universe_size": 336,
            "scanned_count": 336,
            "vetoed_count": 2,
            "golden_pits_count": 1,
            "regime_slot_scale": 0.5,
            "benchmark": {"regime_slot_scale": 0.5},
            "signals": [
                {
                    "code": "sh688981", "name": "中芯国际", "pool_tag": "HS300+Pool45",
                    "signal": "B1三高确认", "close": 100.0, "low_3d": 95.0, "atr": 4.0,
                    "struct_stop": 94.0, "vr": 2.2, "score": 2.5, "hold_days": 9,
                },
                {
                    "code": "sh600519", "name": "贵州茅台", "pool_tag": "HS300",
                    "signal": "A起涨点", "close": 1500.0, "low_3d": 1460.0, "atr": 30.0,
                    "struct_stop": 1452.5, "vr": 1.8, "score": 1.9, "hold_days": 16,
                },
            ],
        }
        (scans / "latest.json").write_text(json.dumps(scan_payload), encoding="utf-8")

        orig_scans, orig_acc, orig_plans = plan_gen.SCANS_DIR, plan_gen.ACC_PATH, plan_gen.PLANS_DIR
        try:
            plan_gen.SCANS_DIR = scans
            plan_gen.ACC_PATH = paper / "account.json"
            plan_gen.PLANS_DIR = paper / "plans"
            plan = plan_gen.run()
        finally:
            plan_gen.SCANS_DIR, plan_gen.ACC_PATH, plan_gen.PLANS_DIR = orig_scans, orig_acc, orig_plans

        # At 0.5x scale, base slot = 1_000_000 * 0.20 * 0.5 = 100,000
        # sh688981 min_lot=200 * 100.5 = 20,100 -> allowed!
        # sh600519 min_lot=100 * 1507.5 = 150,750 > 100,000 -> skipped!
        assert len(plan["orders"]) == 1
        o = plan["orders"][0]
        assert o["code"] == "sh688981"
        assert abs(o["amount"] - 100_000.0) < 1.0
        assert o["hold_days"] == 9
        assert o["stop"] < o["price"]


def test_paper_trade_breakeven_1r_and_fees() -> None:
    assert abs(paper_trade.calc_buy_fee(100_000, "2026-12-29") - 31.0) < 1e-6
    assert abs(paper_trade.calc_sell_fee(100_000, "2023-08-25") - 131.0) < 1e-6
    assert abs(paper_trade.calc_sell_fee(100_000, "2023-08-28") - 81.0) < 1e-6
    assert abs(paper_trade.calc_buy_fee(1_000, "2026-12-29") - 5.01) < 1e-6
    assert paper_trade.MAX_POSITIONS == 5
    assert paper_trade.BREAKEVEN_BUF == 1.004

    # Exercise paper_trade.run() end-to-end: buy -> rally >= 1R arms breakeven -> pullback triggers 1R stop
    import tempfile
    from datetime import date, timedelta
    from unittest import mock

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sim = root / "paper"
        plans = sim / "plans"
        snaps = sim / "snapshots"
        scans = root / "scans"
        ckpts = sim / "checkpoints"
        plans.mkdir(parents=True)
        snaps.mkdir(parents=True)
        scans.mkdir(parents=True)
        ckpts.mkdir(parents=True)

        dates: list[str] = []
        d = date(2026, 1, 5)
        while len(dates) < 28:
            if d.weekday() < 5:
                dates.append(d.isoformat())
            d += timedelta(days=1)

        bench_rows = [{"date": dt, "o": 4000.0, "c": 4000.0, "h": 4010.0, "l": 3990.0, "v": 1e8} for dt in dates]
        stk_rows = [{"date": dt, "o": 10.0, "c": 10.0, "h": 10.1, "l": 9.9, "v": 1e7} for dt in dates]
        d_plan, d_buy, d_rally, d_stop = dates[-4], dates[-3], dates[-2], dates[-1]
        # d_buy: fill at open 10.00 (limit 10.05, stop 9.50 -> R = 0.50)
        stk_rows[-3] = {"date": d_buy, "o": 10.0, "c": 10.05, "h": 10.1, "l": 9.95, "v": 1e7}
        # d_rally: high 10.60 >= 10.00 + 0.50 -> arms 1R breakeven at ~10.04
        stk_rows[-2] = {"date": d_rally, "o": 10.1, "c": 10.45, "h": 10.6, "l": 10.05, "v": 1e7}
        # d_stop: pulls back below breakeven stop -> exits with 1R protection label
        stk_rows[-1] = {"date": d_stop, "o": 10.3, "c": 9.95, "h": 10.35, "l": 9.90, "v": 1e7}

        (plans / f"{d_plan}.json").write_text(json.dumps({
            "version": "v6", "plan_id": f"plan-{d_plan}", "date": d_plan, "for_date": d_buy,
            "orders": [{"code": "sh600000", "name": "浦发银行", "type": "limit_buy", "price": 10.05,
                        "amount": 100_000.0, "stop": 9.50, "hold_days": 12}],
        }), encoding="utf-8")
        (sim / "account.json").write_text(json.dumps({
            "cash": 1_000_000.0, "positions": {}, "init_date": d_plan, "last_date": d_plan, "nav": 1_000_000.0,
        }), encoding="utf-8")

        uni = {"sh600000": {"code": "sh600000", "name": "浦发银行", "limit_pct": 10, "min_lot": 100, "pool_tag": "HS300"}}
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
            mock.patch.object(paper_trade, "STOP_SLIPPAGE_BPS", 0.0),
            mock.patch.object(paper_trade, "universe_map", return_value=uni),
            mock.patch.object(paper_trade, "benchmark_code", return_value="sh000300"),
            mock.patch.object(paper_trade, "load_status", return_value={}),
            mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
            mock.patch.object(paper_trade, "read_csv_bars", side_effect=lambda c, drop_intraday=True: [dict(r) for r in (bench_rows if c == "sh000300" else stk_rows)]),
        ):
            st_buy = paper_trade.run(target_date=d_buy)
            assert st_buy["position_count"] == 1
            assert st_buy["executed_today"][0]["fee"] > 0
            st_rally = paper_trade.run(target_date=d_rally)
            assert st_rally["positions"][0]["protected_1r"] is True
            st_stop = paper_trade.run(target_date=d_stop)
            assert st_stop["position_count"] == 0
            assert "1R保本" in st_stop["executed_today"][0]["note"]
            assert st_stop["executed_today"][0]["pnl"] >= 0.0


def main() -> int:
    tests = [
        test_universe_336_and_sz302,
        test_adaptive_12_bounds_and_dist_veto,
        test_rs_60_and_breadth_4line,
        test_plan_gen_soft_scaling_and_adaptive_hold,
        test_paper_trade_breakeven_1r_and_fees,
    ]
    for fn in tests:
        fn()
        print(f"  [PASS] {fn.__name__}")
    print(f"[ALL PASS] {len(tests)}/{len(tests)} Wyckoff v6 production unit tests passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

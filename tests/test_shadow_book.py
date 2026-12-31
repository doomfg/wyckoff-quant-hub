#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline tests for V62-ENG-03 P1 shadow_book (dual tracks, attribution, idempotence)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import market_data
from src.wyckoff import paper_trade, plan_gen, shadow_book


def _weekdays(n: int, start: date = date(2026, 6, 1)) -> list[str]:
    out: list[str] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _flat_bars(dates: list[str], px: float = 10.0, vol: float = 1_000_000.0) -> list[dict]:
    return [{"date": d, "o": px, "c": px, "h": round(px * 1.01, 4), "l": round(px * 0.99, 4), "v": vol} for d in dates]


def _bar(d: str, o: float, c: float, h: float, l: float, vol: float = 1_000_000.0) -> dict:
    return {"date": d, "o": o, "c": c, "h": h, "l": l, "v": vol}


def _write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["date,open,close,high,low,volume"]
    for r in rows:
        lines.append(f"{r['date']},{r['o']},{r['c']},{r['h']},{r['l']},{r['v']}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _uni(*codes: str) -> dict[str, dict]:
    out = {}
    for c in codes:
        out[c] = {
            "code": c, "name": f"测试{c[-4:]}", "min_lot": 200 if c.startswith("sh688") else 100,
            "limit_pct": 10, "sector": "银行" if c in ("sh600000", "sh600036", "sh601398") else "电子",
            "pool_tag": "HS300",
        }
    return out


def _signal(code: str, close: float = 10.0, hold_days: int = 5, score: float = 2.0, **extra) -> dict:
    sig = {
        "code": code, "name": f"测试{code[-4:]}", "pool_tag": "HS300", "signal": "A起涨点",
        "close": close, "low_3d": round(close * 0.95, 2), "atr": round(close * 0.03, 4),
        "struct_stop": round(close * 0.94, 2), "hold_days": hold_days, "score": score,
        "ma60": round(close * 0.98, 2), "rs_down_60_pct": 0.5, "rs_up_60_pct": 0.5, "rv20_pct": 25.0,
    }
    sig.update(extra)
    return sig


def _scan(dt: str, passed: list[dict] | None = None, vetoed: list[dict] | None = None, above_ma60: bool = False) -> dict:
    return {
        "version": "v6", "date": dt, "signals": passed or [], "vetoed_signals": vetoed or [],
        "benchmark": {"regime_label": "空头背景·MA60下方（0.5x降半仓）" if not above_ma60 else "多头背景",
                      "above_ma60": above_ma60, "regime_slot_scale": 0.5 if not above_ma60 else 1.0},
        "regime_slot_scale": 0.5 if not above_ma60 else 1.0,
    }


class _ShadowEnv:
    def __init__(
        self,
        dates: list[str],
        bars_by_code: dict[str, list[dict]],
        scans: dict[str, dict],
        *,
        main_plans: dict[str, dict] | None = None,
        main_ckpts: dict[str, dict] | None = None,
        main_trades: list[dict] | None = None,
        intraday: dict[str, dict] | None = None,
        universe: dict[str, dict] | None = None,
        main_account: dict | None = None,
    ):
        self.dates = dates
        self.bars_by_code = bars_by_code
        self.scans = scans
        self.main_plans = main_plans or {}
        self.main_ckpts = main_ckpts or {}
        self.main_trades = main_trades or []
        self.intraday = intraday or {}
        self.universe = universe or _uni("sh600000", "sh600036", "sh601398", "sz000001")
        self.main_account = main_account
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def __enter__(self) -> "_ShadowEnv":
        tmp = self.tmp
        self.sim = tmp / "paper_shadow"
        self.scans_dir = tmp / "scans"
        self.intraday_dir = tmp / "intraday_audit"
        self.main_dir = tmp / "paper"
        self.main_plans_dir = self.main_dir / "plans"
        self.main_ckpt_dir = self.main_dir / "checkpoints"
        self.main_trades_path = self.main_dir / "trades.jsonl"
        self.bars_dir = tmp / "market"
        for p in (self.sim, self.scans_dir, self.intraday_dir, self.main_plans_dir, self.main_ckpt_dir, self.bars_dir, self.main_dir / "snapshots"):
            p.mkdir(parents=True, exist_ok=True)
        for code, rows in self.bars_by_code.items():
            _write_csv(self.bars_dir / f"{code}.csv", rows)
        for name, obj in self.scans.items():
            (self.scans_dir / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        for name, obj in self.main_plans.items():
            (self.main_plans_dir / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        for name, obj in self.main_ckpts.items():
            (self.main_ckpt_dir / f"{name}.pre.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        if self.main_trades:
            self.main_trades_path.write_text(
                "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in self.main_trades), encoding="utf-8"
            )
        for name, obj in self.intraday.items():
            (self.intraday_dir / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        if self.main_account is not None:
            (self.main_dir / "account.json").write_text(json.dumps(self.main_account, ensure_ascii=False), encoding="utf-8")
        self._patches = [
            mock.patch.object(shadow_book, "SIM_DIR", self.sim),
            mock.patch.object(shadow_book, "OPEN_PATH", self.sim / "open_positions.json"),
            mock.patch.object(shadow_book, "CLOSED_PATH", self.sim / "closed_trades.jsonl"),
            mock.patch.object(shadow_book, "SUMMARY_PATH", self.sim / "summary.json"),
            mock.patch.object(shadow_book, "CHECKPOINTS_DIR", self.sim / "checkpoints"),
            mock.patch.object(shadow_book, "SCANS_DIR", self.scans_dir),
            mock.patch.object(shadow_book, "INTRADAY_DIR", self.intraday_dir),
            mock.patch.object(shadow_book, "MAIN_DIR", self.main_dir),
            mock.patch.object(shadow_book, "MAIN_PLANS_DIR", self.main_plans_dir),
            mock.patch.object(shadow_book, "MAIN_CKPT_DIR", self.main_ckpt_dir),
            mock.patch.object(shadow_book, "MAIN_TRADES_PATH", self.main_trades_path),
            mock.patch.object(shadow_book, "benchmark_code", return_value="sh000300"),
            mock.patch.object(shadow_book, "universe_map", return_value=self.universe),
            mock.patch.object(shadow_book, "load_qfq_adjustments", return_value={}),
            mock.patch.object(market_data, "MARKET_DIR", self.bars_dir),
            mock.patch.object(paper_trade, "SCANS_DIR", self.scans_dir),
            mock.patch.object(paper_trade, "SIM_DIR", self.main_dir),
            mock.patch.object(paper_trade, "ACC_PATH", self.main_dir / "account.json"),
            mock.patch.object(paper_trade, "PLANS_DIR", self.main_plans_dir),
            mock.patch.object(paper_trade, "SNAP_DIR", self.main_dir / "snapshots"),
            mock.patch.object(paper_trade, "TRADES_PATH", self.main_trades_path),
            mock.patch.object(paper_trade, "NAV_PATH", self.main_dir / "nav.csv"),
            mock.patch.object(paper_trade, "SHADOWS_PATH", self.main_dir / "shadows.jsonl"),
            mock.patch.object(paper_trade, "STATE_PATH", self.main_dir / "latest_state.json"),
            mock.patch.object(paper_trade, "CHECKPOINTS_DIR", self.main_ckpt_dir),
            mock.patch.object(paper_trade, "universe_map", return_value=self.universe),
            mock.patch.object(paper_trade, "benchmark_code", return_value="sh000300"),
            mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
            mock.patch.object(paper_trade, "load_status", return_value={}),
            mock.patch.object(plan_gen, "SCANS_DIR", self.scans_dir),
            mock.patch.object(plan_gen, "ACC_PATH", self.main_dir / "account.json"),
            mock.patch.object(plan_gen, "PLANS_DIR", self.main_plans_dir),
            mock.patch.object(plan_gen, "universe_map", return_value=self.universe),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def state(self) -> dict:
        return json.loads((self.sim / "open_positions.json").read_text(encoding="utf-8"))

    def closed(self) -> list[dict]:
        p = self.sim / "closed_trades.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]

    def summary(self) -> dict:
        return json.loads((self.sim / "summary.json").read_text(encoding="utf-8"))


def _bench(dates: list[str]) -> list[dict]:
    return _flat_bars(dates, px=4000.0, vol=1e8)


class TestShadowBook(unittest.TestCase):
    def test_dual_tracks_isolated_and_same_code_not_overlapped(self) -> None:
        dates = _weekdays(6)
        d0, d1, d2, d3 = dates[0], dates[1], dates[2], dates[3]
        A, B = "sh600000", "sh600036"
        bars = {"sh000300": _bench(dates), A: _flat_bars(dates), B: _flat_bars(dates)}
        # Daily 2 small allocations; entry day price should touch limit price (low 9.9 <= 10.05).
        sheets = [
            _bar(d, 10.0, 10.0, 10.1, 9.9) for d in dates
        ]
        bars[A] = sheets
        bars[B] = [dict(x) for x in sheets]
        scans = {
            d1: _scan(d1, passed=[_signal(A)], vetoed=[_signal(B, veto_reasons=["60日RS弱势"])]),
            d2: _scan(d2, passed=[_signal(A)], vetoed=[_signal(B, veto_reasons=["60日RS弱势"])]),
        }
        main_plan = _scan(d1)  # not used by shadow; parity-safe plan shape
        main_plan.update({"plan_id": f"plan-{d1}", "orders": [{"code": A, "type": "limit_buy"}]})
        with _ShadowEnv(
            dates, bars, scans,
            main_plans={d1: main_plan},
            main_ckpts={d2: {"cash": 500_000.0, "nav": 500_000.0, "positions": {}}},
            main_trades=[{"date": d2, "code": A, "side": "buy", "shares": 100, "price": 10.01}],
            universe=_uni(A, B),
        ) as env:
            res = shadow_book.run(target_date=d3, backfill=True)
            state = env.state()
        self.assertEqual(res["processed_days"], [d2, d3])
        self.assertEqual(len(state["positions"]), 2)
        self.assertEqual(set(state["positions"]), {f"passed:{d1}:{A}", f"vetoed:{d1}:{B}"})
        p = state["positions"][f"passed:{d1}:{A}"]
        v = state["positions"][f"vetoed:{d1}:{B}"]
        self.assertTrue(p["was_taken_by_main"])
        self.assertEqual(p["main_block_reason"], "taken")
        self.assertEqual(p["slot_rank"], 1)
        self.assertEqual(p["veto_reasons"], [])
        self.assertFalse(v["was_taken_by_main"])
        self.assertEqual(v["main_block_reason"], "vetoed")
        self.assertIsNone(v["slot_rank"])
        self.assertEqual(v["veto_reasons"], ["60日RS弱势"])
        # No same-track overlap: the d2 repeat signals did not create extra positions.
        self.assertEqual(sum(1 for x in state["positions"].values() if x["code"] == A), 1)

    def test_main_full_slots_shadow_still_enters_and_marks_full_slots(self) -> None:
        dates = _weekdays(4)
        d1, d2 = dates[1], dates[2]
        A = "sh600036"
        held = ["sh600000", "sh601398", "sz000001", "sz000002", "sz000004"]
        uni = _uni(A, *held)
        bars = {"sh000300": _bench(dates), A: _flat_bars(dates)}
        scans = {d1: _scan(d1, passed=[_signal(A)])}
        main_positions = {c: {"sector": uni[c]["sector"]} for c in held}
        ckpt = {"cash": 1000.0, "nav": 1_000_000.0, "positions": main_positions, "last_date": d1}
        with _ShadowEnv(
            dates, bars, scans, main_ckpts={d2: ckpt}, universe=uni,
            main_plans={d1: {"date": d1, "orders": [], "gate": "有信号但受仓位上限限制"}},
        ) as env:
            shadow_book.run(target_date=d2)
            state = env.state()
        self.assertEqual(len(state["positions"]), 1)
        pos = next(iter(state["positions"].values()))
        self.assertEqual(pos["main_block_reason"], "full_slots")
        self.assertFalse(pos["was_taken_by_main"])
        self.assertEqual(pos["track"], "passed")

    def test_vetoed_full_lifecycle_expiry_bucket_and_idempotence(self) -> None:
        dates = _weekdays(9)
        d1, d2, d8 = dates[1], dates[2], dates[8]
        V = "sh600000"
        bars = {"sh000300": _bench(dates), V: _flat_bars(dates)}
        bars[V][2] = _bar(d2, 10.0, 10.0, 10.1, 9.0)  # entry-day low below stop: T+1 must not stop out
        scans = {d1: _scan(d1, vetoed=[_signal(V, hold_days=5, veto_reasons=["60日RS弱势"])])}
        audit = {d1: {"date": d1, "items": {V: {"code": V, "badge": "健康推升"}}}}
        with _ShadowEnv(dates, bars, scans, intraday=audit, universe=_uni(V)) as env:
            res = shadow_book.run(target_date=d8, backfill=True)
            self.assertTrue((env.sim / "checkpoints" / f"{d8}.pre.json").exists())
            closed = env.closed()
            self.assertEqual(len(closed), 1)
            rec = closed[0]
            self.assertEqual(rec["track"], "vetoed")
            self.assertEqual(rec["main_block_reason"], "vetoed")
            self.assertFalse(rec["was_taken_by_main"])
            self.assertIsNone(rec["slot_rank"])
            self.assertEqual(rec["exit_reason"], "TIME_EXPIRY")
            self.assertEqual(rec["exit_date"], d8)
            self.assertEqual(rec["hold_days"], 5)
            self.assertEqual(rec["days_held"], 5)
            self.assertFalse(rec["protected_1r"])
            self.assertEqual(rec["intraday_bucket"], "健康推升")
            self.assertEqual(rec["above_ma60"], True)
            self.assertEqual(rec["hs300_above_ma60"], False)
            self.assertLess(rec["net_pnl"], 0)
            self.assertGreater(rec["net_pnl"], -1000.0)
            summary = env.summary()
            self.assertEqual(summary["groups"]["by_track"]["vetoed"]["n"], 1)
            self.assertEqual(summary["groups"]["by_track"]["passed"]["n"], 0)
            self.assertEqual(summary["groups"]["by_track"]["vetoed_by_primary_reason"]["60日RS弱势"]["n"], 1)
            self.assertEqual(summary["groups"]["by_intraday_bucket"]["健康推升"]["n"], 1)
            self.assertEqual(summary["groups"]["by_market_regime"]["hs300_below_ma60"]["n"], 1)
            self.assertEqual(summary["groups"]["by_stock_ma60"]["above_ma60"]["n"], 1)
            self.assertEqual(summary["closed_trades_count"], 1)
            self.assertEqual(summary["last_date"], d8)
            # Idempotent skip
            skip = shadow_book.run(target_date=d8)
            self.assertTrue(skip["idempotent_skip"])
            self.assertEqual(len(env.closed()), 1)
            # Force rollback/rerun produces the same single closed trade, no duplicate.
            shadow_book.run(target_date=d8, force=True)
            closed2 = env.closed()
            self.assertEqual(len(closed2), 1)
            self.assertEqual(closed2[0]["trade_id"], rec["trade_id"])
        self.assertEqual(res["open_positions"], 0)

    def test_1r_breakeven_zero_lookahead_and_main_taken(self) -> None:
        dates = _weekdays(6)
        d1, d2, d3, d4 = dates[1], dates[2], dates[3], dates[4]
        A = "sh600000"
        bars = {"sh000300": _bench(dates), A: _flat_bars(dates)}
        bars[A][2] = _bar(d2, 10.0, 10.0, 10.1, 9.0)   # entry day: T+1 no stop
        bars[A][3] = _bar(d3, 10.5, 10.6, 10.9, 10.0)  # arm 1R for next day; low below future stop must not stop today
        bars[A][4] = _bar(d4, 10.3, 10.0, 10.4, 9.95)  # stop hit at prior close stop
        scans = {d1: _scan(d1, passed=[_signal(A, hold_days=25)])}
        main_trades = [{"date": d2, "code": A, "side": "buy", "shares": 100, "price": 10.01}]
        with _ShadowEnv(
            dates, bars, scans, universe=_uni(A), main_trades=main_trades,
            main_ckpts={d2: {"cash": 500_000.0, "nav": 500_000.0, "positions": {}}},
            main_plans={d1: {"date": d1, "orders": [{"code": A, "type": "limit_buy"}], "regime_slot_scale": 1.0}},
        ) as env:
            shadow_book.run(target_date=d3, backfill=True)
            state = env.state()
            self.assertEqual(len(state["positions"]), 1)
            pos = next(iter(state["positions"].values()))
            self.assertTrue(pos["protected_1r"])
            self.assertEqual(pos["stop"], round(10.01 * 1.004, 3))
            self.assertEqual(len(env.closed()), 0)
            shadow_book.run(target_date=d4)
            closed = env.closed()
            state2 = env.state()
            summary = env.summary()
        self.assertEqual(len(closed), 1)
        rec = closed[0]
        self.assertEqual(rec["exit_reason"], "STOP_LOSS")
        self.assertEqual(rec["exit_date"], d4)
        self.assertTrue(rec["protected_1r"])
        self.assertEqual(rec["exit_price"], 10.035)
        self.assertEqual(rec["days_held"], 2)
        self.assertTrue(rec["was_taken_by_main"])
        self.assertEqual(rec["main_block_reason"], "taken")
        self.assertEqual(len(state2["positions"]), 0)
        self.assertEqual(summary["groups"]["by_main_sort"]["passed_taken_by_main"]["n"], 1)
        self.assertEqual(summary["groups"]["by_intraday_bucket"]["未命中"]["n"], 1)

    def test_one_word_limit_down_blocks_stop_and_defers(self) -> None:
        dates = _weekdays(6)
        d1, d2, d3, d4 = dates[1], dates[2], dates[3], dates[4]
        V = "sh600000"
        bars = {"sh000300": _bench(dates), V: _flat_bars(dates)}
        bars[V][2] = _bar(d2, 10.0, 10.0, 10.1, 9.9)
        bars[V][3] = _bar(d3, 9.0, 9.0, 9.0, 9.0)       # one-price limit-down -10%
        bars[V][4] = _bar(d4, 9.2, 9.0, 9.25, 8.8)      # reopens below stop, sell allowed
        scans = {d1: _scan(d1, vetoed=[_signal(V, hold_days=25, veto_reasons=["60日RS弱势"])])}
        with _ShadowEnv(dates, bars, scans, universe=_uni(V)) as env:
            shadow_book.run(target_date=d3, backfill=True)
            self.assertEqual(len(env.closed()), 0)
            self.assertEqual(len(env.state()["positions"]), 1)
            shadow_book.run(target_date=d4)
            closed = env.closed()
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["exit_date"], d4)
        self.assertEqual(closed[0]["exit_reason"], "STOP_LOSS")
        self.assertLess(closed[0]["exit_price"], 9.4)

    def test_summary_metrics_and_veto_primary_reason(self) -> None:
        records = [
            {"net_pnl": 100.0, "pnl_pct": 10.0, "r_multiple": 2.0},
            {"net_pnl": -50.0, "pnl_pct": -5.0, "r_multiple": -1.0},
            {"net_pnl": 0.0, "pnl_pct": 0.0, "r_multiple": 0.0},
        ]
        m = shadow_book._metrics(records)
        self.assertEqual(m["n"], 3)
        self.assertEqual(m["win_rate"], 33.33)
        self.assertAlmostEqual(m["avg_pnl_pct"], 1.6667, places=4)
        self.assertAlmostEqual(m["avg_r"], 0.3333, places=4)
        self.assertEqual(m["profit_factor"], 2.0)
        self.assertEqual(m["median_pnl_pct"], 0.0)
        self.assertEqual(shadow_book._metrics([])["n"], 0)
        self.assertEqual(shadow_book._primary_veto_reason(["60日RS弱势", "派发状态机RHS"]), "DistVeto")
        self.assertEqual(shadow_book._primary_veto_reason(["窄幅巨量滞涨"]), "其他")
        self.assertEqual(shadow_book._primary_veto_reason(["60日RS弱势"]), "60日RS弱势")

    def test_g02_main_and_shadow_prices_and_1r_trigger_match(self) -> None:
        all_dates = _weekdays(80, start=date(2026, 1, 5))
        d0, d1, d2, d3, d4 = all_dates[-6], all_dates[-5], all_dates[-4], all_dates[-3], all_dates[-2]
        A = "sh600000"
        bench = _flat_bars(all_dates, px=4000.0, vol=1e8)
        stock = _flat_bars(all_dates, px=10.0)
        stock[-4] = _bar(d2, 10.0, 10.0, 10.1, 9.0)    # entry day
        stock[-3] = _bar(d3, 10.5, 10.6, 10.9, 10.0)   # arm 1R for next day
        stock[-2] = _bar(d4, 10.3, 10.0, 10.4, 9.95)   # stop at breakeven
        scan = _scan(d1, passed=[_signal(A, hold_days=25, score=2.0)])
        scan["regime_slot_scale"] = 0.5
        main_account = {
            "cash": 1_000_000.0, "nav": 1_000_000.0, "peak_nav": 1_000_000.0,
            "positions": {}, "init_date": d0, "last_date": d1,
        }
        uni = _uni(A)
        with _ShadowEnv(
            all_dates, {"sh000300": bench, A: stock}, {d1: scan, "latest": scan},
            universe=uni, main_account=main_account,
        ) as env:
            plan = plan_gen.run(target_date=d1)
            self.assertEqual(len(plan["orders"]), 1)
            paper_trade._run_one_day(d2, uni, "sh000300", all_dates, status={}, adj_map={})
            paper_trade._run_one_day(d3, uni, "sh000300", all_dates, status={}, adj_map={})
            shadow_book.run(target_date=d3, backfill=True)
            main_acc3 = json.loads((env.main_dir / "account.json").read_text(encoding="utf-8"))
            main_buy = [json.loads(x) for x in env.main_trades_path.read_text(encoding="utf-8").splitlines() if x.strip()][0]
            self.assertEqual(main_buy["side"], "buy")
            shadow_pos = next(iter(env.state()["positions"].values()))
            main_pos = main_acc3["positions"][A]
            self.assertAlmostEqual(main_buy["price"], shadow_pos["entry_price"], delta=0.001)
            self.assertTrue(main_pos["protected_1r"])
            self.assertTrue(shadow_pos["protected_1r"])
            self.assertAlmostEqual(main_pos["stop"], shadow_pos["stop"], delta=0.001)
            self.assertEqual(shadow_pos["entry_date"], main_buy["date"])
            self.assertEqual(shadow_pos["init_stop"], main_pos["init_stop"])

            paper_trade._run_one_day(d4, uni, "sh000300", all_dates, status={}, adj_map={})
            shadow_book.run(target_date=d4)
            main_trades = [json.loads(x) for x in env.main_trades_path.read_text(encoding="utf-8").splitlines() if x.strip()]
            main_sell = [t for t in main_trades if t.get("side") == "sell" and t.get("date") == d4][0]
            closed = env.closed()
        self.assertEqual(len(closed), 1)
        rec = closed[0]
        self.assertEqual(main_sell["date"], rec["exit_date"])
        self.assertEqual(rec["exit_reason"], "STOP_LOSS")
        self.assertTrue(rec["protected_1r"])
        self.assertAlmostEqual(main_sell["price"], rec["exit_price"], delta=0.001)

    def test_calc_entry_order_matches_plan_gen_formula(self) -> None:
        order = shadow_book.calc_entry_order(_signal("sh600000", close=10.0, hold_days=3))
        self.assertEqual(order["price"], 10.05)
        self.assertEqual(order["stop"], round(max(10.05 * 0.90, 9.4), 2))
        self.assertEqual(order["hold_days"], 5)
        # struct_stop >= 0.99*price -> fallback 0.94*price
        sig = _signal("sh600000", close=10.0)
        sig["struct_stop"] = 10.0
        order2 = shadow_book.calc_entry_order(sig)
        self.assertEqual(order2["stop"], round(order2["price"] * 0.94, 2))


if __name__ == "__main__":
    unittest.main()

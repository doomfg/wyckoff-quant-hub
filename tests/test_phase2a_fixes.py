#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 2A fixes (FIX-11, FIX-12, FIX-13, FIX-14, FIX-24)."""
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
from src.wyckoff import paper_trade, plan_gen


def _gen_bars(
    n: int = 80,
    start: date = date(2026, 1, 2),
    px: float = 10.0,
    step: float = 0.002,
    vol: float = 1_000_000.0,
) -> list[dict]:
    rows: list[dict] = []
    d = start
    cur = px
    for i in range(n):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        o = cur
        c = cur * (1.0 + step)
        h = max(o, c) * 1.01
        l = min(o, c) * 0.99
        rows.append({"date": d.isoformat(), "o": round(o, 4), "c": round(c, 4), "h": round(h, 4), "l": round(l, 4), "v": vol})
        cur = c
        d += timedelta(days=1)
    return rows


def _write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["date,open,close,high,low,volume"]
    for r in rows:
        lines.append(f"{r['date']},{r['o']},{r['c']},{r['h']},{r['l']},{r['v']}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class _IsolatedPaperEnv:
    """Context manager redirecting paper_trade / plan_gen / market_data paths to a tempdir."""

    def __init__(self, bars_by_code: dict[str, list[dict]], account: dict, plans: dict[str, dict] | None = None, scans: dict[str, dict] | None = None):
        self.bars_by_code = bars_by_code
        self.account = account
        self.plans = plans or {}
        self.scans = scans or {}
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def __enter__(self) -> Path:
        self.sim = self.tmp / "paper"
        self.plans_dir = self.sim / "plans"
        self.scans_dir = self.tmp / "scans"
        self.data_dir = self.tmp / "bars"
        (self.sim / "snapshots").mkdir(parents=True, exist_ok=True)
        self.plans_dir.mkdir(parents=True, exist_ok=True)
        self.scans_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        (self.sim / "account.json").write_text(json.dumps(self.account, ensure_ascii=False, indent=2), encoding="utf-8")
        for name, obj in self.plans.items():
            (self.plans_dir / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        for name, obj in self.scans.items():
            (self.scans_dir / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        for code, rows in self.bars_by_code.items():
            _write_csv(self.data_dir / f"{code}.csv", rows)

        self._patches = [
            mock.patch.object(paper_trade, "SCANS_DIR", self.scans_dir),
            mock.patch.object(paper_trade, "SIM_DIR", self.sim),
            mock.patch.object(paper_trade, "ACC_PATH", self.sim / "account.json"),
            mock.patch.object(paper_trade, "PLANS_DIR", self.plans_dir),
            mock.patch.object(paper_trade, "SNAP_DIR", self.sim / "snapshots"),
            mock.patch.object(paper_trade, "TRADES_PATH", self.sim / "trades.jsonl"),
            mock.patch.object(paper_trade, "NAV_PATH", self.sim / "nav.csv"),
            mock.patch.object(paper_trade, "SHADOWS_PATH", self.sim / "shadows.jsonl"),
            mock.patch.object(paper_trade, "STATE_PATH", self.sim / "latest_state.json"),
            mock.patch.object(paper_trade, "CHECKPOINTS_DIR", self.sim / "checkpoints"),
            mock.patch.object(plan_gen, "SCANS_DIR", self.scans_dir),
            mock.patch.object(plan_gen, "ACC_PATH", self.sim / "account.json"),
            mock.patch.object(plan_gen, "PLANS_DIR", self.plans_dir),
            mock.patch.object(market_data, "MARKET_DIR", self.data_dir),
        ]
        for p in self._patches:
            p.start()
        return self.tmp

    def __exit__(self, exc_type, exc, tb) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()


class TestPhase2AFixes(unittest.TestCase):
    # ------------------------------------------------------------------
    # FIX-12: OHLCV sanity, limit-up/down timing, ST 5%, volume cap
    # ------------------------------------------------------------------
    def test_fix12_bar_tradable_and_limit_blocked(self) -> None:
        self.assertFalse(paper_trade.is_bar_tradable({"o": 10.0, "c": 10.0, "h": 10.0, "l": 10.0, "v": 0}))
        self.assertFalse(paper_trade.is_bar_tradable({"o": 0.0, "c": 10.0, "h": 10.0, "l": 0.0, "v": 1000}))
        self.assertFalse(paper_trade.is_bar_tradable({"o": 10.0, "c": 10.5, "h": 10.2, "l": 9.9, "v": 1000}))
        self.assertFalse(paper_trade.is_bar_tradable({"o": 10.0, "c": 9.5, "h": 10.1, "l": 9.8, "v": 1000}))
        self.assertTrue(paper_trade.is_bar_tradable({"o": 10.0, "c": 10.2, "h": 10.3, "l": 9.9, "v": 1000}))

        # Closing limit-down blocks close_sell
        close_dn = {"o": 9.8, "c": 9.0, "h": 9.9, "l": 9.0, "v": 500_000}
        self.assertTrue(paper_trade.is_limit_blocked(close_dn, 10.0, "sell", timing="close", prev_close=10.0))
        self.assertFalse(paper_trade.is_limit_blocked(close_dn, 10.0, "sell", timing="open", prev_close=10.0))

        # ST -5% one-price limit-down blocks sell
        st_dn = {"o": 9.5, "c": 9.5, "h": 9.5, "l": 9.5, "v": 50_000}
        self.assertTrue(paper_trade.is_limit_blocked(st_dn, 5.0, "sell", timing="any", prev_close=10.0))
        self.assertFalse(paper_trade.is_limit_blocked(st_dn, 10.0, "sell", timing="any", prev_close=10.0))

        # Open limit-down that rebounds blocks open sell, not close sell
        rebound = {"o": 9.0, "c": 9.8, "h": 9.9, "l": 9.0, "v": 500_000}
        self.assertTrue(paper_trade.is_limit_blocked(rebound, 10.0, "sell", timing="open", prev_close=10.0))
        self.assertFalse(paper_trade.is_limit_blocked(rebound, 10.0, "sell", timing="close", prev_close=10.0))

    def test_fix12_st_limit_pct_in_get_meta(self) -> None:
        meta = paper_trade._get_meta("sh600001", {}, {"name": "*ST测试", "limit_pct": 10})
        self.assertEqual(meta["limit_pct"], 5)

    def test_fix12_suspended_and_malformed_bars_no_zero_liquidation(self) -> None:
        bench = _gen_bars(70, px=4000.0, step=0.002)
        d_today = bench[-1]["date"]
        d_prev = bench[-2]["date"]
        dates = [r["date"] for r in bench]

        # Stock A: suspended (v=0) on today
        stock_a = _gen_bars(70, px=10.0, step=0.001)
        stock_a[-1]["v"] = 0.0
        # Stock B: malformed (o=0) on today
        stock_b = _gen_bars(70, px=20.0, step=0.001)
        stock_b[-1]["o"] = 0.0
        stock_b[-1]["l"] = 0.0

        acc = {
            "cash": 800_000.0,
            "nav": 1_000_000.0,
            "peak_nav": 1_000_000.0,
            "init_date": d_prev,
            "last_date": d_prev,
            "positions": {
                "sh600001": {"code": "sh600001", "name": "A", "shares": 10_000, "cost": 10.0, "buy_date": dates[-5], "stop": 9.9, "init_stop": 9.5, "highest": 10.2, "hold_days": 12, "days_held": 4},
                "sh600002": {"code": "sh600002", "name": "B", "shares": 5_000, "cost": 20.0, "buy_date": dates[-5], "stop": 19.9, "init_stop": 19.0, "highest": 20.2, "hold_days": 12, "days_held": 4},
            },
        }
        plan = {
            "date": d_prev,
            "for_date": d_today,
            "orders": [
                {"code": "sh600001", "type": "close_sell", "price": 10.0},
                {"code": "sh600002", "type": "close_sell", "price": 20.0},
            ],
        }
        uni = {
            "sh600001": {"code": "sh600001", "name": "A", "limit_pct": 10, "min_lot": 100},
            "sh600002": {"code": "sh600002", "name": "B", "limit_pct": 10, "min_lot": 100},
        }
        with _IsolatedPaperEnv({"sh000300": bench, "sh600001": stock_a, "sh600002": stock_b}, acc, plans={d_prev: plan}):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            # Both positions must remain held; no ¥0 liquidation or fee drain
            self.assertEqual(len(res["executed_today"]), 0)
            pos_codes = {p["code"] for p in res["positions"]}
            self.assertIn("sh600001", pos_codes)
            self.assertIn("sh600002", pos_codes)
            self.assertAlmostEqual(res["cash"], 800_000.0, places=2)

    def test_fix12_volume_participation_cap_5pct(self) -> None:
        bench = _gen_bars(70, px=4000.0, step=0.002)
        d_today = bench[-1]["date"]
        d_prev = bench[-2]["date"]
        dates = [r["date"] for r in bench]

        # Thin bar: volume = 10_000 shares -> 5% cap = 500 shares
        stock = _gen_bars(70, px=10.0, step=0.0)
        stock[-1]["v"] = 10_000.0

        acc = {"cash": 1_000_000.0, "nav": 1_000_000.0, "peak_nav": 1_000_000.0, "init_date": d_prev, "last_date": d_prev, "positions": {}}
        plan = {
            "date": d_prev,
            "for_date": d_today,
            "orders": [{"code": "sh600010", "name": "Thin", "type": "limit_buy", "price": 10.0, "shares": 10_000, "amount": 100_000.0, "stop": 9.5, "hold_days": 12}],
        }
        uni = {"sh600010": {"code": "sh600010", "name": "Thin", "limit_pct": 10, "min_lot": 100}}
        with _IsolatedPaperEnv({"sh000300": bench, "sh600010": stock}, acc, plans={d_prev: plan}):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            self.assertEqual(len(res["executed_today"]), 1)
            self.assertEqual(res["executed_today"][0]["shares"], 500)

    # ------------------------------------------------------------------
    # FIX-13: Date-aware fees, slippage, 1R breakeven=1.004
    # ------------------------------------------------------------------
    def test_fix13_date_aware_fees_and_breakeven(self) -> None:
        # Transfer fee changed on 2022-04-29 (0.002% -> 0.001%)
        self.assertAlmostEqual(paper_trade.calc_buy_fee(100_000, "2022-04-28"), 32.0, places=6)
        self.assertAlmostEqual(paper_trade.calc_buy_fee(100_000, "2022-04-29"), 31.0, places=6)
        # Stamp duty changed on 2023-08-28 (0.1% -> 0.05%)
        self.assertAlmostEqual(paper_trade.calc_sell_fee(100_000, "2023-08-25"), 131.0, places=6)
        self.assertAlmostEqual(paper_trade.calc_sell_fee(100_000, "2023-08-28"), 81.0, places=6)
        # Pre-2022-04-29 sell: 30 comm + 100 stamp + 2 transfer = 132
        self.assertAlmostEqual(paper_trade.calc_sell_fee(100_000, "2022-04-28"), 132.0, places=6)
        self.assertEqual(paper_trade.BREAKEVEN_BUF, 1.004)
        self.assertEqual(paper_trade.SLIPPAGE_BPS, 10.0)
        self.assertEqual(paper_trade.STOP_SLIPPAGE_BPS, 15.0)

    def test_fix13_slippage_and_breakeven_net_positive(self) -> None:
        bench = _gen_bars(70, px=4000.0, step=0.002)
        d_today = bench[-1]["date"]
        d_prev = bench[-2]["date"]
        dates = [r["date"] for r in bench]

        # Buy at 10.0 -> fill with +10bps slippage = 10.01
        buy_bar = _gen_bars(70, px=10.0, step=0.0)
        # Sell via stop_loss at cost * BREAKEVEN_BUF (10.04) -> fill with -15bps stop slippage
        stop_bar = _gen_bars(70, px=10.0, step=0.0)
        stop_bar[-1] = {"date": d_today, "o": 10.10, "c": 10.05, "h": 10.12, "l": 10.00, "v": 1_000_000.0}

        acc_buy = {"cash": 1_000_000.0, "nav": 1_000_000.0, "peak_nav": 1_000_000.0, "init_date": d_prev, "last_date": d_prev, "positions": {}}
        plan_buy = {
            "date": d_prev,
            "for_date": d_today,
            "orders": [{"code": "sh600020", "name": "Slip", "type": "limit_buy", "price": 10.0, "shares": 10_000, "amount": 100_000.0, "stop": 9.5, "hold_days": 12}],
        }
        uni = {"sh600020": {"code": "sh600020", "name": "Slip", "limit_pct": 10, "min_lot": 100}}
        with _IsolatedPaperEnv({"sh000300": bench, "sh600020": buy_bar}, acc_buy, plans={d_prev: plan_buy}):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            self.assertEqual(len(res["executed_today"]), 1)
            self.assertAlmostEqual(res["executed_today"][0]["price"], 10.01, places=4)

        # Breakeven 1R exit with stop at 10.0 * 1.004 = 10.04:
        # 10.04 * (1 - 0.0015) = 10.02494; minus buy fee 3.1bps & sell fee 8.1bps -> net > 0
        acc_stop = {
            "cash": 900_000.0,
            "nav": 1_000_000.0,
            "peak_nav": 1_000_000.0,
            "init_date": d_prev,
            "last_date": d_prev,
            "positions": {
                "sh600020": {
                    "code": "sh600020", "name": "Slip", "shares": 10_000, "cost": 10.0,
                    "buy_date": dates[-5], "stop": round(10.0 * paper_trade.BREAKEVEN_BUF, 4),
                    "init_stop": 9.5, "highest": 10.6, "protected_1r": True, "hold_days": 12, "days_held": 4,
                    "buy_fee": paper_trade.calc_buy_fee(100_000.0, dates[-5]),
                }
            },
        }
        with _IsolatedPaperEnv({"sh000300": bench, "sh600020": stop_bar}, acc_stop):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            self.assertEqual(len(res["executed_today"]), 1)
            tr = res["executed_today"][0]
            self.assertAlmostEqual(tr["price"], 10.04 * (1.0 - 0.0015), places=3)
            self.assertGreaterEqual(tr["pnl"], 0.0)

    # ------------------------------------------------------------------
    # FIX-14: Sector cap, drawdown circuit breaker, independent regime cap
    # ------------------------------------------------------------------
    def test_fix14_compute_risk_scale(self) -> None:
        self.assertEqual(paper_trade.compute_risk_scale({"nav": 100.0, "peak_nav": 100.0}, 1.0), 1.0)
        self.assertEqual(paper_trade.compute_risk_scale({"nav": 100.0, "peak_nav": 100.0}, 0.5), 0.5)
        self.assertEqual(paper_trade.compute_risk_scale({"nav": 87.0, "peak_nav": 100.0}, 1.0), 0.5)  # -13% DD
        self.assertEqual(paper_trade.compute_risk_scale({"nav": 87.0, "peak_nav": 100.0}, 0.5), 0.25) # -13% DD + bear
        self.assertEqual(paper_trade.compute_risk_scale({"nav": 80.0, "peak_nav": 100.0}, 1.0), 0.0)  # -20% DD pause

    def test_fix14_plan_gen_sector_cap_and_dd_pause(self) -> None:
        signals = [
            {
                "code": f"sh60010{i}", "name": f"Bank{i}", "pool_tag": "HS300",
                "signal": "B1三高确认", "close": 10.0, "low_3d": 9.6, "atr": 0.4,
                "struct_stop": 9.5, "vr": 2.0, "score": 3.0 - i * 0.1, "hold_days": 12,
            }
            for i in range(5)
        ]
        uni_sector = {f"sh60010{i}": {"code": f"sh60010{i}", "name": f"Bank{i}", "min_lot": 100, "limit_pct": 10, "sector": "银行"} for i in range(5)}
        scan = {"version": "v6", "date": "2026-12-29", "regime_slot_scale": 1.0, "signals": signals}

        # 5 same-sector signals -> only 2 orders generated
        acc = {"cash": 1_000_000.0, "nav": 1_000_000.0, "peak_nav": 1_000_000.0, "positions": {}}
        with _IsolatedPaperEnv({}, acc, scans={"latest": scan}), mock.patch.object(plan_gen, "universe_map", return_value=uni_sector):
            plan = plan_gen.run()
            self.assertEqual(len(plan["orders"]), 2)

        # -20% drawdown -> all orders paused
        acc_dd = {"cash": 800_000.0, "nav": 800_000.0, "peak_nav": 1_000_000.0, "positions": {}}
        with _IsolatedPaperEnv({}, acc_dd, scans={"latest": scan}), mock.patch.object(plan_gen, "universe_map", return_value=uni_sector):
            plan = plan_gen.run()
            self.assertEqual(len(plan["orders"]), 0)

    def test_fix14_paper_trade_enforces_regime_sector_and_dd_pause(self) -> None:
        # Bear benchmark: HS300 falling below MA60
        bench_bear = _gen_bars(80, px=4500.0, step=-0.004)
        d_today = bench_bear[-1]["date"]
        d_prev = bench_bear[-2]["date"]
        dates = [r["date"] for r in bench_bear]

        bars = {"sh000300": bench_bear}
        uni = {}
        orders = []
        for i in range(5):
            code = f"sh60020{i}"
            bars[code] = _gen_bars(80, px=10.0, step=0.0)
            uni[code] = {"code": code, "name": f"Tech{i}", "limit_pct": 10, "min_lot": 100, "sector": "电子"}
            orders.append({"code": code, "name": f"Tech{i}", "type": "limit_buy", "price": 10.0, "shares": 20_000, "amount": 200_000.0, "stop": 9.5, "hold_days": 12})

        plan = {"date": d_prev, "for_date": d_today, "orders": orders}

        # 1) Normal NAV in bear market: regime_scale=0.5 caps each order to ~100k (<= 101k), AND MAX_PER_SECTOR=2 caps count to 2
        acc_bear = {"cash": 1_000_000.0, "nav": 1_000_000.0, "peak_nav": 1_000_000.0, "init_date": d_prev, "last_date": d_prev, "positions": {}}
        with _IsolatedPaperEnv(bars, acc_bear, plans={d_prev: plan}):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            self.assertEqual(len(res["executed_today"]), 2)
            for tr in res["executed_today"]:
                self.assertLessEqual(tr["gross"], 101_000.0)

        # 2) -20% drawdown pauses all new buys
        acc_dd = {"cash": 800_000.0, "nav": 800_000.0, "peak_nav": 1_000_000.0, "init_date": d_prev, "last_date": d_prev, "positions": {}}
        with _IsolatedPaperEnv(bars, acc_dd, plans={d_prev: plan}):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            self.assertEqual(len(res["executed_today"]), 0)

    # ------------------------------------------------------------------
    # FIX-11 & FIX-24: Static structural checks (no numpy required)
    # ------------------------------------------------------------------
    def test_fix11_and_fix24_research_sources(self) -> None:
        bt = (REPO_ROOT / "research" / "wyckoff_v6" / "backtest.py").read_text(encoding="utf-8")
        self.assertIn("def _transfer_rate(", bt)
        self.assertIn("def _stamp_rate(", bt)
        self.assertIn("last_valid_hfq: float = 0.0", bt)
        self.assertIn("breakeven_buf: float = 1.004", bt)
        self.assertIn("mtm_hfq = C[t, p.j] if valid[t, p.j] else (p.last_valid_hfq or p.entry_hfq)", bt)
        self.assertIn("STOP_LOCKED", bt)

        dl = (REPO_ROOT / "research" / "wyckoff_v6" / "data_loader.py").read_text(encoding="utf-8")
        self.assertIn("open_raw: np.ndarray", dl)
        self.assertIn('"ST" in str(', dl)

        ind = (REPO_ROOT / "research" / "wyckoff_v6" / "indicators.py").read_text(encoding="utf-8")
        self.assertIn("is_open_limit_up", ind)
        self.assertIn("is_open_limit_down", ind)
        self.assertIn("is_close_limit_down", ind)

        intra = (REPO_ROOT / "research" / "wyckoff_v6" / "intraday_study.py").read_text(encoding="utf-8")
        self.assertIn('startswith("bj")', intra)
        self.assertIn('"shares": raw_shares', intra)


if __name__ == "__main__":
    unittest.main(verbosity=2)

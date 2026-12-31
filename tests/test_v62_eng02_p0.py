#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline regression tests for V62-ENG-02 P0 (sector cap, pending_exit fallback, stop floor)."""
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

SW_L1_2021 = {
    "农林牧渔", "基础化工", "钢铁", "有色金属", "电子", "汽车", "家用电器", "食品饮料",
    "纺织服饰", "轻工制造", "医药生物", "公用事业", "交通运输", "房地产", "商贸零售",
    "社会服务", "银行", "非银金融", "综合", "建筑材料", "建筑装饰", "电力设备",
    "机械设备", "国防军工", "计算机", "传媒", "通信", "煤炭", "石油石化", "环保", "美容护理",
}


def _gen_bars(n: int = 80, start: date = date(2026, 1, 2), px: float = 10.0, step: float = 0.0, vol: float = 1_000_000.0) -> list[dict]:
    rows: list[dict] = []
    d = start
    cur = px
    for _ in range(n):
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


def _bank_codes() -> list[str]:
    uni = market_data.universe_map()
    return sorted(c for c, s in uni.items() if s.get("sector") == "银行")


class _IsolatedEnv:
    """Redirect paper_trade / plan_gen / market_data paths to a temp directory."""

    def __init__(self, bars_by_code: dict[str, list[dict]], account: dict, plans: dict[str, dict] | None = None, scans: dict[str, dict] | None = None):
        self.bars_by_code = bars_by_code
        self.account = account
        self.plans = plans or {}
        self.scans = scans or {}
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def __enter__(self) -> "_IsolatedEnv":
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
            mock.patch.object(paper_trade, "load_status", return_value={}),
            mock.patch.object(paper_trade, "load_qfq_adjustments", return_value={}),
            mock.patch.object(plan_gen, "SCANS_DIR", self.scans_dir),
            mock.patch.object(plan_gen, "ACC_PATH", self.sim / "account.json"),
            mock.patch.object(plan_gen, "PLANS_DIR", self.plans_dir),
            mock.patch.object(market_data, "MARKET_DIR", self.data_dir),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()


def _pending_account(dates: list[str], stop: float = 9.5, cost: float = 10.0, init_stop: float = 9.0) -> dict:
    return {
        "cash": 500_000.0,
        "positions": {
            "sh600000": {
                "name": "浦发银行", "limit_pct": 10, "min_lot": 100, "sector": "",
                "shares": 1000, "cost": cost, "entry_fee": 5.0, "entry_date": dates[-10],
                "days": 10, "stop": stop, "init_stop": init_stop, "protected_1r": False,
                "pending_exit": "TIME_EXPIRY", "intraday_entry": False, "qfq_factor": 1.0,
                "applied_adj": [], "atr": 0.3, "highest": cost, "hold": 5,
                "time_stop": None, "pool_tag": "HS300", "note": "",
            }
        },
        "init_date": dates[0],
        "last_date": dates[-2],
        "nav": 510_000.0,
        "peak_nav": 510_000.0,
    }


class TestV62Eng02P0(unittest.TestCase):
    def test_universe_sector_coverage_is_100pct(self) -> None:
        hs = json.loads((REPO_ROOT / "config" / "universe_hs300.json").read_text(encoding="utf-8"))["stocks"]
        p45 = json.loads((REPO_ROOT / "config" / "universe_45.json").read_text(encoding="utf-8"))["stocks"]
        self.assertEqual(len(hs), 300)
        self.assertEqual(len(p45), 45)
        all_stocks = hs + p45
        for s in all_stocks:
            self.assertTrue(str(s.get("sector") or "").strip(), f"missing sector: {s.get('code')}")
            self.assertIn(s["sector"], SW_L1_2021, f"unexpected SW L1: {s.get('code')} {s.get('sector')}")
        sample = {s["symbol"]: s["sector"] for s in all_stocks}
        self.assertEqual(sample["600000"], "银行")
        self.assertEqual(sample["688981"], "电子")
        self.assertEqual(sample["600519"], "食品饮料")
        self.assertEqual(sample["920298"], "机械设备")

    def test_plan_gen_blocks_third_same_sector_using_universe_sector(self) -> None:
        banks = _bank_codes()[:3]
        self.assertEqual(len(banks), 3)
        uni = market_data.universe_map()
        signals = []
        for i, code in enumerate(banks):
            signals.append({
                "code": code, "name": uni[code]["name"], "pool_tag": "HS300",
                "signal": "A起涨点", "close": 10.0, "low_3d": 9.5, "atr": 0.3,
                "struct_stop": 9.4, "vr": 2.0, "score": 3.0 - i * 0.1, "hold_days": 12,
                # deliberate: no sector in scan record -> plan_gen must fall back to universe config
            })
        scan = {"version": "v6", "date": "2026-12-29", "regime_slot_scale": 1.0, "signals": signals}
        acc = {"cash": 1_000_000.0, "nav": 1_000_000.0, "peak_nav": 1_000_000.0, "positions": {}}
        with _IsolatedEnv({}, acc, scans={"latest": scan}):
            plan = plan_gen.run()
        self.assertEqual(len(plan["orders"]), 2)
        self.assertEqual([o["code"] for o in plan["orders"]], banks[:2])
        self.assertTrue(all(o["sector"] == "银行" for o in plan["orders"]))

    def test_paper_trade_blocks_third_same_sector_and_backfills_account_sector(self) -> None:
        banks = _bank_codes()[:3]
        self.assertEqual(len(banks), 3)
        existing, first_new, second_new = banks
        uni = market_data.universe_map()
        bench = _gen_bars(80, px=4000.0, step=0.002)
        d_prev, d_today = bench[-2]["date"], bench[-1]["date"]
        dates = [r["date"] for r in bench]
        stock_rows = _gen_bars(80, px=10.0, step=0.0)
        bars = {"sh000300": bench, existing: stock_rows, first_new: stock_rows, second_new: stock_rows}
        account = {
            "cash": 500_000.0,
            "positions": {
                existing: {
                    "name": uni[existing]["name"], "limit_pct": 10, "min_lot": 100, "sector": "",
                    "shares": 1000, "cost": 10.0, "entry_fee": 5.0, "entry_date": d_prev,
                    "days": 0, "stop": 9.5, "init_stop": 9.5, "protected_1r": False,
                    "pending_exit": None, "intraday_entry": False, "qfq_factor": 1.0,
                    "applied_adj": [], "atr": 0.3, "highest": 10.0, "hold": 12,
                    "time_stop": None, "pool_tag": "HS300", "note": "",
                }
            },
            "init_date": d_prev, "last_date": d_prev, "nav": 510_000.0, "peak_nav": 510_000.0,
        }
        orders = [
            {"code": c, "name": uni[c]["name"], "type": "limit_buy", "price": 10.0,
             "amount": 100_000.0, "stop": 9.5, "hold_days": 12}
            for c in (first_new, second_new)
        ]
        plan = {"date": d_prev, "for_date": d_today, "orders": orders}
        with _IsolatedEnv(bars, account, plans={d_prev: plan}):
            res = paper_trade._run_one_day(d_today, uni, "sh000300", dates)
            acc = json.loads((paper_trade.ACC_PATH).read_text(encoding="utf-8"))
        buys = [t for t in res["executed_today"] if t["side"] == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["code"], first_new)
        self.assertEqual(res["position_count"], 2)
        self.assertEqual(acc["positions"][existing]["sector"], "银行")

    def test_pending_exit_open_limit_down_reopens_intraday_stop_loss(self) -> None:
        bench = _gen_bars(80, px=4000.0, step=0.002)
        dates = [r["date"] for r in bench]
        d_today = dates[-1]
        stock = _gen_bars(80, px=10.0, step=0.0)
        stock[-1] = {"date": d_today, "o": 9.0, "c": 9.6, "h": 9.7, "l": 9.0, "v": 1_000_000.0}
        acc = _pending_account(dates, stop=9.5)
        bars = {"sh000300": bench, "sh600000": stock}
        with _IsolatedEnv(bars, acc):
            res = paper_trade._run_one_day(d_today, market_data.universe_map(), "sh000300", dates)
        self.assertEqual(res["position_count"], 0)
        self.assertEqual(len(res["executed_today"]), 1)
        ex = res["executed_today"][0]
        self.assertEqual(ex["type"], "stop_loss")
        self.assertEqual(ex["price"], 9.0)
        self.assertIn("pending_exit跌停开板", ex["note"])

    def test_pending_exit_close_fallback_when_board_reopens_without_stop(self) -> None:
        bench = _gen_bars(80, px=4000.0, step=0.002)
        dates = [r["date"] for r in bench]
        d_today = dates[-1]
        stock = _gen_bars(80, px=10.0, step=0.0)
        stock[-1] = {"date": d_today, "o": 9.0, "c": 9.6, "h": 9.7, "l": 9.0, "v": 1_000_000.0}
        acc = _pending_account(dates, stop=8.5)
        bars = {"sh000300": bench, "sh600000": stock}
        with _IsolatedEnv(bars, acc):
            res = paper_trade._run_one_day(d_today, market_data.universe_map(), "sh000300", dates)
        self.assertEqual(res["position_count"], 0)
        ex = res["executed_today"][0]
        self.assertEqual(ex["type"], "close_sell")
        self.assertAlmostEqual(ex["price"], round(9.6 * (1.0 - paper_trade.SLIPPAGE_BPS / 10000.0), 3), places=3)
        self.assertIn("开盘跌停收盘兜底", ex["note"])

    def test_pending_exit_locked_day_does_not_rearm_1r_protection(self) -> None:
        bench = _gen_bars(80, px=4000.0, step=0.002)
        dates = [r["date"] for r in bench]
        d_today = dates[-1]
        stock = _gen_bars(80, px=10.0, step=0.0)
        stock[-1] = {"date": d_today, "o": 9.0, "c": 9.0, "h": 9.0, "l": 9.0, "v": 1_000_000.0}
        acc = _pending_account(dates, stop=9.3, init_stop=9.0)
        bars = {"sh000300": bench, "sh600000": stock}
        with _IsolatedEnv(bars, acc):
            res = paper_trade._run_one_day(d_today, market_data.universe_map(), "sh000300", dates)
            acc2 = json.loads(paper_trade.ACC_PATH.read_text(encoding="utf-8"))
        self.assertEqual(res["position_count"], 1)
        self.assertEqual(res["executed_today"], [])
        pos = acc2["positions"]["sh600000"]
        self.assertEqual(pos["pending_exit"], "TIME_EXPIRY")
        self.assertEqual(pos["stop"], 9.3)
        self.assertFalse(pos["protected_1r"])
        self.assertEqual(pos["highest"], 10.0)

    def test_stop_fill_respects_theoretical_limit_down_floor(self) -> None:
        self.assertEqual(paper_trade.limit_down_price(10.0, 10.0), 9.0)
        self.assertEqual(paper_trade.limit_down_price(12.34, 20.0), 9.87)
        self.assertIsNone(paper_trade.limit_down_price(None, 10.0))
        # Gap-down open below stop: raw fill 8.9865 is raised to the 9.00 limit-down floor.
        self.assertEqual(paper_trade.calc_stop_fill(9.0, 9.5, 0.0015, 10.0, 10.0), 9.0)
        # Normal intraday stop fill is unchanged by the floor.
        self.assertEqual(paper_trade.calc_stop_fill(10.2, 10.0, 0.0015, 10.0, 10.0), 9.985)
        # Without prev_close there is no clamp, only 3-decimal rounding.
        self.assertEqual(paper_trade.calc_stop_fill(9.0, 9.5, 0.0015, None, 10.0), round(9.0 * 0.9985, 3))

    def test_breakeven_docstring_matches_constant(self) -> None:
        self.assertIn("cost * 1.004", paper_trade.__doc__ or "")
        self.assertNotIn("cost * 1.003", paper_trade.__doc__ or "")


if __name__ == "__main__":
    unittest.main()

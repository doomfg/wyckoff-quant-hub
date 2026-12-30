#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 2B fixes (FIX-18, FIX-20, FIX-21, FIX-22, FIX-25)."""
from __future__ import annotations

import datetime
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.bottom_model import bottom_model_v2, fetch_home_loan, fetch_industry
from src.common import http_utils
from src.liquidity import cn_liquidity, run_daily, us_liquidity
from src.watchlist import screen
from src.workbench import build_site
from src.wyckoff import intraday_audit


class _FakeResp(io.BytesIO):
    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args) -> None:
        self.close()


class TestPhase2BFixes(unittest.TestCase):
    # ---------- FIX-18: HTTP retry helper ----------
    def test_fix18_http_utils_retries_transient_and_fails_fast_404(self) -> None:
        calls = 0

        def fake_open_503(req, timeout=15):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", None, None)
            return _FakeResp(b'{"ok": true}')

        with (
            mock.patch("src.common.http_utils.urllib.request.urlopen", side_effect=fake_open_503),
            mock.patch("src.common.http_utils.time.sleep") as mock_sleep,
        ):
            data = http_utils.http_get_json("https://example.com/api", retries=3, backoff_base=0.5)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(calls, 3)
        self.assertEqual(mock_sleep.call_count, 2)

        calls_404 = 0

        def fake_open_404(req, timeout=15):
            nonlocal calls_404
            calls_404 += 1
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", None, None)

        with (
            mock.patch("src.common.http_utils.urllib.request.urlopen", side_effect=fake_open_404),
            mock.patch("src.common.http_utils.time.sleep") as mock_sleep_404,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                http_utils.http_get_text("https://example.com/missing", retries=3)
        self.assertEqual(calls_404, 1)
        self.assertEqual(mock_sleep_404.call_count, 0)

    # ---------- FIX-18: us/cn liquidity preserve history & raise on outage ----------
    def test_fix18_us_liquidity_preserves_history_and_raises_on_outage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            us_dir = out_dir / "us"
            us_dir.mkdir(parents=True, exist_ok=True)
            hist_path = out_dir / "us_history.json"
            sentinel_hist = [{"date": f"2026-06-{i:02d}", "net_liq_t": 5.8} for i in range(1, 31)]
            hist_path.write_text(json.dumps(sentinel_hist), encoding="utf-8")
            latest_path = us_dir / "latest.json"
            latest_path.write_text('{"sentinel": "us"}', encoding="utf-8")

            with (
                mock.patch.object(us_liquidity, "OUT_DIR", out_dir),
                mock.patch.object(us_liquidity, "US_DIR", us_dir),
                mock.patch.object(us_liquidity, "_fetch_fred_csv", side_effect=RuntimeError("network down")),
                mock.patch.object(us_liquidity, "_fetch_json", side_effect=RuntimeError("network down")),
            ):
                with self.assertRaises(RuntimeError):
                    us_liquidity.run()

            self.assertEqual(json.loads(hist_path.read_text("utf-8")), sentinel_hist)
            self.assertEqual(json.loads(latest_path.read_text("utf-8")), {"sentinel": "us"})

    def test_fix18_cn_liquidity_preserves_history_and_raises_on_outage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            cn_dir = out_dir / "cn"
            cn_dir.mkdir(parents=True, exist_ok=True)
            hist_path = out_dir / "cn_history.json"
            sentinel_hist = [{"date": f"2026-06-{i:02d}", "fdr007": 1.4} for i in range(1, 31)]
            hist_path.write_text(json.dumps(sentinel_hist), encoding="utf-8")
            latest_path = cn_dir / "latest.json"
            latest_path.write_text('{"sentinel": "cn"}', encoding="utf-8")

            fake_ak = types.ModuleType("akshare")
            for fn_name in (
                "interest_rate_lpr_em",
                "macro_china_reserve_requirement_ratio",
                "macro_china_central_bank_balance",
                "interest_rate_repo_hist_cm",
                "bond_china_yield",
                "macro_china_money_supply_em",
                "macro_china_new_financial_credit",
                "bond_zh_us_yield_em",
            ):
                setattr(fake_ak, fn_name, mock.Mock(side_effect=RuntimeError("down")))

            with (
                mock.patch.dict(sys.modules, {"akshare": fake_ak}),
                mock.patch.object(cn_liquidity, "OUT_DIR", out_dir),
                mock.patch.object(cn_liquidity, "CN_DIR", cn_dir),
                mock.patch.object(cn_liquidity, "HH_LOAN_PATH", out_dir / "missing_hh.json"),
                mock.patch.object(cn_liquidity, "fetch_pboc_omo", side_effect=RuntimeError("down")),
                mock.patch.object(cn_liquidity, "_http_get_text", side_effect=RuntimeError("down")),
                mock.patch.object(cn_liquidity, "_fetch_sse_gc_close", side_effect=RuntimeError("down")),
            ):
                with self.assertRaises(RuntimeError):
                    cn_liquidity.run()

            self.assertEqual(json.loads(hist_path.read_text("utf-8")), sentinel_hist)
            self.assertEqual(json.loads(latest_path.read_text("utf-8")), {"sentinel": "cn"})

    # ---------- FIX-18: run_daily fallback preservation & exit code ----------
    def test_fix18_run_daily_fallback_and_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            (out_dir / "us").mkdir()
            (out_dir / "cn").mkdir()
            (out_dir / "us" / "latest.json").write_text(
                json.dumps({"date": "2026-12-28", "data_date": "2026-12-27", "data_health": {"fred_SOFR": "ok"}}),
                encoding="utf-8",
            )
            (out_dir / "cn" / "latest.json").write_text(
                json.dumps({"date": "2026-12-28", "data_date": "2026-12-28", "data_health": {"cfets_dr": "ok"}}),
                encoding="utf-8",
            )
            merged_latest = out_dir / "latest.json"
            merged_latest.write_text('{"sentinel": "keep"}', encoding="utf-8")

            with (
                mock.patch.object(run_daily, "OUT_DIR", out_dir),
                mock.patch.object(run_daily, "sh_today_str", return_value="2026-12-29"),
                mock.patch.object(run_daily.us_liquidity, "run", side_effect=RuntimeError("us down")),
                mock.patch.object(run_daily.cn_liquidity, "run", side_effect=RuntimeError("cn down")),
            ):
                rc = run_daily.main()

            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(merged_latest.read_text("utf-8")), {"sentinel": "keep"})

            # Partial outage: US fails (uses stale fallback keeping old date), CN succeeds -> exit 1
            with (
                mock.patch.object(run_daily, "OUT_DIR", out_dir),
                mock.patch.object(run_daily, "sh_today_str", return_value="2026-12-29"),
                mock.patch.object(run_daily.us_liquidity, "run", side_effect=RuntimeError("us down")),
                mock.patch.object(
                    run_daily.cn_liquidity,
                    "run",
                    return_value={"date": "2026-12-29", "overall_label": "宽松", "data_health": {"cfets_dr": "ok"}},
                ),
            ):
                res = run_daily.run()

            self.assertTrue(res["us"].get("stale_fallback"))
            self.assertEqual(res["us"]["date"], "2026-12-28")
            self.assertEqual(res["us"]["data_date"], "2026-12-27")
            self.assertIn("us", res["errors"])

    # ---------- FIX-18: screen.py 80% coverage gate ----------
    def test_fix18_screen_coverage_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            cfg_path = out_dir / "cfg.json"
            stocks = [{"code": f"60000{i}", "name": f"S{i}", "type": "科技"} for i in range(5)]
            cfg_path.write_text(json.dumps({"stocks": stocks, "paused_stocks": [], "rules": {}}), encoding="utf-8")
            latest_path = out_dir / "latest.json"
            latest_path.write_text('{"sentinel": "wl"}', encoding="utf-8")

            # Only 2/5 evaluated (40% < 80%) -> must return 1 and preserve latest.json
            eval_returns = [{"code": "600000", "name": "S0", "zone": "买入区", "gate_pass": True, "action_label": "观察", "rank_tier": 1},
                            {"code": "600001", "name": "S1", "zone": "观察区", "gate_pass": True, "action_label": "观察", "rank_tier": 2},
                            None, None, None]
            empty_part = {"ok": False, "err": "fail"}
            bundle = {k: empty_part for k in ("income", "balance", "cashflow", "cpd", "dividend", "refi")}

            with (
                mock.patch.object(screen, "CONFIG_PATH", cfg_path),
                mock.patch.object(screen, "OUT_DIR", out_dir),
                mock.patch.object(screen, "fetch_quotes", return_value={"600000": {"trade_time": "20261229"}}),
                mock.patch.object(screen, "fetch_stock_bundle", return_value=bundle),
                mock.patch.object(screen, "compute_wyckoff_context", return_value=({"available": False}, {})),
                mock.patch.object(screen, "evaluate_stock", side_effect=eval_returns),
            ):
                rc = screen.run(target_date="2026-12-29")

            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(latest_path.read_text("utf-8")), {"sentinel": "wl"})

    # ---------- FIX-18: intraday_audit total outage exit code & preserve latest.json ----------
    def test_fix18_intraday_audit_preserves_latest_on_total_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            scans_dir = td_p / "scans"
            out_dir = td_p / "out"
            scans_dir.mkdir()
            out_dir.mkdir()
            (scans_dir / "2026-12-29.json").write_text(
                json.dumps({"date": "2026-12-29", "signals": [{"code": "sh600000"}]}),
                encoding="utf-8",
            )
            latest_path = out_dir / "latest.json"
            latest_path.write_text('{"sentinel": "ia"}', encoding="utf-8")

            with (
                mock.patch.object(intraday_audit, "SCANS_DIR", scans_dir),
                mock.patch.object(intraday_audit, "OUT_DIR", out_dir),
                mock.patch.object(intraday_audit, "ACC_PATH", td_p / "missing_acc.json"),
                mock.patch.object(intraday_audit, "universe_map", return_value={"sh600000": {"name": "浦发", "limit_pct": 10.0}}),
                mock.patch.object(intraday_audit, "fetch_tencent_m5", side_effect=RuntimeError("timeout")),
            ):
                res = intraday_audit.run(target_date="2026-12-29")

            self.assertEqual(res["target_count"], 1)
            self.assertEqual(res["audited_count"], 0)
            self.assertEqual(json.loads(latest_path.read_text("utf-8")), {"sentinel": "ia"})

    # ---------- FIX-20: US liquidity unified net_liq, d-7d wow, no trailing nulls ----------
    def test_fix20_us_liquidity_consistency_and_calendar_wow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            us_dir = out_dir / "us"
            us_dir.mkdir()

            # Build 40 weekdays ending 2026-12-28 (with Christmas gap mimicking 10-day drift if using [-6])
            start = date(2026, 11, 2)
            bdays: list[str] = []
            cur = start
            while cur <= date(2026, 12, 28):
                if cur.weekday() < 5 and cur != date(2026, 12, 25):
                    bdays.append(cur.isoformat())
                cur += timedelta(days=1)

            def fake_fred(sid: str, cosd: str):
                if sid == "WALCL":
                    return [(bdays[0], 6_800_000.0), (bdays[-1], 6_800_000.0)]
                if sid == "WTREGEN":
                    return [(bdays[0], 900_000.0), ("2026-12-18", 880_000.0), ("2026-12-24", 900_000.0)]
                if sid == "WRESBAL":
                    return [(d, 3_000_000.0) for d in bdays[::5]]
                if sid == "RRPONTSYD":
                    return [(d, 20.0) for d in bdays]
                if sid == "SOFR":
                    return [(d, 4.10) for d in bdays]
                if sid == "IORB":
                    return [(d, 4.15) for d in bdays]
                if sid in ("BAMLC0A0CM", "BAMLC0A4CBBB", "BAMLH0A0HYM2", "BAMLH0A3HYC", "DGS10"):
                    # Intentionally drop the last 2 days to verify _lookup_le prevents trailing nulls
                    return [(d, 1.5) for d in bdays[:-2]]
                if sid == "RIFSPPNA2P2D30NB":
                    return [("2026-12-24", 4.60), ("2026-12-28", 4.90)]
                if sid == "RIFSPPNAAD30NB":
                    # Common latest date is 2026-12-24 (4.60 - 4.20 = 0.40, NOT 4.90 - 4.20 = 0.70)
                    return [("2026-12-24", 4.20)]
                if sid == "RIFSPPAAAD30NB":
                    return [("2026-12-24", 4.30)]
                if sid == "EFFR":
                    return [("2026-12-24", 4.05), ("2026-12-28", 4.08)]
                return []

            def fake_json(url: str, timeout: int = 12):
                if "fiscaldata.treasury.gov" in url:
                    # Daily DTS TGA is 0.877T ($23B lower than WTREGEN 0.900T)
                    return {"data": [{"record_date": "2026-12-28", "open_today_bal": "877000"}]}
                return {}

            with (
                mock.patch.object(us_liquidity, "OUT_DIR", out_dir),
                mock.patch.object(us_liquidity, "US_DIR", us_dir),
                mock.patch.object(us_liquidity, "sh_today", return_value=date(2026, 12, 29)),
                mock.patch.object(us_liquidity, "sh_today_str", return_value="2026-12-29"),
                mock.patch.object(us_liquidity, "_fetch_fred_csv", side_effect=fake_fred),
                mock.patch.object(us_liquidity, "_fetch_json", side_effect=fake_json),
            ):
                payload = us_liquidity.run()

            hist = json.loads((out_dir / "us_history.json").read_text("utf-8"))
            self.assertLess(abs(payload["key"]["net_liq_t"] - hist[-1]["net_liq_t"]), 1e-3)
            # Trailing credit spreads & us10y must be forward-filled via _lookup_le (not null)
            for k in ("ig_oas", "bbb_oas", "hy_oas", "ccc_oas", "us10y"):
                self.assertIsNotNone(hist[-1][k], f"Trailing {k} unexpectedly None")
            # Calendar d-7d of 2026-12-28 is 2026-12-21 -> WTREGEN 0.880T -> NL = 6.8 - 0.88 - 0.02 = 5.900
            # Latest 2026-12-28 -> DTS TGA 0.877T -> NL = 6.8 - 0.877 - 0.02 = 5.903 -> wow = +3.0B
            self.assertAlmostEqual(payload["key"]["net_liq_wow_b"], 3.0, places=1)
            # Date-aligned A2/P2 CP spread on common date 2026-12-24: 4.60 - 4.20 = +0.40%
            cp_row = next(r for r in payload["indicators"] if r["code"] == "A2P2_CP")
            self.assertEqual(cp_row["value"], "+0.40%")
            self.assertEqual(cp_row["date"], "2026-12-24")

    # ---------- FIX-20: CN liquidity fallback chain, CN-US 10Y, DR001 overnight anchor ----------
    def test_fix20_cn_liquidity_gc_fallback_cnus_and_overnight_anchor(self) -> None:
        # 1. SSE GC fallback: Tencent fails -> Eastmoney succeeds
        with (
            mock.patch.object(cn_liquidity, "_fetch_tx_kline_close", side_effect=RuntimeError("tx 404")),
            mock.patch.object(cn_liquidity, "_fetch_em_kline_close", return_value=[("2026-12-28", 1.85), ("2026-12-29", 1.92)]),
        ):
            gc_rows = cn_liquidity._fetch_sse_gc_close("sh204007", count=180)
        self.assertEqual(gc_rows[-1], ("2026-12-29", 1.92))

        # 2. Full run with overnight OMO anchor (1.25%), DR001=1.25%, DR007=1.40%, US10Y lagging by 1 day
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            cn_dir = out_dir / "cn"
            cn_dir.mkdir()

            dates = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(40)]
            repo_df = pd.DataFrame({
                "date": dates,
                "FR001": [1.30] * 40,
                "FR007": [1.45] * 40,
                "FDR001": [1.25] * 40,
                "FDR007": [1.40] * 40,
            })
            yield_df = pd.DataFrame({
                "日期": ["2026-12-28", "2026-12-29"],
                "中国国债收益率10年": [1.52, 1.53],
                "中国国债收益率2年": [1.10, 1.11],
                "美国国债收益率10年": [4.10, float("nan")],
            })
            fake_ak = types.ModuleType("akshare")
            fake_ak.interest_rate_lpr_em = lambda: pd.DataFrame()
            fake_ak.macro_china_reserve_requirement_ratio = lambda: pd.DataFrame()
            fake_ak.macro_china_central_bank_balance = lambda: pd.DataFrame()
            fake_ak.interest_rate_repo_hist_cm = lambda start_date, end_date: repo_df
            fake_ak.bond_china_yield = lambda start_date, end_date: pd.DataFrame()
            fake_ak.macro_china_money_supply_em = lambda: pd.DataFrame()
            fake_ak.macro_china_new_financial_credit = lambda: pd.DataFrame()
            fake_ak.bond_zh_us_yield_em = lambda start_date: yield_df

            def fake_http(url: str, referer: str = "", timeout: int = 12) -> str:
                if "prr-md.json" in url:
                    return json.dumps({
                        "data": {"showDateCN": "2026-12-29"},
                        "records": [
                            {"productCode": "DR001", "weightedRate": "1.25"},
                            {"productCode": "DR007", "weightedRate": "1.40"},
                        ],
                    })
                if "shibor.json" in url:
                    return json.dumps({"data": {"showDateCN": "2026-12-29"}, "records": []})
                return "{}"

            omo_mock = {
                "latest_date": "2026-12-29",
                "latest_total_yi": 1000.0,
                "latest_items": [{"tenor": "隔夜", "rate": 1.25, "amount_yi": 1000.0}],
                "latest_7d_rate": None,
                "latest_on_rate": 1.25,
                "last5_ops_sum_yi": 5000.0,
                "recent_ops": [],
            }
            with (
                mock.patch.dict(sys.modules, {"akshare": fake_ak}),
                mock.patch.object(cn_liquidity, "OUT_DIR", out_dir),
                mock.patch.object(cn_liquidity, "CN_DIR", cn_dir),
                mock.patch.object(cn_liquidity, "HH_LOAN_PATH", out_dir / "missing.json"),
                mock.patch.object(cn_liquidity, "sh_today", return_value=date(2026, 12, 29)),
                mock.patch.object(cn_liquidity, "fetch_pboc_omo", return_value=omo_mock),
                mock.patch.object(cn_liquidity, "_http_get_text", side_effect=fake_http),
                mock.patch.object(cn_liquidity, "_fetch_sse_gc_close", return_value=[("2026-12-29", 1.50)]),
            ):
                payload = cn_liquidity.run()

            # Overnight anchor aligns with DR001 (1.25 - 1.25 = 0bp -> 宽松, NOT DR007 1.40-1.25=+15bp 中性)
            self.assertEqual(payload["key"]["anchor_tenor"], "on")
            self.assertEqual(payload["key"]["dr_ref_name"], "DR001")
            self.assertAlmostEqual(payload["key"]["dr_dev_bp"], 0.0, places=1)
            self.assertEqual(payload["overall_label"], "宽松")
            # CN-US 10Y spread uses latest non-null CN (1.53 on 12-29) and latest non-null US (4.10 on 12-28)
            self.assertAlmostEqual(payload["key"]["cn_us_bp"], (1.53 - 4.10) * 100.0, places=0)
            cn_us_row = next(r for r in payload["indicators"] if r["code"] == "CN_US_10Y")
            self.assertIn("1.53%", cn_us_row["value"])
            self.assertIn("2026-12-28", cn_us_row["detail"])
            self.assertEqual(cn_us_row["status"], "ok")

    # ---------- FIX-21: fetch_home_loan month guard, YoY prefix & normalization ----------
    def test_fix21_fetch_home_loan_guards(self) -> None:
        self.assertEqual(fetch_home_loan.normalize_month_arg("2026-11"), ("202611", "2026年11月"))
        self.assertEqual(fetch_home_loan.normalize_month_arg("202611"), ("202611", "2026年11月"))
        self.assertEqual(fetch_home_loan.normalize_month_arg("2026年11月"), ("202611", "2026年11月"))

        # Stale October article rejected when requesting November
        stale = "2026年10月金融统计数据报告：前十个月住户部门中长期贷款减少501亿元"
        self.assertEqual(fetch_home_loan.parse_household_long_loan(stale, "2026年11月"), (None, None))

        # Both post-positioned and pre-positioned YoY rejected
        yoy_post = "2026年11月金融统计数据报告：住户中长期贷款同比减少300亿元"
        yoy_pre = "2026年11月金融统计数据报告：同比看，住户中长期贷款减少300亿元"
        self.assertEqual(fetch_home_loan.parse_household_long_loan(yoy_post, "2026年11月"), (None, None))
        self.assertEqual(fetch_home_loan.parse_household_long_loan(yoy_pre, "2026年11月"), (None, None))

        # Real PBOC phrasing with earlier YoY and trailing YoY succeeds
        real_pboc = (
            "2026年11月金融统计数据报告。"
            "前十一个月人民币贷款增加11.64万亿元，同比增长6.2%，"
            "分部门看，住户贷款减少1.8万亿元，其中，短期贷款减少1.64万亿元，中长期贷款减少1658亿元，同比少增500亿元。"
        )
        val, snip = fetch_home_loan.parse_household_long_loan(real_pboc, "2026年11月")
        self.assertEqual(val, -1658.0)
        self.assertIn("1658亿元", snip or "")

        # Network errors on ALL sources return 1
        with (
            mock.patch.object(fetch_home_loan, "search_pbc_site", side_effect=RuntimeError("pbc down")),
            mock.patch.object(fetch_home_loan, "search_eastmoney_news", side_effect=RuntimeError("em down")),
            mock.patch("sys.argv", ["fetch_home_loan.py", "--month", "2026-11"]),
        ):
            self.assertEqual(fetch_home_loan.main(), 1)

    # ---------- FIX-21: bottom_model_v2 YTD diff, RRR direction, no free points, null safety ----------
    def test_fix21_bottom_model_ytd_diff_rrr_direction_and_missing_data(self) -> None:
        # YTD [1000, 1500, 1600, 1700] -> monthly [1000, 500, 100, 100] (collapsing, NOT 5/5!)
        recs_collapse = [
            {"month": "202601", "ytd_yi": 1000.0, "status": "ok"},
            {"month": "202602", "ytd_yi": 1500.0, "status": "ok"},
            {"month": "202603", "ytd_yi": 1600.0, "status": "ok"},
            {"month": "202604", "ytd_yi": 1700.0, "status": "ok"},
        ]
        score, _, vals, _ = bottom_model_v2.score_household_loan(recs_collapse)
        self.assertEqual(vals, [500.0, 100.0, 100.0])
        self.assertNotEqual(score, 5)

        # True strictly increasing monthly increments across 3 consecutive months -> 5/5
        recs_up = [
            {"month": "202601", "ytd_yi": 100.0, "status": "ok"},
            {"month": "202602", "ytd_yi": 300.0, "status": "ok"},
            {"month": "202603", "ytd_yi": 600.0, "status": "ok"},
        ]
        score_up, _, vals_up, _ = bottom_model_v2.score_household_loan(recs_up)
        self.assertEqual(vals_up, [100.0, 200.0, 300.0])
        self.assertEqual(score_up, 5)

        # Non-consecutive months must NOT get 5/5
        recs_gap = [
            {"month": "202601", "monthly_yi": 100.0, "status": "ok"},
            {"month": "202602", "monthly_yi": 200.0, "status": "ok"},
            {"month": "202604", "monthly_yi": 300.0, "status": "ok"},
        ]
        score_gap, _, _, _ = bottom_model_v2.score_household_loan(recs_gap)
        self.assertNotEqual(score_gap, 5)

        # RRR hike (after > before) must NOT count as cut
        hike_rows = [{"REPORT_DATE": "2026-12-01", "BEFORE_CHANGE_LARGE": 9.5, "AFTER_CHANGE_LARGE": 10.0}]
        self.assertIsNone(bottom_model_v2.find_latest_rrr_cut_date(hike_rows))
        cut_rows = [{"REPORT_DATE": "2026-11-15", "BEFORE_CHANGE_LARGE": 10.0, "AFTER_CHANGE_LARGE": 9.5}]
        self.assertEqual(bottom_model_v2.find_latest_rrr_cut_date(cut_rows), datetime.date(2026, 11, 15))

        # fetch_margin handles {"result": null}
        with mock.patch.object(bottom_model_v2, "http_get", return_value='{"result": null}'):
            self.assertEqual(bottom_model_v2.fetch_margin(10), [])

        # Missing sources give 0 free points & LPR fallback ignores "综合运用降准降息" policy text
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ddir = base / "data_v2"
            rdir = base / "reports_v2"
            ddir.mkdir()
            rdir.mkdir()
            # Copy real policy_events.json containing "综合运用降准降息" (no lpr_cut: true)
            (base / "policy_events.json").write_text(
                (REPO_ROOT / "data" / "bottom" / "policy_events.json").read_text("utf-8"),
                encoding="utf-8",
            )
            csi_rows = [{"date": "20261229", "open": 4000.0, "close": 4000.0, "high": 4010.0, "low": 3990.0, "amount": 100.0, "pe": 12.0}]
            fake_ak = types.ModuleType("akshare")
            for fn_name in (
                "stock_a_below_net_asset_statistics",
                "fund_new_found_em",
                "bond_zh_us_yield_em",
                "stock_market_activity_legu",
            ):
                setattr(fake_ak, fn_name, mock.Mock(side_effect=RuntimeError("down")))
            with (
                mock.patch.dict(sys.modules, {"akshare": fake_ak}),
                mock.patch.object(bottom_model_v2, "BASE", base),
                mock.patch.object(bottom_model_v2, "DATA_DIR", ddir),
                mock.patch.object(bottom_model_v2, "REP_DIR", rdir),
                mock.patch.object(bottom_model_v2, "sh_today", return_value=date(2026, 12, 29)),
                mock.patch.object(bottom_model_v2, "fetch_csi300_history", return_value=(csi_rows, False)),
                mock.patch.object(bottom_model_v2, "em_get", side_effect=RuntimeError("down")),
                mock.patch.object(bottom_model_v2, "fetch_margin", side_effect=RuntimeError("down")),
                mock.patch.object(bottom_model_v2, "fetch_lpr_status", side_effect=RuntimeError("down")),
            ):
                rc = bottom_model_v2.run(strict_date=False)

            self.assertEqual(rc, 0)
            saved = json.loads((ddir / "2026-12-29.json").read_text("utf-8"))
            self.assertEqual(saved["dimensions"]["信贷"]["score"], 0.0)
            self.assertEqual(saved["dimensions"]["周期"]["score"], 0.0)
            self.assertEqual(saved["dimensions"]["情绪"]["score"], 0.0)
            self.assertEqual(saved["dimensions"]["政策方向"]["detail"]["score_monetary"], 0.0)

        # render() handles inventory_yoy=None without TypeError
        saved["dimensions"]["周期"]["detail"]["revenue_yoy"] = 3.5
        saved["dimensions"]["周期"]["detail"]["inventory_yoy"] = None
        md = bottom_model_v2.render(saved, date(2026, 12, 29))
        self.assertIn("待获取", md)

    # ---------- FIX-22: equity fund filter & non-overlapping 3M rolling mean ----------
    def test_fix22_fund_issuance_filters_bonds_and_uses_rolling3(self) -> None:
        rows = []
        base_dt = date(2023, 1, 15)
        for m_idx in range(44):
            y = base_dt.year + (base_dt.month - 1 + m_idx) // 12
            m = (base_dt.month - 1 + m_idx) % 12 + 1
            ds = f"{y:04d}-{m:02d}-15"
            # Equity steadily low at the end; huge bond fund issuance should be excluded
            eq_amt = 100.0 + (m_idx % 5) * 20.0 if m_idx < 40 else 10.0
            rows.append({"成立日期": ds, "募集份额": eq_amt, "基金类型": "股票型"})
            rows.append({"成立日期": ds, "募集份额": 99999.0 if m_idx >= 40 else 50.0, "基金类型": "债券型"})
            rows.append({"成立日期": ds, "募集份额": 88888.0 if m_idx >= 40 else 50.0, "基金类型": "货币型"})
            rows.append({"成立日期": ds, "募集份额": 77777.0 if m_idx >= 40 else 50.0, "基金类型": "偏债混合型"})
        fd = pd.DataFrame(rows)
        recent, pct, score = bottom_model_v2.compute_fund_issuance_score(fd)
        self.assertIsNotNone(recent)
        self.assertIsNotNone(pct)
        # Excluding bond/money/debt-hybrid funds, recent equity 3M rolling mean is lowest (10.0) -> 0% -> score 4
        self.assertAlmostEqual(recent, 10.0, places=2)
        self.assertAlmostEqual(pct, 0.0, places=2)
        self.assertEqual(score, 4)

    # ---------- FIX-25: build_site sync latest wyckoff JSON with latest.json ----------
    def test_fix25_build_site_latest_wyckoff_matches_dated_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_root = root / "data"
            docs_data = root / "docs" / "data"
            scans = data_root / "wyckoff" / "scans"
            paper = data_root / "wyckoff" / "paper"
            ia = data_root / "wyckoff" / "intraday_audit"
            scans.mkdir(parents=True)
            paper.mkdir(parents=True)
            ia.mkdir(parents=True)

            (scans / "2026-12-29.json").write_text(
                json.dumps({"date": "2026-12-29", "version": "v6", "signals": []}),
                encoding="utf-8",
            )
            (paper / "latest_state.json").write_text(
                json.dumps({"date": "2026-12-28", "nav": 1005000, "positions": [{"code": "sh600000"}]}),
                encoding="utf-8",
            )
            (ia / "latest.json").write_text(
                json.dumps({"date": "2026-12-28", "audited_count": 1, "target_count": 1, "items": {}}),
                encoding="utf-8",
            )
            with (
                mock.patch.object(build_site, "DATA_ROOT", data_root),
                mock.patch.object(build_site, "DOCS_DATA", docs_data),
                mock.patch.object(build_site, "load_status", return_value={}),
            ):
                build_site.build()

            dated = json.loads((docs_data / "wyckoff" / "2026-12-29.json").read_text("utf-8"))
            latest = json.loads((docs_data / "latest.json").read_text("utf-8"))["wyckoff"]
            self.assertEqual(dated, latest)
            self.assertEqual(dated["paper_state"]["date"], "2026-12-28")
            self.assertEqual(dated["intraday_audit"]["date"], "2026-12-28")

    # ---------- FIX-25: frontend app.js date switching, loadSeq race, null/NaN formatting ----------
    def test_fix25_app_js_date_switch_and_null_nan_formatting(self) -> None:
        js_probe = r"""
const fs = require('fs');
const src = fs.readFileSync('docs/assets/app.js', 'utf8');

function makeEls() {
  const store = {};
  return new Proxy(store, {
    get(target, prop) {
      if (!target[prop]) target[prop] = { textContent: '', innerHTML: '', className: '', title: '', value: '', style: { display: '' } };
      return target[prop];
    }
  });
}

// Extract core logic safely inside an async harness
let capturedFetch = null;
const els = makeEls();
const noop = () => {};
const doc = {
  getElementById: (id) => els[id],
  querySelectorAll: () => [],
  addEventListener: noop,
};
const wrapper = src
  .replace("document.addEventListener('DOMContentLoaded', init);", "globalThis.__testApi = { state, fmt, fmtPct, fmtMoney, fmtSigned, renderKpis, renderOverview, renderWyckoff, renderBottom, renderWatchlist, renderAll, loadDate };")
  .replace("async function fetchJson(url) {", "async function fetchJson(url) { return globalThis.__fetchJson(url); } async function _unusedFetch(url) {");

globalThis.__fetchJson = async () => { throw new Error('unset'); };
const fn = new Function('document', 'window', 'Chart', wrapper);
fn(doc, {}, undefined);
const api = globalThis.__testApi;

// 1. NaN / Infinity / null formatting
for (const bad of [null, undefined, NaN, Infinity, -Infinity, 'NaN']) {
  if (api.fmt(bad) !== '-') throw new Error('fmt bad: ' + bad);
  if (api.fmtPct(bad) !== '-') throw new Error('fmtPct bad: ' + bad);
  if (api.fmtMoney(bad) !== '-') throw new Error('fmtMoney bad: ' + bad);
}

// 2. prev_total: null & delta_b5: null & historical paper_state isolation
api.state.manifest = {
  latest_dates: { wyckoff: '2026-12-29' },
  dates: { all: ['2026-12-29', '2026-12-28'], bottom: ['2026-12-28'], watchlist: ['2026-12-29'], wyckoff: ['2026-12-29', '2026-12-28'], liquidity: ['2026-12-29'] },
  data_health: {},
};
api.state.wyckoffNav = {
  paper_state: { nav: 1234567, return_pct: 23.45, position_count: 3, max_positions: 5, positions: [{ code: 'sh600000', name: 'LATEST_POS', shares: 100, cost: 10, close: 12, pnl_pct: 20, mv: 1200, days: 1, hold: 10, stop: 9 }] },
  nav_history: [{ date: '2026-12-28', nav: 1000000, cash: 1000000, ret_pct: 0.0 }],
};
api.state.selectedDate = '2026-12-28';
api.state.bottom = { date: '2026-12-28', total_capped: 55.0, prev_total: null, level: '观望', dimensions: {}, lights: {} };
api.state.watchlist = null;
api.state.liquidity = null;
api.state.wyckoff = {
  date: '2026-12-28',
  paper_state: null,
  scan: { version: 'v6', signals: [], breadth_4line: { pos1: 1, pos2: 2, pos3: 3, pos4: 4, breadth_ratio: 0.5, delta_b5: null, label: 'ok' } },
};
api.renderAll();

if (els.kpiBmSub.textContent.includes('+') || els.kpiBmSub.textContent.includes('null')) {
  throw new Error('prev_total:null bad render: ' + els.kpiBmSub.textContent);
}
if (els.wyAccountBox.innerHTML.includes('+null')) {
  throw new Error('delta_b5:null bad render: ' + els.wyAccountBox.innerHTML);
}
if (els.wyPositionsTable.innerHTML.includes('LATEST_POS')) {
  throw new Error('historical date leaked latest positions');
}
if (els.kpiWySub.textContent.includes('3/5')) {
  throw new Error('historical date leaked latest position_count: ' + els.kpiWySub.textContent);
}
if (els.kpiWlMain.textContent !== '-' || els.kpiLiqMain.textContent !== '-') {
  throw new Error('missing modules did not clear KPIs');
}

// 3. loadDate clears missing modules AND loadSeq prevents out-of-order overwrite
(async () => {
  const resolvers = {};
  globalThis.__fetchJson = (url) => new Promise((resolve) => { resolvers[url] = resolve; });
  api.state.watchlist = { date: '2026-12-29', items: [{ name: 'OLD_WL' }] };
  api.state.liquidity = { date: '2026-12-29', us: {}, cn: {} };

  const pSlow = api.loadDate('2026-12-28');
  const pFast = api.loadDate('2026-12-29');

  resolvers['data/watchlist/2026-12-29.json']({ date: '2026-12-29', items: [{ name: 'NEW_WL' }] });
  resolvers['data/wyckoff/2026-12-29.json']({ date: '2026-12-29', scan: { signals: [] } });
  resolvers['data/liquidity/2026-12-29.json']({ date: '2026-12-29', us: { overall_status: 'ok' }, cn: { overall_status: 'ok' } });
  await pFast;

  // Now resolve the older slower request
  resolvers['data/bottom/2026-12-28.json']({ date: '2026-12-28', total_capped: 40 });
  resolvers['data/wyckoff/2026-12-28.json']({ date: '2026-12-28', scan: { signals: [] } });
  await pSlow;

  if (api.state.selectedDate !== '2026-12-29' || api.state.watchlist?.items?.[0]?.name !== 'NEW_WL') {
    throw new Error('loadSeq race condition allowed stale response overwrite');
  }

  // Switch to 2026-12-28 cleanly -> watchlist and liquidity must become null
  globalThis.__fetchJson = async (url) => {
    if (url.includes('bottom/2026-12-28')) return { date: '2026-12-28', total_capped: 42, prev_total: null, level: '观望', dimensions: {}, lights: {} };
    if (url.includes('wyckoff/2026-12-28')) return { date: '2026-12-28', paper_state: null, scan: { signals: [] } };
    return null;
  };
  await api.loadDate('2026-12-28');
  if (api.state.watchlist !== null || api.state.liquidity !== null) {
    throw new Error('loadDate failed to clear missing modules');
  }
  console.log('NODE_FIX25_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(["node", "-e", js_probe], cwd=REPO_ROOT, capture_output=True, text=True, check=True)
        self.assertIn("NODE_FIX25_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)

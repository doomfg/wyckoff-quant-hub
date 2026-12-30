import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.watchlist import screen


def _base_stock(**overrides):
    s = {
        "code": "600183",
        "name": "生益科技",
        "type": "周期成长",
        "pe_low": 15,
        "pe_high": 18,
        "normal_profit_yi": 65.0,
        "target_div_yield_pct": 3.0,
        "est_payout_pct": 60.0,
        "note": "正常化测试",
    }
    s.update(overrides)
    return s


def _base_inputs():
    qq = {"price": 56.0, "chg_pct": 1.2, "pe_ttm": 18.0, "pb": 3.2, "mcap_yi": 1360.0}
    income = {
        "ok": True,
        "deduct": {
            "2026-09-30": 63.0,
            "2025-12-31": 31.7,
            "2025-09-30": 23.8,
            "2024-12-31": 16.8,
            "2023-12-31": 10.9,
        },
        "parent": {
            "2025-12-31": 33.4,
            "2024-12-31": 18.0,
            "2023-12-31": 12.0,
        },
        "revenue": {
            "2026-09-30": 250.0,
            "2025-09-30": 155.0,
        },
    }
    balance = {"ok": True, "debt_ratio_pct": 42.0, "cash_yi": 50.0, "current_ratio": 1.6}
    cashflow = {
        "ok": True,
        "fy_ocf": {2025: 52.0, 2024: 28.0, 2023: 20.0},
        "fy_capex": {2025: 20.0, 2024: 10.0, 2023: 8.0},
        "fy_fcf": {2025: 32.0, 2024: 18.0, 2023: 12.0},
        "fy_fincf": {2025: -25.0, 2024: -15.0, 2023: -10.0},
    }
    cpd = {"ok": True, "roe_pct": 21.2, "roe_year": 2025, "gross_margin_pct": 35.4}
    div_info = {
        "ok": True,
        "latest_complete_year": 2025,
        "fy_div_cash_yi": 29.15,
        "dividend_years": 10,
        "div_3y_cash_yi": 50.0,
        "div_5y_cash_yi": 70.0,
        "ttm_cash_yi": 20.0,
        "by_year_cash_yi": {2025: 29.15, 2024: 12.0, 2023: 8.85},
    }
    refi_info = {"ok": True, "refi_5y_yi": 0.0, "events": []}
    wy = {"available": True, "stage": "区间震荡", "rs_ok": True, "dist_veto": False}
    return qq, income, balance, cashflow, cpd, div_info, refi_info, wy


class TestWatchlistV21(unittest.TestCase):
    def test_config_loads_and_separates_paused(self):
        with open(ROOT / "config" / "watchlist_tech.json", encoding="utf-8") as fp:
            cfg = json.load(fp)
        self.assertEqual(cfg["version"], "2.1")
        self.assertEqual(cfg["rules"]["dual_anchor_mode"], "pe_primary")
        self.assertEqual(len(cfg["stocks"]), 11)
        self.assertEqual(len(cfg["paused_stocks"]), 1)
        self.assertEqual(cfg["paused_stocks"][0]["code"], "300327")

    def test_parse_dividend_rows_ignores_interim_only_and_is_split_invariant(self):
        # 300033 Tonghuashun style: 2026 interim + 2025 annual (10转4派51元) + 2025 interim + unapproved proposal
        rows = [
            {
                "REPORT_DATE": "2026-06-30 00:00:00",
                "PRETAX_BONUS_RMB": 2.0,
                "ASSIGN_PROGRESS": "实施分配",
                "EX_DIVIDEND_DATE": "2026-09-23 00:00:00",
                "TOTAL_SHARES": 752640000,
            },
            {
                "REPORT_DATE": "2025-12-31 00:00:00",
                "PRETAX_BONUS_RMB": 51.0,
                "BONUS_IT_RATIO": 4,
                "ASSIGN_PROGRESS": "实施分配",
                "EX_DIVIDEND_DATE": "2026-04-10 00:00:00",
                "TOTAL_SHARES": 537600000,
            },
            {
                "REPORT_DATE": "2025-06-30 00:00:00",
                "PRETAX_BONUS_RMB": 1.0,
                "ASSIGN_PROGRESS": "实施分配",
                "EX_DIVIDEND_DATE": "2025-09-23 00:00:00",
                "TOTAL_SHARES": 537600000,
            },
            {
                "REPORT_DATE": "2026-09-30 00:00:00",
                "PRETAX_BONUS_RMB": 10.0,
                "ASSIGN_PROGRESS": "董事会决议通过",
                "EX_DIVIDEND_DATE": "",
                "TOTAL_SHARES": 752640000,
            },
            {
                "REPORT_DATE": "2024-12-31 00:00:00",
                "PRETAX_BONUS_RMB": 30.0,
                "ASSIGN_PROGRESS": "实施分配",
                "EX_DIVIDEND_DATE": "2025-03-28 00:00:00",
                "TOTAL_SHARES": 537600000,
            },
        ]
        parsed = screen.parse_dividend_rows(rows, ref_date_str="2026-12-30", latest_fy_income_year=2025)
        self.assertEqual(parsed["latest_complete_year"], 2025)
        # Exact FY2025 total cash: (5.1 + 0.1) * 5.376亿 = 27.9552亿
        self.assertAlmostEqual(parsed["fy_div_cash_yi"], 27.9552, places=3)
        self.assertEqual(parsed["dividend_years"], 2)
        # TTM (2025-12-30..2026-12-30): 2025 annual (27.4176) + 2026 interim (1.50528)
        self.assertAlmostEqual(parsed["ttm_cash_yi"], 28.9229, places=3)
        self.assertAlmostEqual(parsed["next_yr_interim_cash_yi"], 1.5053, places=3)

    def test_est_override_auto_expires_on_full_year_actual(self):
        s = _base_stock(code="300458", name="全志科技", type="成长", pe_low=35, pe_high=45, normal_profit_yi=None)
        qq, inc, bal, cf, cpd, div_i, refi, wy = _base_inputs()
        # Case 1: Only 2026-09-30 available -> override applies
        inc_q3 = dict(inc, deduct={"2026-09-30": 6.2, "2025-09-30": 2.46, "2025-12-31": 2.31})
        r1 = screen.evaluate_stock(s, qq, inc_q3, bal, cf, cpd, div_i, refi, wy, screen.DEFAULT_RULES, 2026, {"300458": 7.8})
        self.assertEqual(r1["est_profit_yi"], 7.8)
        self.assertEqual(r1["est_source"], "人工修正(2026E)")
        self.assertFalse(r1["stale_override"])

        # Case 2: 2026-12-31 actual published -> override ignored and flagged stale
        inc_fy = dict(inc, deduct={"2026-12-31": 9.12, "2025-12-31": 2.31})
        r2 = screen.evaluate_stock(s, qq, inc_fy, bal, cf, cpd, div_i, refi, wy, screen.DEFAULT_RULES, 2026, {"300458": 7.8})
        self.assertAlmostEqual(r2["est_profit_yi"], 9.12)
        self.assertEqual(r2["est_source"], "FY2026实绩")
        self.assertTrue(r2["stale_override"])
        self.assertIn("待清override", r2["flags"])

    def test_dual_anchor_modes(self):
        # 1A default pe_primary never moves buy price even if div_buy is higher or lower
        self.assertAlmostEqual(screen.dual_anchor_buy(30.0, 40.0, "成熟", mode="pe_primary"), 30.0)
        self.assertAlmostEqual(screen.dual_anchor_buy(30.0, 20.0, "成熟", mode="pe_primary"), 30.0)
        # conservative_min
        self.assertAlmostEqual(screen.dual_anchor_buy(30.0, 20.0, "周期成长", mode="conservative_min"), 20.0)
        self.assertAlmostEqual(screen.dual_anchor_buy(30.0, 40.0, "周期成长", mode="conservative_min"), 30.0)
        # blend_capped never exceeds pe_buy
        self.assertAlmostEqual(screen.dual_anchor_buy(30.0, 40.0, "成熟", mode="blend_capped", pe_w=0.7, div_w=0.3), 30.0)
        self.assertAlmostEqual(screen.dual_anchor_buy(30.0, 20.0, "成熟", mode="blend_capped", pe_w=0.7, div_w=0.3), 27.0)

    def test_cyclical_rebound_peg_cap(self):
        s = _base_stock(code="300458", name="全志科技", type="成长", pe_low=35, pe_high=45, normal_profit_yi=None)
        qq, inc, bal, cf, cpd, div_i, refi, wy = _base_inputs()
        qq = dict(qq, price=24.5, mcap_yi=243.4, pb=6.6)
        inc = {
            "ok": True,
            "deduct": {"2026-09-30": 6.2, "2025-12-31": 2.31, "2025-09-30": 2.46, "2024-12-31": 1.16, "2023-12-31": 0.07},
            "parent": {"2025-12-31": 2.62},
            "revenue": {"2026-09-30": 129.5, "2025-09-30": 100.0},
        }
        r = screen.evaluate_stock(s, qq, inc, bal, cf, cpd, div_i, refi, wy, screen.DEFAULT_RULES, 2026, {"300458": 7.8})
        self.assertGreater(r["est_yoy_pct"], 200.0)
        self.assertLessEqual(r["eff_growth_pct"], 45.0)
        self.assertIn("周期反弹", r["flags"])
        self.assertGreater(r["peg"], 0.6)

    def test_quality_gates_roe_fcf_and_refinancing(self):
        s = _base_stock(code="300327", name="中颖电子", type="成长", pe_low=25, pe_high=30, normal_profit_yi=None)
        qq, inc, bal, cf, cpd, div_i, refi, wy = _base_inputs()
        cpd = {"ok": True, "roe_pct": 3.4, "roe_year": 2025, "gross_margin_pct": 31.0}
        cf = {"ok": True, "fy_ocf": {2025: 0.5, 2024: 0.5, 2023: 0.5}, "fy_capex": {2025: 0.4, 2024: 0.4, 2023: 0.4}, "fy_fcf": {2025: 0.1, 2024: 0.1, 2023: 0.1}, "fy_fincf": {}}
        div_i = {
            "ok": True,
            "latest_complete_year": 2025,
            "fy_div_cash_yi": 0.34,
            "dividend_years": 10,
            "div_3y_cash_yi": 1.0,
            "div_5y_cash_yi": 2.0,
            "ttm_cash_yi": 0.34,
            "by_year_cash_yi": {2025: 0.34, 2024: 0.33, 2023: 0.33},
        }
        refi = {"ok": True, "refi_5y_yi": 9.91, "events": [{"type": "增发", "date": "2026-10-12", "amount_yi": 9.91}]}
        r = screen.evaluate_stock(s, qq, inc, bal, cf, cpd, div_i, refi, wy, screen.DEFAULT_RULES, None, {})
        self.assertFalse(r["gate_pass"])
        joined = " | ".join(r["gate_reasons"])
        self.assertIn("ROE 3.4%", joined)
        self.assertIn("3年FCF覆盖", joined)
        self.assertIn("再融资9.9亿", joined)

    def test_wyckoff_dual_axis_and_tiered_ranking(self):
        self.assertEqual(screen.derive_action("买入区", "左侧下跌", True)[0], "左侧观察(禁重仓)")
        self.assertEqual(screen.derive_action("买入区", "右侧起涨", True)[0], "右侧击球")
        self.assertEqual(screen.derive_action("重仓区", "派发预警", True)[0], "派发预警")
        self.assertEqual(screen.derive_action("偏高", "右侧多头", True)[0], "等回调")

        # High-score expensive stock must NOT outrank watch-zone non-vetoed stock
        items = [
            {"code": "A", "rank_tier": 3, "score_total": 95.0, "dist_to_buy_pct": 25.0},
            {"code": "B", "rank_tier": 2, "score_total": 62.0, "dist_to_buy_pct": 12.0},
            {"code": "C", "rank_tier": 1, "score_total": 58.0, "dist_to_buy_pct": -5.0},
        ]
        screen.sort_active_items(items)
        self.assertEqual([x["code"] for x in items], ["C", "B", "A"])
        self.assertEqual([x["priority"] for x in items], [1, 2, 3])

    def test_normal_profit_metric_display_and_legacy_schema(self):
        s = _base_stock()
        qq, inc, bal, cf, cpd, div_i, refi, wy = _base_inputs()
        row = screen.evaluate_stock(s, qq, inc, bal, cf, cpd, div_i, refi, wy, screen.DEFAULT_RULES, None, {})
        self.assertIsNotNone(row)
        self.assertIn("正常化PE", row["val_metric"])
        self.assertIn("2026E", row["val_metric"])
        self.assertEqual(row["heavy_discount"], 0.86)
        self.assertTrue(row["gate_pass"])
        for k in (
            "code", "symbol", "name", "type", "price", "chg_pct", "mcap_yi",
            "pe_ttm", "pb", "est_year", "est_profit_yi", "est_source", "fwd_pe",
            "val_metric", "buy_price", "heavy_price", "watch_high",
            "dist_to_buy_pct", "range_low", "range_high", "range_label", "zone", "note",
        ):
            self.assertIn(k, row)


if __name__ == "__main__":
    unittest.main()

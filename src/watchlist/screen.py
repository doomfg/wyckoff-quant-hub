#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""高分红科技股估值与威科夫时机监控 v2.1

特性（向后兼容 v1.0 CLI/输出路径/核心 JSON 字段）：
- 主锚估值（pe_primary，1A）：PE/正常化 PE 为主买点锚；股息率买点作为独立安全垫展示，绝不反向抬高买点
- 股票池分层：主池 stocks 与暂缓观察池 paused_stocks 隔离（300327 中颖电子移出主排序）
- 实证可用东财接口：
  * RPT_DMSK_FN_INCOME（扣非/归母净利/营收）
  * RPT_DMSK_FN_BALANCE（资产负债率/货币资金/流动比率）
  * RPT_DMSK_FN_CASHFLOW（经营现金流/资本开支/自由现金流/筹资现金流）
  * RPT_LICO_FN_CPD（加权 ROE/毛利率，按 REPORTDATE 排序）
  * RPT_SHAREBONUS_DET（送转股本免疫的精确派现总额与完整年度股息率）
  * RPT_SEO_DETAIL + RPT_BOND_CB_LIST（近 5 年股权再融资与可转债核验）
- 过期 override 自动失效保护：目标年正式年报（12-31）公布后自动忽略人工预测并标黄告警
- 防周期失真 PEG：有效增速受 45% 封顶及营收增速确认约束，单年高弹性标注“周期反弹”
- 零成本复用本地威科夫 v6 引擎（MA20/60/200、DistVeto、RS_60、A/B1 起涨、地量黄金坑）
- 估值区 × 威科夫时机双轴行动建议 + 三梯队分层排序 + data_health 健康上报
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import atomic_write_json, atomic_write_text, should_update_latest
from src.common.tz import sh_timestamp, sh_today, sh_today_str

CONFIG_PATH = REPO_ROOT / "config" / "watchlist_tech.json"
OUT_DIR = REPO_ROOT / "data" / "watchlist"
H = {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}

DEFAULT_RULES: dict[str, Any] = {
    "dual_anchor_mode": "pe_primary",
    "dual_anchor_pe_weight": 0.7,
    "dual_anchor_div_weight": 0.3,
    "score_weights": {"valuation": 0.45, "quality": 0.30, "trend": 0.25},
    "max_debt_ratio_pct": 65.0,
    "min_positive_profit_years": 3,
    "min_dividend_years": 3,
    "min_fcf_div_cover_3y": 0.8,
    "max_equity_refi_to_div_5y": 1.0,
    "peg_growth_cap_pct": 45.0,
    "cyclical_yoy_flag_pct": 60.0,
    "by_type": {
        "成熟": {
            "heavy_discount": 0.90,
            "target_div_yield_pct": 3.5,
            "min_payout_pct": 40.0,
            "min_roe_pct": 12.0,
            "min_yoy_pct": 0.0,
        },
        "周期成长": {
            "heavy_discount": 0.86,
            "target_div_yield_pct": 3.0,
            "min_payout_pct": 30.0,
            "min_roe_pct": 12.0,
            "min_yoy_pct": -5.0,
        },
        "成长": {
            "heavy_discount": 0.82,
            "target_div_yield_pct": 1.2,
            "min_payout_pct": 20.0,
            "min_roe_pct": 10.0,
            "min_yoy_pct": 10.0,
        },
        "PB": {
            "heavy_discount": 0.85,
            "target_div_yield_pct": 2.5,
            "min_payout_pct": 20.0,
            "min_roe_pct": 6.0,
            "min_yoy_pct": 0.0,
        },
    },
}


def exchange_prefix(code: str) -> str:
    if code.startswith("6"):
        return "sh"
    if code.startswith(("0", "3")):
        return "sz"
    if code.startswith(("4", "8", "9")):
        return "bj"
    return "sz"


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _parse_date(s: str | None) -> date | None:
    if not s or len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def fetch(url: str, retries: int = 3, encoding: str = "utf-8-sig") -> str | None:
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=20) as r:
                b = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    b = gzip.decompress(b)
                return b.decode(encoding, "ignore")
        except Exception:
            time.sleep(0.4 * (attempt + 1))
    return None


def fetch_json_paginated(
    base_url: str,
    page_size: int = 100,
    max_pages: int = 5,
    retries: int = 2,
    allow_empty: bool = True,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Fetch paginated Eastmoney datacenter-web JSON until all rows retrieved or max_pages hit."""
    all_rows: list[dict[str, Any]] = []
    for page in range(1, max(1, max_pages) + 1):
        sep = "&" if "?" in base_url else "?"
        url = f"{base_url}{sep}pageSize={page_size}&pageNumber={page}"
        text = fetch(url, retries=retries, encoding="utf-8-sig")
        if not text:
            if page == 1:
                return [], False, "network_or_empty_response"
            return all_rows, False, f"page_{page}_network_error"
        try:
            d = json.loads(text)
        except Exception as exc:
            if page == 1:
                return [], False, f"json_error:{exc}"
            return all_rows, False, f"page_{page}_json_error:{exc}"
        em_code = d.get("code")
        if em_code == 9201 and allow_empty:
            return all_rows, True, None
        if em_code != 0:
            if page == 1:
                return [], False, f"code={em_code} msg={d.get('message')}"
            return all_rows, False, f"page_{page}_code={em_code}"
        res = d.get("result") or {}
        rows = res.get("data") or []
        all_rows.extend(rows)
        pages = int(res.get("pages") or 0)
        if len(rows) < page_size or (pages > 0 and page >= pages):
            break
    return all_rows, True, None


def fetch_json(
    url: str,
    retries: int = 2,
    allow_empty: bool = False,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Fetch Eastmoney datacenter-web JSON with explicit status code checking."""
    text = fetch(url, retries=retries, encoding="utf-8-sig")
    if not text:
        return [], False, "network_or_empty_response"
    try:
        d = json.loads(text)
    except Exception as exc:
        return [], False, f"json_error:{exc}"
    em_code = d.get("code")
    if em_code == 0:
        rows = (d.get("result") or {}).get("data") or []
        return rows, True, None
    if allow_empty and em_code == 9201:
        return [], True, None
    return [], False, f"code={em_code} msg={d.get('message')}"


def fetch_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    if not codes:
        return {}
    q = ",".join(exchange_prefix(c) + c for c in codes)
    # Tencent qt.gtimg.cn returns GBK-encoded names.
    t = fetch("https://qt.gtimg.cn/q=" + q, encoding="gbk") or ""
    out: dict[str, dict[str, Any]] = {}
    for line in t.strip().split(";"):
        if "=" not in line:
            continue
        v = line.split("=", 1)[1].strip('"').split("~")
        if len(v) < 50:
            continue
        price = _to_float(v[3])
        if price is None or price <= 0:
            continue
        out[v[2]] = {
            "name": v[1],
            "price": price,
            "chg_pct": _to_float(v[32]) or 0.0,
            "pe_ttm": _to_float(v[39]) or 0.0,
            "pb": _to_float(v[46]) or 0.0,
            "mcap_yi": _to_float(v[45]) or 0.0,
            "trade_time": v[30][:8] if len(v[30]) >= 8 else "",
        }
    return out


def fetch_income_history(code: str) -> dict[str, Any]:
    """Fetch deduct/parent net profit and total revenue (in 亿元)."""
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_DMSK_FN_INCOME"
        "&columns=REPORT_DATE,PARENT_NETPROFIT,DEDUCT_PARENT_NETPROFIT,TOTAL_OPERATE_INCOME"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&pageSize=24&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
    )
    rows, ok, err = fetch_json(u)
    deduct: dict[str, float] = {}
    parent: dict[str, float] = {}
    revenue: dict[str, float] = {}
    for x in rows:
        rd = (x.get("REPORT_DATE") or "")[:10]
        if not rd:
            continue
        dv = _to_float(x.get("DEDUCT_PARENT_NETPROFIT"))
        pv = _to_float(x.get("PARENT_NETPROFIT"))
        rv = _to_float(x.get("TOTAL_OPERATE_INCOME"))
        if dv is not None:
            deduct[rd] = dv / 1e8
        if pv is not None:
            parent[rd] = pv / 1e8
        if rv is not None:
            revenue[rd] = rv / 1e8
    return {"ok": ok, "deduct": deduct, "parent": parent, "revenue": revenue, "err": err}


def fetch_balance_latest(code: str) -> dict[str, Any]:
    """Fetch latest balance-sheet debt ratio, cash, liabilities, and current ratio."""
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_DMSK_FN_BALANCE"
        "&columns=REPORT_DATE,DEBT_ASSET_RATIO,MONETARYFUNDS,TOTAL_EQUITY,TOTAL_LIABILITIES,CURRENT_RATIO"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&pageSize=4&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
    )
    rows, ok, err = fetch_json(u)
    if not ok or not rows:
        return {
            "ok": ok,
            "report_date": None,
            "debt_ratio_pct": None,
            "cash_yi": None,
            "liab_yi": None,
            "current_ratio": None,
            "err": err,
        }
    latest = rows[0]
    cash = _to_float(latest.get("MONETARYFUNDS"))
    liab = _to_float(latest.get("TOTAL_LIABILITIES"))
    return {
        "ok": True,
        "report_date": (latest.get("REPORT_DATE") or "")[:10] or None,
        "debt_ratio_pct": _to_float(latest.get("DEBT_ASSET_RATIO")),
        "cash_yi": round(cash / 1e8, 2) if cash is not None else None,
        "liab_yi": round(liab / 1e8, 2) if liab is not None else None,
        "current_ratio": _to_float(latest.get("CURRENT_RATIO")),
        "err": None,
    }


def fetch_cashflow_history(code: str) -> dict[str, Any]:
    """Fetch full-year OCF, CapEx, FCF (=OCF-CapEx), and financing CF (in 亿元)."""
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_DMSK_FN_CASHFLOW"
        "&columns=REPORT_DATE,NETCASH_OPERATE,CONSTRUCT_LONG_ASSET,NETCASH_FINANCE"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&pageSize=20&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
    )
    rows, ok, err = fetch_json(u)
    fy_ocf: dict[int, float] = {}
    fy_capex: dict[int, float] = {}
    fy_fcf: dict[int, float] = {}
    fy_fincf: dict[int, float] = {}
    for x in rows:
        rd = (x.get("REPORT_DATE") or "")[:10]
        if len(rd) < 10 or rd[5:10] != "12-31":
            continue
        yr = int(rd[:4])
        ocf = _to_float(x.get("NETCASH_OPERATE"))
        cap = _to_float(x.get("CONSTRUCT_LONG_ASSET"))
        fin = _to_float(x.get("NETCASH_FINANCE"))
        if ocf is not None:
            fy_ocf[yr] = ocf / 1e8
        if cap is not None:
            fy_capex[yr] = cap / 1e8
        if ocf is not None:
            fy_fcf[yr] = (ocf - (cap or 0.0)) / 1e8
        if fin is not None:
            fy_fincf[yr] = fin / 1e8
    return {
        "ok": ok,
        "fy_ocf": fy_ocf,
        "fy_capex": fy_capex,
        "fy_fcf": fy_fcf,
        "fy_fincf": fy_fincf,
        "err": err,
    }


def fetch_cpd_indicators(code: str) -> dict[str, Any]:
    """Fetch weighted ROE and gross margin from RPT_LICO_FN_CPD (sorted by REPORTDATE)."""
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_LICO_FN_CPD"
        "&columns=REPORTDATE,WEIGHTAVG_ROE,XSMLL,YSTZ,SJLTZ"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&pageSize=8&pageNumber=1&sortColumns=REPORTDATE&sortTypes=-1"
    )
    rows, ok, err = fetch_json(u)
    if not ok or not rows:
        return {
            "ok": ok,
            "report_date": None,
            "roe_pct": None,
            "roe_year": None,
            "gross_margin_pct": None,
            "err": err,
        }
    latest = rows[0]
    fy_row = next((r for r in rows if (r.get("REPORTDATE") or "")[5:10] == "12-31"), latest)
    fy_rd = (fy_row.get("REPORTDATE") or "")[:10]
    return {
        "ok": True,
        "report_date": (latest.get("REPORTDATE") or "")[:10] or None,
        "roe_pct": _to_float(fy_row.get("WEIGHTAVG_ROE")),
        "roe_year": int(fy_rd[:4]) if len(fy_rd) >= 4 and fy_rd[:4].isdigit() else None,
        "gross_margin_pct": _to_float(latest.get("XSMLL")),
        "err": None,
    }


def parse_dividend_rows(
    rows: list[dict[str, Any]],
    ref_date_str: str,
    latest_fy_income_year: int | None = None,
) -> dict[str, Any]:
    """Parse RPT_SHAREBONUS_DET rows into split-invariant cash payout stats (亿元)."""
    ref_dt = _parse_date(ref_date_str) or sh_today()
    ttm_start = ref_dt - timedelta(days=365)

    by_year_cash_yi: dict[int, float] = {}
    has_annual: dict[int, bool] = {}
    ttm_cash_yi = 0.0

    # Deduplicate rows by (REPORT_DATE, PRETAX_BONUS_RMB), preferring "实施分配" over "股东大会通过" (FIX-49)
    deduped: dict[tuple[str, float], dict[str, Any]] = {}
    for r in rows:
        prog = (r.get("ASSIGN_PROGRESS") or "").strip()
        if prog not in ("实施分配", "股东大会通过"):
            continue
        bonus10 = _to_float(r.get("PRETAX_BONUS_RMB"))
        shares = _to_float(r.get("TOTAL_SHARES"))
        rd = (r.get("REPORT_DATE") or "")[:10]
        if bonus10 is None or bonus10 <= 0 or shares is None or shares <= 0 or len(rd) < 10:
            continue
        key = (rd, round(bonus10, 6))
        prev = deduped.get(key)
        if prev is None or (prev.get("ASSIGN_PROGRESS") or "").strip() != "实施分配" and prog == "实施分配":
            deduped[key] = r

    for r in deduped.values():
        prog = (r.get("ASSIGN_PROGRESS") or "").strip()
        bonus10 = _to_float(r.get("PRETAX_BONUS_RMB"))
        shares = _to_float(r.get("TOTAL_SHARES"))
        rd = (r.get("REPORT_DATE") or "")[:10]
        assert bonus10 is not None and shares is not None
        yr = int(rd[:4])
        cash_yi = (bonus10 / 10.0) * shares / 1e8
        by_year_cash_yi[yr] = by_year_cash_yi.get(yr, 0.0) + cash_yi
        if rd[5:10] == "12-31":
            has_annual[yr] = True

        ex_dt = _parse_date(r.get("EX_DIVIDEND_DATE"))
        if prog == "实施分配" and ex_dt is not None and ttm_start <= ex_dt <= ref_dt:
            ttm_cash_yi += cash_yi

    if not by_year_cash_yi:
        return {
            "latest_complete_year": None,
            "fy_div_cash_yi": None,
            "dividend_years": 0,
            "div_3y_cash_yi": 0.0,
            "div_5y_cash_yi": 0.0,
            "ttm_cash_yi": 0.0,
            "next_yr_interim_cash_yi": 0.0,
            "by_year_cash_yi": {},
        }

    annual_years = [y for y, flag in has_annual.items() if flag]
    if annual_years:
        if latest_fy_income_year is not None:
            eligible = [y for y in annual_years if y <= latest_fy_income_year]
            latest_complete_year = max(eligible) if eligible else max(annual_years)
        else:
            latest_complete_year = max(annual_years)
    else:
        latest_complete_year = max(by_year_cash_yi.keys())

    streak = 0
    y = latest_complete_year
    while by_year_cash_yi.get(y, 0.0) > 0:
        streak += 1
        y -= 1

    div_3y = sum(by_year_cash_yi.get(yy, 0.0) for yy in range(latest_complete_year - 2, latest_complete_year + 1))
    div_5y = sum(by_year_cash_yi.get(yy, 0.0) for yy in range(latest_complete_year - 4, latest_complete_year + 1))
    next_interim = sum(val for yy, val in by_year_cash_yi.items() if yy > latest_complete_year)

    return {
        "latest_complete_year": latest_complete_year,
        "fy_div_cash_yi": round(by_year_cash_yi[latest_complete_year], 4),
        "dividend_years": streak,
        "div_3y_cash_yi": round(div_3y, 4),
        "div_5y_cash_yi": round(div_5y, 4),
        "ttm_cash_yi": round(ttm_cash_yi, 4),
        "next_yr_interim_cash_yi": round(next_interim, 4),
        "by_year_cash_yi": {k: round(v, 4) for k, v in sorted(by_year_cash_yi.items(), reverse=True)},
    }


def fetch_dividend_history(code: str, ref_date_str: str) -> dict[str, Any]:
    """Fetch cash dividend records from RPT_SHAREBONUS_DET with pagination."""
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_SHAREBONUS_DET"
        "&columns=REPORT_DATE,PRETAX_BONUS_RMB,BONUS_IT_RATIO,ASSIGN_PROGRESS,EX_DIVIDEND_DATE,TOTAL_SHARES"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&sortColumns=REPORT_DATE&sortTypes=-1"
    )
    rows, ok, err = fetch_json_paginated(u, page_size=100, max_pages=5, allow_empty=True)
    if not ok:
        return {"ok": False, "err": err, "raw_rows": []}
    parsed = parse_dividend_rows(rows, ref_date_str)
    parsed["ok"] = True
    parsed["err"] = None
    parsed["raw_rows"] = rows
    return parsed


def _norm_to_yi(raw: float | None) -> float:
    if raw is None or not math.isfinite(raw) or raw <= 0:
        return 0.0
    return raw / 1e8 if raw > 1e4 else raw


_REFI_EXCLUDE_RE = re.compile(r"未实施|终止|失效|否决|预案|撤回|停止")


def _is_implemented_refi(row: dict[str, Any]) -> bool:
    for key in ("ISSUE_PROGRESS", "PROGRESS", "PLAN_PROGRESS", "PROCESS", "STATE", "ASSIGN_PROGRESS"):
        val = str(row.get(key) or "").strip()
        if val and _REFI_EXCLUDE_RE.search(val):
            return False
    return True


def fetch_refinancing_5y(code: str, ref_year: int) -> dict[str, Any]:
    """Fetch 5-year implemented equity refinancing (SEO) and convertible bonds (CB) in 亿元."""
    lo_yr = ref_year - 4
    u_seo = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_SEO_DETAIL&columns=ALL"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&sortColumns=ISSUE_DATE&sortTypes=-1"
    )
    u_cb = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_BOND_CB_LIST&columns=ALL"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&sortColumns=VALUE_DATE&sortTypes=-1"
    )
    seo_rows, ok_seo, err_seo = fetch_json_paginated(u_seo, page_size=50, max_pages=5, allow_empty=True)
    cb_rows, ok_cb, err_cb = fetch_json_paginated(u_cb, page_size=50, max_pages=5, allow_empty=True)
    events: list[dict[str, Any]] = []
    total_yi = 0.0

    for x in seo_rows:
        if not _is_implemented_refi(x):
            continue
        dt_s = (x.get("ISSUE_DATE") or x.get("LISTING_DATE") or "")[:10]
        if len(dt_s) < 4 or not dt_s[:4].isdigit():
            continue
        yr = int(dt_s[:4])
        if lo_yr <= yr <= ref_year:
            amt = _norm_to_yi(_to_float(x.get("TOTAL_RAISE_FUNDS")))
            if amt > 0:
                total_yi += amt
                events.append({"type": "增发", "date": dt_s, "amount_yi": round(amt, 2)})

    for x in cb_rows:
        if not _is_implemented_refi(x):
            continue
        dt_s = (x.get("VALUE_DATE") or x.get("PUBLIC_START_DATE") or "")[:10]
        if len(dt_s) < 4 or not dt_s[:4].isdigit():
            continue
        yr = int(dt_s[:4])
        if lo_yr <= yr <= ref_year:
            amt = _norm_to_yi(_to_float(x.get("ACTUAL_ISSUE_SCALE")))
            if amt > 0:
                total_yi += amt
                events.append({"type": "可转债", "date": dt_s, "amount_yi": round(amt, 2)})

    ok = ok_seo and ok_cb
    errs = [e for e in (err_seo, err_cb) if e]
    return {
        "ok": ok,
        "refi_5y_yi": round(total_yi, 2),
        "events": events,
        "err": "; ".join(errs) if errs else None,
    }


def fetch_stock_bundle(code: str, ref_date_str: str) -> dict[str, Any]:
    ref_year = int(ref_date_str[:4])
    return {
        "code": code,
        "income": fetch_income_history(code),
        "balance": fetch_balance_latest(code),
        "cashflow": fetch_cashflow_history(code),
        "cpd": fetch_cpd_indicators(code),
        "dividend": fetch_dividend_history(code, ref_date_str),
        "refi": fetch_refinancing_5y(code, ref_year),
    }


def dynamic_annualize(reports: dict[str, float]) -> tuple[float | None, int | None, str, bool]:
    """Infer full-year deduct profit dynamically.

    Returns (est_profit_yi, est_year, source_label, is_full_year_actual).
    """
    if not reports:
        return None, None, "无财务数据", False
    dates = sorted(reports.keys(), reverse=True)
    latest_rd = dates[0]
    latest_yr = int(latest_rd[:4])
    latest_md = latest_rd[5:]
    if latest_md == "12-31":
        return reports[latest_rd], latest_yr, f"FY{latest_yr}实绩", True
    prev_fy = f"{latest_yr - 1}-12-31"
    prev_same = f"{latest_yr - 1}-{latest_md}"
    if prev_fy in reports and prev_same in reports and reports[prev_same] > 0:
        est = reports[latest_rd] * reports[prev_fy] / reports[prev_same]
        return est, latest_yr, f"按{latest_rd}同比年化", False
    months = {"03-31": 3, "06-30": 6, "09-30": 9}.get(latest_md)
    if months and reports[latest_rd] > 0:
        return reports[latest_rd] * 12 / months, latest_yr, f"按{latest_rd}线性年化", False
    return None, latest_yr, "同比基数失真/不足", False


def compute_profit_stats(
    deduct_map: dict[str, float],
    revenue_map: dict[str, float],
    est_year: int,
    est_profit: float | None,
) -> dict[str, Any]:
    """Compute consecutive positive profit years, est YoY %, and latest revenue YoY %."""
    fy_map = {int(rd[:4]): val for rd, val in deduct_map.items() if rd[5:10] == "12-31"}
    positive_years = 0
    latest_fy_yr = max(fy_map.keys()) if fy_map else None
    if latest_fy_yr is not None:
        y = latest_fy_yr
        while y in fy_map and fy_map[y] > 0:
            positive_years += 1
            y -= 1

    prev_fy = fy_map.get(est_year - 1)
    est_yoy_pct = None
    if est_profit is not None and prev_fy is not None and prev_fy > 0:
        est_yoy_pct = round((est_profit / prev_fy - 1.0) * 100.0, 1)

    rev_yoy_pct = None
    if revenue_map:
        latest_rd = max(revenue_map.keys())
        prev_same = f"{int(latest_rd[:4]) - 1}-{latest_rd[5:]}"
        cur_rev = revenue_map.get(latest_rd)
        prev_rev = revenue_map.get(prev_same)
        if cur_rev is not None and prev_rev is not None and prev_rev > 0:
            rev_yoy_pct = round((cur_rev / prev_rev - 1.0) * 100.0, 1)

    return {
        "latest_fy_year": latest_fy_yr,
        "positive_profit_years": positive_years,
        "prev_fy_profit_yi": round(prev_fy, 2) if prev_fy is not None else None,
        "est_yoy_pct": est_yoy_pct,
        "rev_yoy_pct": rev_yoy_pct,
    }


def compute_effective_growth(
    est_yoy_pct: float | None,
    rev_yoy_pct: float | None,
    cap_pct: float = 45.0,
) -> float | None:
    """Cap extreme cyclical-trough profit rebounds and cross-check against revenue growth."""
    if est_yoy_pct is None:
        return None
    if est_yoy_pct <= 0:
        return round(est_yoy_pct, 1)
    eff = min(est_yoy_pct, cap_pct)
    if rev_yoy_pct is not None and rev_yoy_pct > 0:
        rev_bound = max(rev_yoy_pct * 1.5, rev_yoy_pct + 10.0)
        eff = min(eff, rev_bound)
    return round(eff, 1)


def clamp(val: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, val))


def dual_anchor_buy(
    pe_buy: float,
    div_buy: float | None,
    typ: str,
    mode: str = "pe_primary",
    pe_w: float = 0.7,
    div_w: float = 0.3,
) -> float:
    """Compute primary buy price.

    Modes:
    - pe_primary (1A default): PE / normalized PE is sole buy anchor; div_buy is reference only.
    - conservative_min: min(pe_buy, div_buy) for mature / cyclical-growth stocks.
    - blend_capped: weighted blend capped at pe_buy so dividend anchor never raises buy price.
    """
    if mode == "pe_primary" or typ not in ("成熟", "周期成长") or div_buy is None or div_buy <= 0:
        return pe_buy
    if mode == "conservative_min":
        return min(pe_buy, div_buy)
    if mode == "blend_capped":
        total_w = pe_w + div_w
        if total_w <= 0:
            return pe_buy
        blended = (pe_buy * pe_w + div_buy * div_w) / total_w
        return min(pe_buy, blended)
    return pe_buy


def compute_wyckoff_context(
    codes: list[str],
    target_date: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Reuse local market CSVs and Wyckoff v6 causal detectors with zero extra network calls."""
    try:
        from src.common.market_data import benchmark_code, read_csv_bars
        from src.wyckoff.scan_v6 import (
            build_benchmark_regime,
            compute_dist_veto_series,
            compute_rs_60,
            detect_golden_pit,
            detect_v5_signal,
            prep_indicators,
        )
    except Exception as exc:
        err_msg = f"import_error:{type(exc).__name__}:{str(exc)[:100]}"
        return {"available": False, "err": err_msg}, {c: {"available": False, "err": err_msg} for c in codes}

    try:
        bench_info, bench_ret_map, _ = build_benchmark_regime(benchmark_code(), target_date=target_date)
    except Exception as exc:
        bench_info, bench_ret_map = {"available": False, "err": f"bench:{type(exc).__name__}:{str(exc)[:100]}"}, {}

    out: dict[str, dict[str, Any]] = {}
    for code in codes:
        sym = exchange_prefix(code) + code
        try:
            bars = read_csv_bars(sym, drop_intraday=True)
            if target_date:
                bars = [b for b in bars if b["date"] <= target_date]
            if len(bars) < 60:
                out[code] = {"available": False}
                continue
            prep_indicators(bars)
            dv = compute_dist_veto_series(bars)
            i = len(bars) - 1
            r = bars[i]
            dist_veto, dist_state = dv[i]
            narrow_huge_vol = bool(r.get("is_narrow_huge_vol"))
            rs_dn, rs_up, rs_ok = compute_rs_60(bars, i, bench_ret_map) if bench_ret_map else (None, None, None)

            signal_today = detect_v5_signal(bars, i)
            signal_5d = None
            for k in range(i, max(1, i - 5), -1):
                sig = detect_v5_signal(bars, k)
                if sig:
                    signal_5d = sig
                    break

            golden_pit_5d = False
            for k in range(i, max(129, i - 5), -1):
                if detect_golden_pit(bars, k) is not None:
                    golden_pit_5d = True
                    break

            ma20 = r.get("ma20")
            ma60 = r.get("ma60")
            ma200 = r.get("ma200")
            c = r["c"]
            above_ma20 = bool(ma20 and c >= ma20)
            above_ma60 = bool(ma60 and c >= ma60)
            above_ma200 = bool(ma200 and c >= ma200)

            if dist_veto or narrow_huge_vol:
                stage, stage_level = "派发预警", "bad"
            elif signal_today or signal_5d:
                stage, stage_level = "右侧起涨", "ok"
            elif golden_pit_5d:
                stage, stage_level = "黄金坑企稳", "ok"
            elif above_ma20 and above_ma60 and (rs_ok is not False):
                stage, stage_level = "右侧多头", "ok"
            elif above_ma20:
                stage, stage_level = "短线企稳", "info"
            elif (not above_ma20) and (not above_ma60):
                stage, stage_level = "左侧下跌", "warn"
            else:
                stage, stage_level = "区间震荡", "neutral"

            out[code] = {
                "available": True,
                "date": r["date"],
                "close": round(c, 2),
                "stage": stage,
                "stage_level": stage_level,
                "dist_veto": bool(dist_veto),
                "dist_state": int(dist_state),
                "narrow_huge_vol": narrow_huge_vol,
                "rs_down_60_pct": round(rs_dn * 100.0, 2) if rs_dn is not None else None,
                "rs_up_60_pct": round(rs_up * 100.0, 2) if rs_up is not None else None,
                "rs_ok": rs_ok,
                "signal_today": signal_today,
                "signal_5d": signal_5d,
                "golden_pit_5d": golden_pit_5d,
                "pos_60": round(float(r.get("pos_60", 0.5)), 2),
                "above_ma20": above_ma20,
                "above_ma60": above_ma60,
                "above_ma200": above_ma200,
                "ma20_dist_pct": round((c / ma20 - 1.0) * 100.0, 1) if ma20 else None,
                "ma60_dist_pct": round((c / ma60 - 1.0) * 100.0, 1) if ma60 else None,
                "ma200_dist_pct": round((c / ma200 - 1.0) * 100.0, 1) if ma200 else None,
                "hold_days": int(r.get("hold_days", 12)),
            }
        except Exception as exc:
            out[code] = {"available": False, "err": f"{type(exc).__name__}:{str(exc)[:100]}"}
    return bench_info, out


def derive_action(
    zone: str,
    wyckoff_stage: str | None,
    gate_pass: bool,
    status: str = "active",
) -> tuple[str, str]:
    """Map (valuation zone x Wyckoff timing) into a crisp action badge and color level."""
    if status == "paused":
        return "暂缓观察", "gray"
    if wyckoff_stage == "派发预警":
        return "派发预警", "red"
    if zone in ("重仓区", "买入区"):
        if wyckoff_stage in ("右侧起涨", "黄金坑企稳", "右侧多头", "短线企稳"):
            return ("右侧击球", "green") if gate_pass else ("右侧试探", "blue")
        return "左侧观察(禁重仓)", "yellow"
    if zone == "观察区":
        if wyckoff_stage in ("右侧起涨", "黄金坑企稳", "右侧多头"):
            return "右侧跟踪", "blue"
        if wyckoff_stage == "左侧下跌":
            return "左侧等企稳", "yellow"
        return "观察等待", "gray"
    return "等回调", "gray"


def compute_scores(
    dist_pct: float,
    typ: str,
    peg: float | None,
    div_yield_pct: float | None,
    target_div_yield_pct: float,
    positive_profit_years: int,
    min_positive_years: int,
    roe_pct: float | None,
    min_roe_pct: float,
    debt_ratio_pct: float | None,
    max_debt_ratio_pct: float,
    payout_ratio_pct: float | None,
    min_payout_pct: float,
    dividend_years: int,
    min_dividend_years: int,
    fcf_div_cover_3y: float | None,
    min_fcf_div_cover_3y: float,
    refi_5y_yi: float | None,
    div_5y_cash_yi: float,
    max_refi_ratio: float,
    eff_growth_pct: float | None,
    rev_yoy_pct: float | None,
    min_yoy_pct: float,
    wyckoff_stage: str | None,
    rs_ok: bool | None,
    weights: dict[str, float],
) -> dict[str, float]:
    """Compute valuation, pure fundamental quality, combined trend, and total scores (0-100)."""
    # 1. Valuation score
    val_score = 70.0 - dist_pct * 1.15
    if div_yield_pct is not None and target_div_yield_pct > 0:
        if div_yield_pct >= target_div_yield_pct:
            val_score += 8.0
        elif div_yield_pct >= target_div_yield_pct * 0.75:
            val_score += 3.0
    if typ != "PB" and peg is not None and peg > 0:
        if peg <= 1.0:
            val_score += 8.0
        elif peg <= 1.3:
            val_score += 4.0
        elif peg >= 2.5:
            val_score -= 8.0
    val_score = clamp(val_score)

    # 2. Fundamental quality score (profit streak, ROE, low debt, true dividend, FCF cover, low refi)
    q_score = 35.0
    if positive_profit_years >= min_positive_years:
        q_score += 15.0
    elif positive_profit_years >= 2:
        q_score += 5.0
    else:
        q_score -= 15.0

    if roe_pct is not None:
        if roe_pct >= min_roe_pct + 6.0:
            q_score += 18.0
        elif roe_pct >= min_roe_pct:
            q_score += 12.0
        else:
            q_score -= 12.0

    if debt_ratio_pct is not None:
        if debt_ratio_pct <= max_debt_ratio_pct - 20.0:
            q_score += 10.0
        elif debt_ratio_pct <= max_debt_ratio_pct:
            q_score += 5.0
        else:
            q_score -= 15.0

    if payout_ratio_pct is not None:
        if payout_ratio_pct >= min_payout_pct:
            q_score += 10.0
        elif payout_ratio_pct >= min_payout_pct * 0.7:
            q_score += 3.0
        else:
            q_score -= 8.0

    if dividend_years >= 5:
        q_score += 7.0
    elif dividend_years >= min_dividend_years:
        q_score += 4.0

    if fcf_div_cover_3y is not None:
        if fcf_div_cover_3y >= 1.2:
            q_score += 8.0
        elif fcf_div_cover_3y >= min_fcf_div_cover_3y:
            q_score += 4.0
        else:
            q_score -= 10.0

    if refi_5y_yi is not None:
        if refi_5y_yi <= 0:
            q_score += 5.0
        elif div_5y_cash_yi <= 0 or (refi_5y_yi / div_5y_cash_yi) > max_refi_ratio:
            q_score -= 15.0
    q_score = clamp(q_score)

    # 3. Fundamental growth score + Wyckoff timing score -> combined trend
    if eff_growth_pct is None:
        fund_g = 40.0
    elif eff_growth_pct >= max(min_yoy_pct, 25.0):
        fund_g = 90.0
    elif eff_growth_pct >= max(min_yoy_pct, 12.0):
        fund_g = 78.0
    elif eff_growth_pct >= min_yoy_pct:
        fund_g = 64.0
    elif eff_growth_pct >= -10.0:
        fund_g = 40.0
    else:
        fund_g = 20.0
    if rev_yoy_pct is not None:
        if rev_yoy_pct >= 20.0:
            fund_g += 6.0
        elif rev_yoy_pct < 0:
            fund_g -= 8.0
    fund_g = clamp(fund_g)

    wy_base_map = {
        "右侧起涨": 95.0,
        "黄金坑企稳": 95.0,
        "右侧多头": 85.0,
        "短线企稳": 70.0,
        "区间震荡": 55.0,
        "左侧下跌": 30.0,
        "派发预警": 15.0,
    }
    wy_score = wy_base_map.get(wyckoff_stage or "", 55.0)
    if wyckoff_stage in wy_base_map and rs_ok is not None:
        wy_score += 5.0 if rs_ok else -10.0
    wy_score = clamp(wy_score)

    t_score = round(0.60 * fund_g + 0.40 * wy_score, 1)
    quality_score = round(0.65 * q_score + 0.35 * fund_g, 1)

    w_val = float(weights.get("valuation", 0.45))
    w_q = float(weights.get("quality", 0.30))
    w_t = float(weights.get("trend", 0.25))
    total = val_score * w_val + q_score * w_q + t_score * w_t
    return {
        "score_total": round(total, 1),
        "score_val": round(val_score, 1),
        "score_quality": round(q_score, 1),
        "score_growth": round(fund_g, 1),
        "score_wyckoff": round(wy_score, 1),
        "score_trend": t_score,
        "quality_score": quality_score,
    }


def evaluate_stock(
    s: dict[str, Any],
    qq: dict[str, Any],
    income: dict[str, Any],
    balance: dict[str, Any],
    cashflow: dict[str, Any],
    cpd: dict[str, Any],
    div_info: dict[str, Any],
    refi_info: dict[str, Any],
    wyckoff: dict[str, Any] | None,
    rules: dict[str, Any],
    ovr_year: int | None,
    ovr_vals: dict[str, Any],
    status: str = "active",
    ref_date_str: str | None = None,
) -> dict[str, Any] | None:
    code = s["code"]
    if not qq or qq.get("price", 0) <= 0:
        return None
    price = float(qq["price"])
    mcap = float(qq.get("mcap_yi") or 0.0)
    pb = float(qq.get("pb") or 0.0)
    shares_yi = mcap / price if price > 0 else 0.0

    deduct_map = income.get("deduct") or {}
    parent_map = income.get("parent") or {}
    revenue_map = income.get("revenue") or {}
    parent_fy_map = {int(rd[:4]): v for rd, v in parent_map.items() if rd[5:10] == "12-31"}

    auto_est, est_yr, est_src, is_full_year = dynamic_annualize(deduct_map)
    use_yr = est_yr or sh_today().year
    stale_override = False
    if ovr_year == use_yr and code in ovr_vals:
        if is_full_year:
            # Published annual report supersedes manual estimate!
            e = auto_est
            stale_override = True
        else:
            e = float(ovr_vals[code])
            est_src = f"人工修正({use_yr}E)"
    else:
        e = auto_est

    typ = s["type"]
    by_type = (rules.get("by_type") or {}).get(typ) or DEFAULT_RULES["by_type"]["成长"]
    lo, hi = float(s["pe_low"]), float(s["pe_high"])
    normal = s.get("normal_profit_yi")
    heavy_disc = float(s.get("heavy_discount") or by_type.get("heavy_discount", 0.88))
    target_div = float(s.get("target_div_yield_pct") or by_type.get("target_div_yield_pct", 2.0))
    est_payout = float(s.get("est_payout_pct") or by_type.get("min_payout_pct", 30.0))

    pstats = compute_profit_stats(deduct_map, revenue_map, use_yr, e)
    pos_yrs = pstats["positive_profit_years"]
    latest_fy_yr = pstats["latest_fy_year"]
    est_yoy = pstats["est_yoy_pct"]
    rev_yoy = pstats["rev_yoy_pct"]
    peg_cap = float(rules.get("peg_growth_cap_pct", 45.0))
    eff_growth = compute_effective_growth(est_yoy, rev_yoy, cap_pct=peg_cap)

    # Re-parse dividend rows anchored to latest_fy_income_year when raw_rows exist.
    if div_info.get("raw_rows"):
        div_parsed = parse_dividend_rows(
            div_info["raw_rows"],
            ref_date_str or sh_today_str(),
            latest_fy_income_year=latest_fy_yr,
        )
        div_ok = bool(div_info.get("ok", True))
    else:
        div_parsed = div_info or {}
        div_ok = bool(div_parsed.get("ok", bool(div_parsed)))

    latest_div_yr = div_parsed.get("latest_complete_year")
    fy_div_yi = _to_float(div_parsed.get("fy_div_cash_yi"))
    ttm_cash_yi = _to_float(div_parsed.get("ttm_cash_yi")) or 0.0
    div_years = int(div_parsed.get("dividend_years") or 0)
    div_3y_yi = float(div_parsed.get("div_3y_cash_yi") or 0.0)
    div_5y_yi = float(div_parsed.get("div_5y_cash_yi") or 0.0)
    by_year_cash = div_parsed.get("by_year_cash_yi") or {}

    if fy_div_yi is not None and fy_div_yi > 0 and mcap > 0 and shares_yi > 0:
        div_yield_pct = round(fy_div_yi / mcap * 100.0, 2)
        ttm_div_yield_pct = round((ttm_cash_yi / mcap * 100.0) if ttm_cash_yi > 0 else (fy_div_yi / mcap * 100.0), 2)
        adj_dps = fy_div_yi / shares_yi
        div_src = f"FY{latest_div_yr}实绩" if latest_div_yr else "实绩派现"
        fy_parent_np = parent_fy_map.get(latest_div_yr) if latest_div_yr is not None else None
        if fy_parent_np and fy_parent_np > 0:
            payout_ratio_pct = round(fy_div_yi / fy_parent_np * 100.0, 1)
        else:
            payout_ratio_pct = round(est_payout, 1)
    elif e is not None and e > 0 and mcap > 0 and shares_yi > 0:
        est_cash_yi = e * (est_payout / 100.0)
        div_yield_pct = round(est_cash_yi / mcap * 100.0, 2)
        ttm_div_yield_pct = div_yield_pct
        adj_dps = est_cash_yi / shares_yi
        div_src = "估算前瞻"
        payout_ratio_pct = round(est_payout, 1)
    else:
        div_yield_pct = None
        ttm_div_yield_pct = None
        adj_dps = None
        div_src = "无"
        payout_ratio_pct = None

    div_buy = (adj_dps / (target_div / 100.0)) if (adj_dps and target_div > 0) else None

    # Cash-flow backing metrics (OCF / parent NP, 1Y & 3Y FCF dividend coverage)
    fy_ocf = cashflow.get("fy_ocf") or {}
    fy_fcf = cashflow.get("fy_fcf") or {}
    ocf_to_np = None
    if latest_fy_yr is not None and latest_fy_yr in fy_ocf:
        np_val = parent_fy_map.get(latest_fy_yr)
        if np_val and np_val > 0:
            ocf_to_np = round(fy_ocf[latest_fy_yr] / np_val, 2)

    fcf_div_cover_1y = None
    if latest_div_yr is not None and latest_div_yr in fy_fcf and fy_div_yi and fy_div_yi > 0:
        fcf_div_cover_1y = round(fy_fcf[latest_div_yr] / fy_div_yi, 2)

    fcf_div_cover_3y = None
    if latest_div_yr is not None and fy_fcf:
        last3 = [latest_div_yr - 2, latest_div_yr - 1, latest_div_yr]
        matched = [y for y in last3 if y in fy_fcf]
        if len(matched) >= 2:
            fcf_sum = sum(fy_fcf[y] for y in matched)
            if by_year_cash:
                div_sum = sum(by_year_cash.get(y, 0.0) for y in matched)
            else:
                div_sum = div_3y_yi
            if div_sum > 0:
                fcf_div_cover_3y = round(fcf_sum / div_sum, 2)

    refi_5y_yi = _to_float(refi_info.get("refi_5y_yi")) if refi_info.get("ok") else None
    refi_events = refi_info.get("events") or []

    dual_mode = rules.get("dual_anchor_mode", "pe_primary")
    if typ == "PB":
        bv = mcap / pb if pb > 0 else 0.0
        pe_buy = lo * bv / shares_yi if shares_yi > 0 else 0.0
        buy = pe_buy
        watch = hi * bv / shares_yi if shares_yi > 0 else 0.0
        fwd_pe = None
        base_pe = None
        profit_base = None
        peg = None
        val_metric = f"PB {pb:.2f}"
    else:
        profit_base = float(normal) if normal else e
        if not profit_base or profit_base <= 0 or shares_yi <= 0:
            return None
        pe_buy = profit_base * lo / shares_yi
        watch = profit_base * hi / shares_yi
        buy = dual_anchor_buy(
            pe_buy=pe_buy,
            div_buy=div_buy,
            typ=typ,
            mode=dual_mode,
            pe_w=float(rules.get("dual_anchor_pe_weight", 0.7)),
            div_w=float(rules.get("dual_anchor_div_weight", 0.3)),
        )
        fwd_pe = round(mcap / e, 1) if e and e > 0 else None
        base_pe = round(mcap / profit_base, 1)
        pe_for_peg = base_pe if normal else fwd_pe
        peg = round(pe_for_peg / eff_growth, 2) if (pe_for_peg and eff_growth and eff_growth > 0) else None
        if normal:
            val_metric = f"正常化PE {base_pe:.1f}x ({use_yr}E {fwd_pe:.1f}x)" if fwd_pe else f"正常化PE {base_pe:.1f}x"
        else:
            val_metric = f"{use_yr}E PE {fwd_pe:.1f}x" if fwd_pe else "-"

    heavy = buy * heavy_disc
    dist_pct = (price / buy - 1.0) * 100.0 if buy > 0 else 999.0

    if price <= heavy:
        zone = "重仓区"
    elif price <= buy:
        zone = "买入区"
    elif price <= watch:
        zone = "观察区"
    else:
        zone = "偏高"

    # Automated quality gates (explicit warnings, never silent drops)
    gate_reasons: list[str] = []
    min_pos = int(rules.get("min_positive_profit_years", 3))
    min_div_yrs = int(rules.get("min_dividend_years", 3))
    max_debt = float(rules.get("max_debt_ratio_pct", 65.0))
    min_fcf_cov = float(rules.get("min_fcf_div_cover_3y", 0.8))
    max_refi_ratio = float(rules.get("max_equity_refi_to_div_5y", 1.0))
    cyc_flag_pct = float(rules.get("cyclical_yoy_flag_pct", 60.0))
    min_roe = float(by_type.get("min_roe_pct", 10.0))
    min_pay = float(by_type.get("min_payout_pct", 20.0))
    min_yoy = float(by_type.get("min_yoy_pct", 0.0))

    roe_pct = _to_float(cpd.get("roe_pct"))
    gross_margin_pct = _to_float(cpd.get("gross_margin_pct"))
    debt_pct = _to_float(balance.get("debt_ratio_pct"))

    if pos_yrs < min_pos:
        gate_reasons.append(f"连续正盈利仅{pos_yrs}年(<{min_pos})")
    if debt_pct is not None and debt_pct > max_debt:
        gate_reasons.append(f"负债率{debt_pct:.1f}%(>{max_debt:g}%)")
    if roe_pct is not None and roe_pct < min_roe:
        gate_reasons.append(f"ROE {roe_pct:.1f}%(<{min_roe:g}%)")
    if est_yoy is not None and est_yoy < min_yoy:
        gate_reasons.append(f"预期增速{est_yoy:+.1f}%(<{min_yoy:g}%)")
    if payout_ratio_pct is not None and payout_ratio_pct < min_pay:
        gate_reasons.append(f"分红率{payout_ratio_pct:.0f}%(<{min_pay:g}%)")
    if div_ok and div_years < min_div_yrs:
        gate_reasons.append(f"连续分红仅{div_years}年(<{min_div_yrs})")
    if fcf_div_cover_3y is not None and fcf_div_cover_3y < min_fcf_cov:
        gate_reasons.append(f"3年FCF覆盖{fcf_div_cover_3y:.2f}x(<{min_fcf_cov:g}x)")
    if refi_5y_yi is not None and refi_5y_yi > 0:
        if div_5y_yi <= 0 or (refi_5y_yi / div_5y_yi) > max_refi_ratio:
            gate_reasons.append(f"近5年股权再融资{refi_5y_yi:.1f}亿(>分红)")

    gate_pass = len(gate_reasons) == 0

    wy_info = wyckoff if (wyckoff and wyckoff.get("available")) else None
    wy_stage = wy_info.get("stage") if wy_info else None
    wy_rs_ok = wy_info.get("rs_ok") if wy_info else None
    action_label, action_level = derive_action(zone, wy_stage, gate_pass, status=status)

    flags: list[str] = []
    if normal:
        flags.append("正常化口径")
    if div_yield_pct is not None and div_yield_pct >= target_div:
        flags.append("高股息垫")
    if est_yoy is not None and est_yoy >= cyc_flag_pct:
        flags.append("周期反弹")
    if peg is not None and 0 < peg <= 1.0:
        flags.append("PEG≤1")
    if fcf_div_cover_1y is not None and fcf_div_cover_1y < 0.5:
        flags.append("单年现金流承压")
    if est_yoy is not None and est_yoy < 0:
        flags.append("增速转负")
    if div_src == "估算前瞻":
        flags.append("股息估算")
    if refi_5y_yi is not None and refi_5y_yi > 0 and (div_5y_yi <= 0 or refi_5y_yi / div_5y_yi > max_refi_ratio):
        flags.append("高再融资")
    incomplete_fields: list[str] = []
    if roe_pct is None:
        incomplete_fields.append("roe_pct")
    if debt_pct is None:
        incomplete_fields.append("debt_ratio_pct")
    if fcf_div_cover_3y is None:
        incomplete_fields.append("fcf_div_cover_3y")
    if eff_growth is None:
        incomplete_fields.append("eff_growth_pct")

    if stale_override:
        flags.append("待清override")
    if incomplete_fields:
        flags.append("数据待核")
    if status == "paused":
        flags.append("暂缓观察")

    scores = compute_scores(
        dist_pct=dist_pct,
        typ=typ,
        peg=peg,
        div_yield_pct=div_yield_pct,
        target_div_yield_pct=target_div,
        positive_profit_years=pos_yrs,
        min_positive_years=min_pos,
        roe_pct=roe_pct,
        min_roe_pct=min_roe,
        debt_ratio_pct=debt_pct,
        max_debt_ratio_pct=max_debt,
        payout_ratio_pct=payout_ratio_pct,
        min_payout_pct=min_pay,
        dividend_years=div_years,
        min_dividend_years=min_div_yrs,
        fcf_div_cover_3y=fcf_div_cover_3y,
        min_fcf_div_cover_3y=min_fcf_cov,
        refi_5y_yi=refi_5y_yi,
        div_5y_cash_yi=div_5y_yi,
        max_refi_ratio=max_refi_ratio,
        eff_growth_pct=eff_growth,
        rev_yoy_pct=rev_yoy,
        min_yoy_pct=min_yoy,
        wyckoff_stage=wy_stage,
        rs_ok=wy_rs_ok,
        weights=rules.get("score_weights") or DEFAULT_RULES["score_weights"],
    )

    if wy_stage == "派发预警":
        rank_tier = 3
    elif zone in ("重仓区", "买入区"):
        rank_tier = 1
    elif zone == "观察区":
        rank_tier = 2
    else:
        rank_tier = 3

    return {
        "code": code,
        "symbol": exchange_prefix(code) + code,
        "name": s["name"],
        "type": typ,
        "status": status,
        "price": round(price, 2),
        "chg_pct": round(float(qq.get("chg_pct") or 0.0), 2),
        "mcap_yi": round(mcap, 1),
        "pe_ttm": round(float(qq["pe_ttm"]), 1) if qq.get("pe_ttm") else None,
        "pb": round(pb, 2) if pb else None,
        "est_year": use_yr,
        "est_profit_yi": round(e, 2) if e is not None else None,
        "profit_base_yi": round(profit_base, 2) if profit_base is not None else None,
        "est_source": est_src,
        "stale_override": stale_override,
        "est_yoy_pct": est_yoy,
        "rev_yoy_pct": rev_yoy,
        "eff_growth_pct": eff_growth,
        "fwd_pe": fwd_pe,
        "base_pe": base_pe,
        "peg": peg,
        "val_metric": val_metric,
        "pe_buy_price": round(pe_buy, 2),
        "div_buy_price": round(div_buy, 2) if div_buy is not None else None,
        "buy_price": round(buy, 2),
        "heavy_discount": round(heavy_disc, 2),
        "heavy_price": round(heavy, 2),
        "watch_high": round(watch, 2),
        "dist_to_buy_pct": round(dist_pct, 1),
        "target_div_yield_pct": round(target_div, 2),
        "div_yield_pct": div_yield_pct,
        "ttm_div_yield_pct": ttm_div_yield_pct,
        "div_source": div_src,
        "latest_div_year": latest_div_yr,
        "fy_div_cash_yi": round(fy_div_yi, 2) if fy_div_yi is not None else None,
        "div_5y_cash_yi": round(div_5y_yi, 2),
        "adj_dps": round(adj_dps, 3) if adj_dps is not None else None,
        "payout_ratio_pct": payout_ratio_pct,
        "dividend_years": div_years,
        "positive_profit_years": pos_yrs,
        "roe_pct": round(roe_pct, 1) if roe_pct is not None else None,
        "roe_year": cpd.get("roe_year"),
        "gross_margin_pct": round(gross_margin_pct, 1) if gross_margin_pct is not None else None,
        "debt_ratio_pct": round(debt_pct, 1) if debt_pct is not None else None,
        "cash_yi": balance.get("cash_yi"),
        "current_ratio": round(float(balance["current_ratio"]), 2) if balance.get("current_ratio") is not None else None,
        "ocf_to_np": ocf_to_np,
        "fcf_div_cover_1y": fcf_div_cover_1y,
        "fcf_div_cover_3y": fcf_div_cover_3y,
        "refi_5y_yi": refi_5y_yi,
        "refi_events": refi_events,
        "range_low": lo,
        "range_high": hi,
        "range_label": f"{lo:g}-{hi:g}x",
        "zone": zone,
        "rank_tier": rank_tier,
        "wyckoff": wy_info,
        "action_label": action_label,
        "action_level": action_level,
        "gate_pass": gate_pass,
        "gate_reasons": gate_reasons,
        "data_incomplete": bool(incomplete_fields),
        "incomplete_fields": incomplete_fields,
        "flags": flags,
        **scores,
        "note": s.get("note", ""),
        "pause_reason": s.get("pause_reason"),
    }


def sort_active_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tiered ranking: Tier1(买入/重仓且非派发) -> Tier2(观察且非派发) -> Tier3(偏高/派发)."""
    items.sort(key=lambda x: (x.get("rank_tier", 3), -x.get("score_total", 0.0), x.get("dist_to_buy_pct", 999.0)))
    for idx, it in enumerate(items, 1):
        it["priority"] = idx
    return items


def render_markdown(
    dt: str,
    items: list[dict[str, Any]],
    paused_items: list[dict[str, Any]],
    benchmark: dict[str, Any],
    data_health: dict[str, Any],
    dual_anchor_mode: str,
) -> str:
    bm_txt = f"沪深300 {benchmark.get('close')} ({benchmark.get('regime_label')})" if benchmark.get("available") else "大盘背景待获取"
    lines = [
        f"# 高分红科技股估值与威科夫时机监控 v2.1（{dt}）",
        "",
        f"> 瑞芯微模板：持续盈利 + 真分红 + 低融资 + 仍在成长。锚定模式：`{dual_anchor_mode}`（PE/正常化PE 主锚，股息买点作独立安全垫参考） · {bm_txt}。",
        "> 梯队排序：T1 买入/重仓（非派发） → T2 观察区（非派发） → T3 偏高/派发预警。综合分 = 估值(45%) + 质量(30%) + 成长与威科夫(25%)。",
        "",
        "| # | T | 综合/质地 | 公司 | 类型 | 现价 | 买入位 | 距买点 | 当期估值 | 股息/分红率 | PEG(稳健) | 威科夫时机 | 区域 | 行动建议 | 标签 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in items:
        div_txt = (
            f"{r['div_yield_pct']:.2f}% / {r['payout_ratio_pct']:.0f}%"
            if (r.get("div_yield_pct") is not None and r.get("payout_ratio_pct") is not None)
            else (f"{r['div_yield_pct']:.2f}%" if r.get("div_yield_pct") is not None else "-")
        )
        peg_txt = f"{r['peg']:.2f}" if r.get("peg") is not None else "-"
        wy_stage = (r.get("wyckoff") or {}).get("stage") or "-"
        tag_txt = " / ".join(r["flags"]) if r["flags"] else "-"
        lines.append(
            f"| {r['priority']} | T{r['rank_tier']} | **{r['score_total']:.1f}** / {r['quality_score']:.1f} | "
            f"{r['name']} | {r['type']} | {r['price']:.2f} | **{r['buy_price']:.2f}** | "
            f"{r['dist_to_buy_pct']:+.1f}% | {r['val_metric']} | {div_txt} | {peg_txt} | "
            f"{wy_stage} | {r['zone']} | **{r['action_label']}** | {tag_txt} |"
        )

    flagged = [r for r in items if not r["gate_pass"]]
    if flagged:
        lines.extend(["", "## 体检提示（未完全满足模板门槛）", ""])
        for r in flagged:
            lines.append(f"- **{r['name']} ({r['code']})**：{'；'.join(r['gate_reasons'])}")

    if paused_items:
        lines.extend([
            "",
            "## 暂缓跟踪 / 待反转观察池（不参与主排序）",
            "",
            "| 公司 | 现价 | 观察买点 | 距买点 | 当期估值 | ROE | 5年再融资 | 暂缓原因 |",
            "|---|---|---|---|---|---|---|---|",
        ])
        for r in paused_items:
            roe_s = f"{r['roe_pct']:.1f}%" if r.get("roe_pct") is not None else "-"
            refi_s = f"{r['refi_5y_yi']:.2f}亿" if r.get("refi_5y_yi") is not None else "-"
            reason = r.get("pause_reason") or r.get("note") or "-"
            lines.append(
                f"| {r['name']} | {r['price']:.2f} | {r['buy_price']:.2f} | "
                f"{r['dist_to_buy_pct']:+.1f}% | {r['val_metric']} | {roe_s} | {refi_s} | {reason} |"
            )

    stale_ov = data_health.get("stale_overrides") or []
    errs = data_health.get("errors") or []
    if stale_ov or errs:
        lines.extend(["", "## 数据健康告警", ""])
        for ov in stale_ov:
            lines.append(f"- 过期 override 已自动忽略：**{ov['name']} ({ov['code']})** {ov['est_year']} 年正式年报已公布")
        for er in errs[:10]:
            lines.append(f"- {er}")

    lines.extend([
        "",
        "*数据源：腾讯行情 / 东方财富（利润、资产负债、现金流、ROE、现金分红、再融资） / 本地威科夫 v6 日线引擎。仅作研究参考，不构成投资建议。*",
    ])
    return "\n".join(lines)


def _infer_trade_date(quotes: dict[str, dict[str, Any]], fallback: str) -> str:
    """Extract the most frequent valid YYYY-MM-DD trade date from Tencent quote trade_time."""
    counts: dict[str, int] = {}
    for q in quotes.values():
        tt = str(q.get("trade_time") or "")
        if len(tt) >= 8 and tt[:8].isdigit():
            d_s = f"{tt[:4]}-{tt[4:6]}-{tt[6:8]}"
            if _parse_date(d_s) is not None:
                counts[d_s] = counts.get(d_s, 0) + 1
    if not counts:
        return fallback
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def run(target_date: str | None = None, print_only: bool = False) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_PATH, encoding="utf-8") as fp:
        cfg = json.load(fp)
    rules = cfg.get("rules") or DEFAULT_RULES
    dual_mode = rules.get("dual_anchor_mode", "pe_primary")
    stocks = cfg.get("stocks") or []
    paused_stocks = cfg.get("paused_stocks") or []
    est_ovr = cfg.get("est_override") or {}
    ovr_year = est_ovr.get("est_year")
    ovr_vals = est_ovr.get("values_yi") or {}

    all_stocks = [(s, "active") for s in stocks] + [(s, "paused") for s in paused_stocks]
    codes = [s["code"] for s, _ in all_stocks]

    quotes = fetch_quotes(codes)
    dt = target_date or _infer_trade_date(quotes, sh_today_str())
    with ThreadPoolExecutor(max_workers=6) as ex:
        bundles = list(ex.map(lambda c: fetch_stock_bundle(c, dt), codes))
    bench_info, wyckoff_map = compute_wyckoff_context(codes, target_date=target_date)

    health_counts = {
        "total_stocks": len(all_stocks),
        "quotes_ok": len(quotes),
        "income_ok": 0,
        "balance_ok": 0,
        "cashflow_ok": 0,
        "cpd_ok": 0,
        "dividend_ok": 0,
        "refi_ok": 0,
        "wyckoff_ok": 0,
    }
    errors: list[str] = []
    if bench_info.get("err"):
        errors.append(f"benchmark wyckoff: {bench_info['err']}")
    stale_overrides: list[dict[str, Any]] = []

    items: list[dict[str, Any]] = []
    paused_items: list[dict[str, Any]] = []
    for (s, status), b in zip(all_stocks, bundles):
        code = s["code"]
        for key in ("income", "balance", "cashflow", "cpd", "dividend", "refi"):
            part = b.get(key) or {}
            if part.get("ok"):
                health_counts[f"{key}_ok"] += 1
            elif part.get("err"):
                errors.append(f"{code} {key}: {part['err']}")
        wy = wyckoff_map.get(code)
        if wy and wy.get("available"):
            health_counts["wyckoff_ok"] += 1
        elif wy and wy.get("err"):
            errors.append(f"{code} wyckoff: {wy['err']}")

        row = evaluate_stock(
            s=s,
            qq=quotes.get(code) or {},
            income=b["income"],
            balance=b["balance"],
            cashflow=b["cashflow"],
            cpd=b["cpd"],
            div_info=b["dividend"],
            refi_info=b["refi"],
            wyckoff=wy,
            rules=rules,
            ovr_year=ovr_year,
            ovr_vals=ovr_vals,
            status=status,
            ref_date_str=dt,
        )
        if not row:
            errors.append(f"{code} skipped: missing quote or profit base")
            continue
        if row.get("stale_override"):
            stale_overrides.append({"code": code, "name": s["name"], "est_year": row["est_year"]})
        if status == "paused":
            paused_items.append(row)
        else:
            items.append(row)

    sort_active_items(items)
    for idx, it in enumerate(paused_items, 1):
        it["priority"] = idx

    data_health = {
        **health_counts,
        "stale_overrides": stale_overrides,
        "errors": errors[:20],
    }

    payload = {
        "methodology_version": "2.1",
        "dual_anchor_mode": dual_mode,
        "date": dt,
        "generated_at": sh_timestamp(),
        "benchmark": bench_info,
        "total_count": len(items),
        "paused_count": len(paused_items),
        "in_buy_or_heavy": sum(1 for x in items if x["zone"] in ("重仓区", "买入区")),
        "in_watch": sum(1 for x in items if x["zone"] == "观察区"),
        "gate_pass_count": sum(1 for x in items if x["gate_pass"]),
        "right_side_buy_count": sum(1 for x in items if x["action_label"] in ("右侧击球", "右侧试探")),
        "items": items,
        "paused_items": paused_items,
        "data_health": data_health,
    }

    expected_active = sum(1 for _, st in all_stocks if st == "active")
    min_required = math.ceil(0.8 * expected_active) if expected_active > 0 else 0
    if expected_active > 0 and len(items) < min_required:
        print(
            f"[watchlist v2.1] ERROR: active coverage {len(items)}/{expected_active} "
            f"below 80% threshold ({min_required}); preserving existing outputs",
            file=sys.stderr,
        )
        return 1

    md = render_markdown(dt, items, paused_items, bench_info, data_health, dual_mode)
    if print_only:
        print(md)
        print("\n[data_health]", json.dumps(data_health, ensure_ascii=False))
        return 0

    atomic_write_json(OUT_DIR / f"{dt}.json", payload, ensure_ascii=False, indent=2)
    if should_update_latest(OUT_DIR / "latest.json", dt, target_date):
        atomic_write_json(OUT_DIR / "latest.json", payload, ensure_ascii=False, indent=2)
    atomic_write_text(OUT_DIR / f"{dt}.md", md, encoding="utf-8")
    print(
        f"[watchlist v2.1] saved {dt} (active={len(items)}, paused={len(paused_items)}, "
        f"buy/heavy={payload['in_buy_or_heavy']}, right_buy={payload['right_side_buy_count']}, "
        f"gate_pass={payload['gate_pass_count']}, errs={len(errors)})"
    )
    return 0 if items else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="High-dividend tech stock valuation monitor v2.1")
    ap.add_argument("--date", default=None, help="Target date YYYY-MM-DD")
    ap.add_argument("--print", dest="print_only", action="store_true", help="Print markdown without writing files")
    args = ap.parse_args()
    raise SystemExit(run(target_date=args.date, print_only=args.print_only))

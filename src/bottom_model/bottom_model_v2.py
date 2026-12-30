#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""市场底部五维评估模型 v2（重构版）

顺序：信贷定方向 → 周期定时序 → 政策方向定下限 → 政策落地定节奏 → 情绪定性价比
满分100：信贷25 / 周期20 / 政策方向20 / 政策落地11 / 情绪24
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.http_utils import http_get_text
from src.common.json_utils import atomic_write_json, atomic_write_text, dump_json, safe_float
from src.common.tz import is_market_closed_sh, is_weekday_sh, sh_timestamp, sh_today, sh_today_str

BASE = REPO_ROOT / "data" / "bottom"
DATA_DIR = BASE / "data_v2"
REP_DIR = BASE / "reports_v2"
CACHE_CSI = BASE / ".csi_history.json"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


def http_get(url: str, timeout: int = 40, retries: int = 3) -> str:
    return http_get_text(
        url,
        headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
        timeout=timeout,
        retries=retries,
    )


def fetch_csi300_history(start: str = "20150101") -> tuple[list[dict[str, Any]], bool]:
    """中证指数官网：沪深300 日频 OHLC + PE(peg) + 成交额。返回 (rows, from_cache)."""
    today_str = sh_today().strftime("%Y%m%d")
    url = (
        f"https://www.csindex.com.cn/csindex-home/perf/index-perf"
        f"?indexCode=000300&startDate={start}&endDate={today_str}"
    )
    try:
        raw = json.loads(http_get(url, timeout=60, retries=3))
        rows = []
        for d in raw.get("data", []):
            try:
                rows.append({
                    "date": str(d["tradeDate"]),
                    "open": float(d["open"]),
                    "close": float(d["close"]),
                    "high": float(d["high"]),
                    "low": float(d["low"]),
                    "amount": float(d.get("tradingValue") or 0),
                    "pe": float(d.get("peg") or 0),
                })
            except Exception:
                continue
        seen, out = set(), []
        for r in rows:
            if r["date"] in seen:
                continue
            seen.add(r["date"])
            out.append(r)
        out.sort(key=lambda x: x["date"])
        if out:
            atomic_write_json(CACHE_CSI, out, ensure_ascii=False)
            return out, False
    except Exception as e:
        print(f"[WARN] CSI300 fetch failed ({e}), falling back to cache", file=sys.stderr)
    if CACHE_CSI.exists():
        with open(CACHE_CSI, encoding="utf-8") as fp:
            rows = json.load(fp)
        rows.sort(key=lambda x: x["date"])
        return rows, True
    raise RuntimeError("CSI300 history unavailable (network failed and no cache)")


def fetch_margin(n: int = 40) -> list[dict[str, Any]]:
    url = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_RZRQ_LSHJ"
        "&columns=ALL&source=WEB&client=WEB&sortColumns=dim_date&sortTypes=-1"
        f"&pageSize={n}&pageNumber=1"
    )
    d = json.loads(http_get(url))
    rows = (d.get("result") or {}).get("data") or []
    out = []
    for r in rows:
        out.append({
            "date": (r.get("DIM_DATE") or "")[:10],
            "rzye": float(r.get("RZYE") or 0),
            "rzjme": float(r.get("RZJME") or 0),
            "rzyezb": float(r.get("RZYEZB") or 0),
            "ltsz": float(r.get("LTSZ") or 0),
        })
    out.sort(key=lambda x: x["date"])
    return out


def em_get(report: str, size: int = 24, sort: str = "REPORT_DATE") -> list[dict[str, Any]]:
    url = (
        f"https://datacenter-web.eastmoney.com/api/data/v1/get?reportName={report}"
        f"&columns=ALL&source=WEB&client=WEB&sortColumns={sort}&sortTypes=-1"
        f"&pageSize={size}&pageNumber=1"
    )
    d = json.loads(http_get(url, timeout=30, retries=3))
    return (d.get("result") or {}).get("data") or []


def months_improving(series: list[float]) -> int:
    n = 0
    for i in range(len(series) - 1, 0, -1):
        if series[i] > series[i - 1]:
            n += 1
        else:
            break
    return n


def _is_consecutive_months(months: list[str]) -> bool:
    if len(months) <= 1:
        return True
    for i in range(1, len(months)):
        p, c = months[i - 1], months[i]
        if not (re.fullmatch(r"\d{6}", p) and re.fullmatch(r"\d{6}", c)):
            return False
        py, pm = int(p[:4]), int(p[4:6])
        cy, cm = int(c[:4]), int(c[4:6])
        if (cy * 12 + cm) - (py * 12 + pm) != 1:
            return False
    return True


def compute_monthly_hh_increments(recs: list[dict[str, Any]]) -> list[tuple[str, float]]:
    """Convert household loan YTD cumulative records into exact single-month increments."""
    by_month: dict[str, dict[str, Any]] = {}
    for r in recs:
        if r.get("status") != "ok":
            continue
        mk = str(r.get("month") or "").replace("-", "").strip()
        if not re.fullmatch(r"\d{6}", mk):
            continue
        by_month[mk] = r

    ytd_map: dict[str, float] = {}
    for mk, r in by_month.items():
        yv = safe_float(r.get("ytd_yi", r.get("increment_yi")))
        if yv is not None:
            ytd_map[mk] = yv

    out: list[tuple[str, float]] = []
    for mk in sorted(by_month.keys()):
        r = by_month[mk]
        mv = safe_float(r.get("monthly_yi"))
        if mv is not None:
            out.append((mk, round(mv, 2)))
            continue
        yv = ytd_map.get(mk)
        if yv is None:
            continue
        yr, mo = int(mk[:4]), int(mk[4:6])
        if mo == 1:
            out.append((mk, round(yv, 2)))
        else:
            prev_mk = f"{yr:04d}{mo - 1:02d}"
            prev_yv = ytd_map.get(prev_mk)
            if prev_yv is not None:
                out.append((mk, round(yv - prev_yv, 2)))
    return out


def score_household_loan(recs: list[dict[str, Any]]) -> tuple[int, str, list[float], list[str]]:
    """Score household mid/long-term loans using true single-month increments."""
    monthly = compute_monthly_hh_increments(recs)
    if not monthly:
        has_raw = any(r.get("status") == "ok" and safe_float(r.get("ytd_yi", r.get("increment_yi"))) is not None for r in recs)
        return 0, ("累计数据不足以差分出单月增量" if has_raw else "无数据"), [], []
    tail = monthly[-3:]
    months = [m for m, _ in tail]
    vals = [v for _, v in tail]
    if (
        len(vals) >= 3
        and _is_consecutive_months(months)
        and all(v > 0 for v in vals)
        and vals[0] < vals[1] < vals[2]
    ):
        return 5, "连续3个月单月为正且严格递增", vals, months
    pos_cnt = sum(1 for v in vals if v > 0)
    if pos_cnt >= 2:
        return 3, f"{pos_cnt}/{len(vals)}个月单月增量转正", vals, months
    if vals[-1] > 0:
        return 1, "最新月单月增量转正", vals, months
    return 0, "单月增量未转正", vals, months


def find_latest_rrr_cut_date(rrrows: list[dict[str, Any]]) -> datetime.date | None:
    """Return latest effective date where reserve requirement ratio actually decreased (after < before)."""
    pair_candidates = (
        ("BEFORE_CHANGE_LARGE", "AFTER_CHANGE_LARGE"),
        ("LARGE_BEFORE", "LARGE_AFTER"),
        ("BEFORE_CHANGE_SMALL", "AFTER_CHANGE_SMALL"),
        ("SMALL_BEFORE", "SMALL_AFTER"),
        ("RESERVE_BEFORE", "RESERVE_AFTER"),
        ("大型金融机构-调整前", "大型金融机构-调整后"),
        ("中小金融机构-调整前", "中小金融机构-调整后"),
    )
    delta_candidates = ("CHANGE_RATE", "LARGE_CHANGE", "SMALL_CHANGE", "幅度")
    cut_dates: list[datetime.date] = []
    for row in rrrows:
        if not isinstance(row, dict):
            continue
        dt_raw = str(row.get("REPORT_DATE") or row.get("TRADE_DATE") or row.get("生效时间") or "")[:10]
        try:
            dt = datetime.date.fromisoformat(dt_raw)
        except ValueError:
            continue
        is_cut = False
        saw_direction = False
        for col_b, col_a in pair_candidates:
            vb = safe_float(row.get(col_b))
            va = safe_float(row.get(col_a))
            if vb is not None and va is not None:
                saw_direction = True
                if va < vb - 1e-6:
                    is_cut = True
        if not saw_direction:
            for col_d in delta_candidates:
                vd = safe_float(row.get(col_d))
                if vd is not None:
                    saw_direction = True
                    if vd < -1e-6:
                        is_cut = True
        if is_cut:
            cut_dates.append(dt)
    return max(cut_dates) if cut_dates else None


def compute_fund_issuance_score(fd: Any) -> tuple[float | None, float | None, int]:
    """Filter equity/hybrid funds and compare latest completed 3M rolling mean vs non-overlapping 3M rolling means."""
    import pandas as pd

    if fd is None or len(fd) == 0:
        return None, None, 0
    df = fd.copy()
    type_col = next((c for c in ("基金类型", "类型", "fund_type") if c in df.columns), None)
    if type_col is not None:
        tser = df[type_col].astype(str)
        equity_mask = tser.str.contains(r"股票|偏股|混合", regex=True) & ~tser.str.contains(r"债|货币|同业存单", regex=True)
        df = df[equity_mask].copy()
    if df.empty:
        return None, None, 0

    df["d"] = pd.to_datetime(df["成立日期"], errors="coerce")
    df = df.dropna(subset=["d"]).copy()
    if df.empty:
        return None, None, 0
    df["份额"] = pd.to_numeric(df["募集份额"], errors="coerce").fillna(0.0)
    df["ym"] = df["d"].dt.to_period("M")
    monthly = df.groupby("ym")["份额"].sum().sort_index()
    if len(monthly) < 2:
        return None, None, 0
    completed = monthly.iloc[:-1]
    roll3 = completed.rolling(3).mean().dropna()
    if roll3.empty:
        return None, None, 0
    fund_recent = safe_float(roll3.iloc[-1])
    hist = roll3.iloc[-39:-3]
    if fund_recent is None or len(hist) < 12:
        return fund_recent, None, 0
    fund_pct = safe_float((hist < fund_recent).mean() * 100.0)
    if fund_pct is None:
        return fund_recent, None, 0
    s_fund = 4 if fund_pct < 10 else 3 if fund_pct < 25 else 2 if fund_pct < 40 else 1 if fund_pct < 60 else 0
    return fund_recent, fund_pct, s_fund


def load_policy_bundle() -> dict[str, Any]:
    p = BASE / "policy_events.json"
    try:
        with open(p, encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return {"events": [], "last_reviewed_at": None}


def valid_events(events: list[dict[str, Any]], today: datetime.date) -> list[dict[str, Any]]:
    out = []
    for e in events:
        try:
            d = datetime.date.fromisoformat(e["date"])
            vu = datetime.date.fromisoformat(e.get("valid_until") or e["date"])
            if d <= today <= vu:
                out.append(e)
        except Exception:
            continue
    return out


def compute_policy_alerts(bundle: dict[str, Any], today: datetime.date) -> dict[str, Any]:
    last_rev = bundle.get("last_reviewed_at")
    age_days: int | None = None
    if last_rev:
        try:
            age_days = (today - datetime.date.fromisoformat(str(last_rev)[:10])).days
        except Exception:
            age_days = None
    expiring_soon = []
    active_count = 0
    for e in bundle.get("events", []):
        try:
            d = datetime.date.fromisoformat(e["date"])
            vu = datetime.date.fromisoformat(e.get("valid_until") or e["date"])
            if d <= today <= vu:
                active_count += 1
                days_left = (vu - today).days
                if 0 <= days_left <= 14:
                    expiring_soon.append({
                        "title": e["title"],
                        "type": e["type"],
                        "valid_until": str(vu),
                        "days_left": days_left,
                    })
        except Exception:
            continue
    return {
        "last_reviewed_at": last_rev,
        "review_age_days": age_days,
        "active_count": active_count,
        "expiring_soon": expiring_soon,
        "needs_review": (age_days is None) or (age_days > 14) or (len(expiring_soon) > 0),
    }


def fetch_lpr_status() -> dict[str, Any]:
    """Fetch LPR history from akshare interest_rate_lpr_em() and detect latest cut date."""
    import akshare as ak
    df = ak.interest_rate_lpr_em()
    df = df.sort_values("日期").reset_index(drop=True)
    last_cut: str | None = None
    prev_1y: float | None = None
    prev_5y: float | None = None
    lpr_1y: float | None = None
    lpr_5y: float | None = None
    lpr_date: str | None = None
    for _, row in df.iterrows():
        dt = str(row["日期"])[:10]
        v1 = safe_float(row["1年期LPR"])
        v5 = safe_float(row["5年期以上LPR"])
        if (prev_1y is not None and v1 is not None and v1 < prev_1y - 1e-6) or (
            prev_5y is not None and v5 is not None and v5 < prev_5y - 1e-6
        ):
            last_cut = dt
        if v1 is not None:
            prev_1y = v1
            lpr_1y = v1
        if v5 is not None:
            prev_5y = v5
            lpr_5y = v5
        lpr_date = dt
    return {"lpr_date": lpr_date, "lpr_1y": lpr_1y, "lpr_5y": lpr_5y, "last_lpr_cut": last_cut}


def run(strict_date: bool = False) -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    REP_DIR.mkdir(parents=True, exist_ok=True)
    today = sh_today()
    today_s = today.isoformat()
    health: dict[str, str] = {}

    csi, from_cache = fetch_csi300_history()
    health["csi300"] = "cache" if from_cache else "ok"
    latest = csi[-1]
    dstr = f"{latest['date'][:4]}-{latest['date'][4:6]}-{latest['date'][6:8]}"

    if strict_date and is_weekday_sh(today) and is_market_closed_sh() and dstr != today_s:
        print(f"[SKIP] CSI300 latest date {dstr} != today {today_s} (strict-date mode)")
        return 2

    if (DATA_DIR / f"{dstr}.json").exists() and dstr < today_s:
        print(f"[SKIP] Refusing to overwrite archived snapshot data/bottom/data_v2/{dstr}.json on {today_s}")
        return 0

    amts = [r["amount"] for r in csi if r["amount"] > 0]

    def safe_em(name: str, report: str, size: int) -> list[dict[str, Any]]:
        try:
            rows = em_get(report, size)
            health[name] = "ok" if rows else "empty"
            return rows
        except Exception as e:
            health[name] = f"err:{type(e).__name__}"
            return []

    m1rows = safe_em("m1_m2", "RPT_ECONOMY_CURRENCY_SUPPLY", 18)
    ppirows = safe_em("ppi", "RPT_ECONOMY_PPI", 18)
    pm1rows = safe_em("pmi", "RPT_ECONOMY_PMI", 18)
    loanrows = safe_em("rmb_loan", "RPT_ECONOMY_RMB_LOAN", 18)
    rrrows = safe_em("rrr", "RPT_ECONOMY_DEPOSIT_RESERVE", 5)

    margin: list[dict[str, Any]] = []
    try:
        margin = fetch_margin(40)
        health["margin"] = "ok" if margin else "empty"
    except Exception as e:
        health["margin"] = f"err:{type(e).__name__}"

    # ============ ① 信贷 25 ============
    # Extract aligned (m1, m2) pairs from the same row so scissors gap never mixes months (FIX-39)
    m1_m2_pairs: list[tuple[float, float]] = []
    m1: list[float] = []
    for x in reversed(m1rows):
        v1 = safe_float(x.get("CURRENCY_SAME"))
        v2 = safe_float(x.get("BASIC_CURRENCY_SAME"))
        if v1 is not None:
            m1.append(v1)
        if v1 is not None and v2 is not None:
            m1_m2_pairs.append((v1, v2))
    m1_now = m1[-1] if m1 else None
    m1_up_months = months_improving(m1) if m1 else 0
    if m1_now is None:
        s_m1_up, s_m1_lv = 0, 0
    else:
        s_m1_up = 10 if m1_up_months >= 3 else 7 if m1_up_months == 2 else 4 if m1_up_months == 1 else 0
        s_m1_lv = 4 if m1_now >= 5 else 2 if m1_now >= 3 else 1 if m1_now >= 1 else 0

    loan_yoy = [
        v for v in (safe_float(x.get("LOAN_ACCUMULATE_SAME")) for x in reversed(loanrows))
        if v is not None
    ]
    loan_now = loan_yoy[-1] if loan_yoy else None
    if len(loan_yoy) >= 3:
        if loan_yoy[-1] > loan_yoy[-2] > loan_yoy[-3]:
            s_loan = 6
        elif loan_yoy[-1] > loan_yoy[-2]:
            s_loan = 3
        else:
            s_loan = 0
    else:
        s_loan = 0

    hh_recs: list[dict[str, Any]] = []
    try:
        with open(BASE / "household_loan.json", encoding="utf-8") as fp:
            hh_recs = json.load(fp)
    except Exception:
        hh_recs = []
    hh_ok = [
        r for r in hh_recs
        if r.get("status") == "ok" and safe_float(r.get("ytd_yi", r.get("increment_yi"))) is not None
    ]
    hh_ok.sort(key=lambda r: str(r.get("month", "")))
    health["household_loan"] = f"ok({hh_ok[-1]['month']})" if hh_ok else "missing"
    s_hh, hh_note, recent_inc, hh_months = score_household_loan(hh_recs)
    hh_ytd_values = [safe_float(r.get("ytd_yi", r.get("increment_yi"))) for r in hh_ok[-3:]]
    dim1 = s_m1_up + s_m1_lv + s_loan + s_hh

    # ============ ② 周期 20 ============
    ppi = [v for v in (safe_float(x.get("BASE_SAME")) for x in reversed(ppirows)) if v is not None]
    ppi_now = ppi[-1] if ppi else None
    ppi_up_months = months_improving(ppi) if ppi else 0
    if ppi_now is None:
        s_ppi_up, s_ppi_lv = 0, 0
    else:
        s_ppi_up = 6 if ppi_up_months >= 3 else 4 if ppi_up_months == 2 else 2 if ppi_up_months == 1 else 0
        s_ppi_lv = 3 if ppi_now > 0 else 2 if ppi_now > -1 else 0

    pmi = [v for v in (safe_float(x.get("MAKE_INDEX")) for x in reversed(pm1rows)) if v is not None]
    pmi_now = pmi[-1] if pmi else None
    pmi_up = months_improving(pmi) if pmi else 0
    if pmi_now is None:
        s_pmi_lv, s_pmi_up = 0, 0
    else:
        s_pmi_lv = 2 if pmi_now >= 50 else 1.5 if pmi_now >= 49 else 1 if pmi_now >= 48 else 0
        s_pmi_up = 1 if pmi_up >= 1 else 0

    ind: dict[str, Any] = {}
    try:
        with open(BASE / "industry_data.json", encoding="utf-8") as fp:
            ind = json.load(fp)
    except Exception:
        ind = {}
    rev_yoy = safe_float(ind.get("revenue_cum_yoy"))
    inv_yoy = safe_float(ind.get("inventory_finished_yoy"))
    health["industry"] = f"ok({ind.get('month')})" if rev_yoy is not None and inv_yoy is not None else "missing"
    s_rev = 0 if rev_yoy is None else (4 if rev_yoy > 5 else 3 if rev_yoy > 3 else 2 if rev_yoy > 0 else 0)
    s_inv = 0 if inv_yoy is None else (4 if inv_yoy < 0 else 3 if inv_yoy < 3 else 2 if inv_yoy < 6 else 1 if inv_yoy < 10 else 0)
    dim2 = s_ppi_up + s_ppi_lv + s_rev + s_inv + s_pmi_lv + s_pmi_up

    # ============ ③ 政策方向 20 ============
    policy_bundle = load_policy_bundle()
    ev = valid_events(policy_bundle.get("events", []), today)
    policy_alerts = compute_policy_alerts(policy_bundle, today)
    s_mon = 0.0
    last_rr = find_latest_rrr_cut_date(rrrows)
    if last_rr and (today - last_rr).days <= 180:
        s_mon += 4

    lpr_info: dict[str, Any] = {"lpr_date": None, "lpr_1y": None, "lpr_5y": None, "last_lpr_cut": None}
    try:
        lpr_info = fetch_lpr_status()
        health["lpr"] = "ok"
        if lpr_info["last_lpr_cut"]:
            cut_dt = datetime.date.fromisoformat(lpr_info["last_lpr_cut"])
            if (today - cut_dt).days <= 180:
                s_mon += 4
    except Exception as e:
        health["lpr"] = f"fallback({type(e).__name__})"
        mon_events = [e_item for e_item in ev if e_item["type"] == "货币"]
        if any(e_item.get("lpr_cut") is True for e_item in mon_events):
            s_mon += 4
    s_mon = min(s_mon, 8)
    s_fis = min(6, sum(e["score"] for e in ev if e["type"] == "财政"))
    s_cap = min(6, sum(e["score"] for e in ev if e["type"] == "资本市场"))
    dim3 = s_mon + s_fis + s_cap

    # ============ ④ 政策落地 11 ============
    direct_raw = sum(e["score"] * e["direct"] / 3.0 for e in ev)
    s_direct = min(7.0, direct_raw * 7.0 / 10.0)
    m1m2 = (m1_m2_pairs[-1][0] - m1_m2_pairs[-1][1]) if m1_m2_pairs else None
    s_trans = 0
    if len(m1_m2_pairs) >= 3:
        gaps = [m1_m2_pairs[-i][0] - m1_m2_pairs[-i][1] for i in (1, 2, 3)]
        if gaps[0] > gaps[1] > gaps[2]:
            s_trans = 4
        elif gaps[0] > gaps[1]:
            s_trans = 2
    dim4 = s_direct + s_trans

    # ============ ⑤ 情绪 24（六项各4分，缺数给 0 不白送分）============
    bn_ratio, s_bn = None, 0
    try:
        import akshare as ak
        df = ak.stock_a_below_net_asset_statistics()
        if df is not None and not df.empty:
            dt_col = "date" if "date" in df.columns else df.columns[0]
            raw_bn = safe_float(df.sort_values(dt_col).iloc[-1]["below_net_asset_ratio"])
            if raw_bn is not None:
                bn_ratio = raw_bn * 100
                s_bn = 4 if bn_ratio >= 12 else 3 if bn_ratio >= 10 else 2 if bn_ratio >= 8 else 1 if bn_ratio >= 6 else 0
                health["below_net_asset"] = "ok"
            else:
                health["below_net_asset"] = "empty"
        else:
            health["below_net_asset"] = "empty"
    except Exception as e:
        health["below_net_asset"] = f"fallback({type(e).__name__})"

    if len(amts) >= 61:
        prev60_avg = sum(amts[-61:-1]) / 60.0
        amt_ratio = (amts[-1] / prev60_avg) if prev60_avg > 0 else None
        s_amt = (
            (4 if amt_ratio < 0.7 else 3 if amt_ratio < 0.85 else 2 if amt_ratio < 1.0 else 1 if amt_ratio < 1.3 else 0)
            if amt_ratio is not None else 0
        )
    else:
        amt_ratio = None
        s_amt = 0

    fund_pct, fund_recent, s_fund = None, None, 0
    try:
        import akshare as ak
        fd = ak.fund_new_found_em()
        fund_recent, fund_pct, s_fund = compute_fund_issuance_score(fd)
        health["fund_issuance"] = "ok" if fund_pct is not None else "empty"
    except Exception as e:
        health["fund_issuance"] = f"fallback({type(e).__name__})"

    erp, erp_pct, s_erp = None, None, 0
    try:
        import akshare as ak, pandas as pd
        y = ak.bond_zh_us_yield_em()[["日期", "中国国债收益率10年"]].copy()
        y["d"] = pd.to_datetime(y["日期"], errors="coerce")
        y = y.dropna(subset=["d"]).set_index("d")["中国国债收益率10年"].astype(float)
        pe_ser = pd.Series({pd.to_datetime(r["date"]): r["pe"] for r in csi if r["pe"] > 0}).sort_index()
        df = pd.concat([pe_ser.rename("pe"), y.rename("y10")], axis=1, sort=False).dropna()
        df = df[df["pe"] > 0]
        df["erp"] = 100.0 / df["pe"] - df["y10"]
        erp = safe_float(df["erp"].iloc[-1])
        hist = df["erp"].iloc[-2430:]
        if erp is not None and not hist.empty:
            erp_pct = safe_float((hist < erp).mean() * 100)
            if erp_pct is not None:
                s_erp = 4 if erp_pct > 90 else 3 if erp_pct > 75 else 2 if erp_pct > 50 else 1 if erp_pct > 25 else 0
        health["erp"] = "ok" if erp_pct is not None else "empty"
    except Exception as e:
        health["erp"] = f"fallback({type(e).__name__})"

    mg_chg20, s_mg = None, 0
    if len(margin) >= 21 and margin[-21]["rzye"] > 0:
        mg_chg20 = (margin[-1]["rzye"] / margin[-21]["rzye"] - 1) * 100
        s_mg = 4 if mg_chg20 < -5 else 3 if mg_chg20 < -2 else 2 if mg_chg20 < 0 else 1 if mg_chg20 < 2 else 0

    updown_repr, s_ud = None, 0
    try:
        import akshare as ak
        act = ak.stock_market_activity_legu()
        d = dict(zip(list(act["item"]), list(act["value"])))
        up, dn = float(d.get("上涨") or 0), float(d.get("下跌") or 0)
        if up + dn > 0:
            updown_repr = up / (up + dn)
            s_ud = 4 if updown_repr < 0.30 else 3 if updown_repr < 0.40 else 2 if updown_repr < 0.50 else 1 if updown_repr < 0.65 else 0
        health["updown"] = "ok" if updown_repr is not None else "empty"
    except Exception as e:
        health["updown"] = f"fallback({type(e).__name__})"

    dim5 = s_bn + s_amt + s_fund + s_erp + s_mg + s_ud
    total = dim1 + dim2 + dim3 + dim4 + dim5

    # ============ 顺序约束 ============
    caps = []
    if dim1 < 12:
        caps.append(60)
    if dim3 < 10:
        caps.append(75)
    capped = min([total] + caps) if caps else total
    cap_note = None
    gate = []
    if dim1 < 12:
        gate.append(f"信贷未亮（{dim1:.0f}/25，阈值12）→ 方向未定，总分上限60")
    if dim3 < 10:
        gate.append(f"政策方向未亮（{dim3:.0f}/20，阈值10）→ 总分上限75")
    if capped < total:
        cap_note = "顺序约束触发：" + "；".join(gate) + f"，原始分 {total:.1f} → 封顶 {capped}"
    elif gate:
        cap_note = "顺序闸门：" + "；".join(gate) + f"（当前总分{total:.1f}未触及上限）"

    if capped >= 75:
        level, action = "五维共振·底部区域", "多灯同亮：可按计划分批提高仓位，跌破前低止损"
    elif capped >= 60:
        level, action = "多维改善·构筑中", "左侧观察：小仓位分批试错，等待信贷与政策落地确认"
    elif capped >= 45:
        level, action = "部分改善·观察", "观望：仅有局部维度改善，不构成底部判断"
    else:
        level, action = "未共振·非底部", "防守：方向未定，情绪极端只改善赔率，不解决方向"

    lights = {}
    for name, s, mx in (
        ("信贷", dim1, 25),
        ("周期", dim2, 20),
        ("政策方向", dim3, 20),
        ("政策落地", dim4, 11),
        ("情绪", dim5, 24),
    ):
        ratio = s / mx
        lights[name] = "亮" if ratio >= 0.7 else "半亮" if ratio >= 0.4 else "灭"

    result: dict[str, Any] = {
        "date": dstr,
        "index": {"name": "沪深300", "close": latest["close"], "pe": latest["pe"]},
        "total": round(total, 1),
        "total_capped": round(capped, 1),
        "cap_note": cap_note,
        "level": level,
        "action": action,
        "lights": lights,
        "data_health": health,
        "policy_alerts": policy_alerts,
        "dimensions": {
            "信贷": {
                "score": round(dim1, 1), "max": 25,
                "detail": {
                    "m1_yoy": m1_now, "m1_up_months": m1_up_months,
                    "loan_yoy": loan_now, "score_m1_up": s_m1_up,
                    "score_m1_level": s_m1_lv, "score_loan": s_loan,
                    "hh_increments": recent_inc,
                    "hh_months": hh_months,
                    "hh_ytd_values": hh_ytd_values,
                    "hh_note": hh_note, "score_hh": s_hh,
                },
            },
            "周期": {
                "score": round(dim2, 1), "max": 20,
                "detail": {
                    "ppi_yoy": ppi_now, "ppi_up_months": ppi_up_months,
                    "pmi": pmi_now, "pmi_up_months": pmi_up,
                    "score_ppi_up": s_ppi_up, "score_ppi_level": s_ppi_lv,
                    "revenue_yoy": rev_yoy, "score_revenue": s_rev,
                    "inventory_yoy": inv_yoy, "score_inventory": s_inv,
                    "industry_month": ind.get("month"),
                    "score_pmi_level": s_pmi_lv, "score_pmi_up": s_pmi_up,
                },
            },
            "政策方向": {
                "score": round(dim3, 1), "max": 20,
                "detail": {
                    "score_monetary": s_mon, "score_fiscal": s_fis,
                    "score_capital": s_cap, "last_rrr": str(last_rr) if last_rr else None,
                    "lpr_1y": lpr_info.get("lpr_1y"), "lpr_5y": lpr_info.get("lpr_5y"),
                    "lpr_date": lpr_info.get("lpr_date"), "last_lpr_cut": lpr_info.get("last_lpr_cut"),
                    "events": [e["title"] for e in ev],
                },
            },
            "政策落地": {
                "score": round(dim4, 1), "max": 11,
                "detail": {
                    "score_direct": round(s_direct, 1), "score_transmit": s_trans,
                    "m1_m2_gap": None if m1m2 is None else round(m1m2, 2),
                },
            },
            "情绪": {
                "score": round(dim5, 1), "max": 24,
                "detail": {
                    "below_net_asset_ratio": None if bn_ratio is None else round(bn_ratio, 2),
                    "score_bn": s_bn,
                    "amount_ratio": None if amt_ratio is None else round(amt_ratio, 2), "score_amount": s_amt,
                    "fund_recent_month_yi": None if fund_recent is None else round(fund_recent, 1),
                    "fund_pct36m": None if fund_pct is None else round(fund_pct, 1),
                    "score_fund": s_fund,
                    "erp": None if erp is None else round(erp, 2),
                    "erp_pct10y": None if erp_pct is None else round(erp_pct, 1),
                    "score_erp": s_erp,
                    "margin_chg20": None if mg_chg20 is None else round(mg_chg20, 2),
                    "score_margin": s_mg,
                    "up_ratio": None if updown_repr is None else round(updown_repr, 3),
                    "score_updown": s_ud,
                },
            },
        },
        "generated_at": sh_timestamp(),
    }

    # Compare with previous date
    try:
        files = sorted(f for f in os.listdir(DATA_DIR) if f.endswith(".json") and f[:10] < dstr)
        if files:
            with open(DATA_DIR / files[-1], encoding="utf-8") as fp:
                prev = json.load(fp)
            result["prev_date"] = prev.get("date")
            result["prev_total"] = prev.get("total_capped", prev.get("total"))
    except Exception:
        pass

    atomic_write_json(DATA_DIR / f"{dstr}.json", result, ensure_ascii=False, indent=2)
    atomic_write_json(BASE / "latest_v2.json", result, ensure_ascii=False, indent=2)
    md = render(result, today)
    atomic_write_text(REP_DIR / f"{dstr}.md", md, encoding="utf-8")
    atomic_write_text(BASE / "latest_v2.md", md, encoding="utf-8")
    print(md)
    print(f"\n[saved] data/bottom/data_v2/{dstr}.json | health={health}")
    return 0


def render(r: dict[str, Any], today: datetime.date) -> str:
    d = r["dimensions"]
    L = [
        f"# 市场底部五维评估 · {r['date']}", "",
        f"**沪深300 {r['index']['close']:.2f} 点｜PE {r['index']['pe']:.2f}**", "",
    ]
    delta = ""
    if r.get("prev_total") is not None:
        dv = r["total_capped"] - r["prev_total"]
        delta = f"（较{r['prev_date']} {'+' if dv >= 0 else ''}{dv:.1f}）"
    L.append(f"## 综合评分 {r['total_capped']:.1f} / 100 —— {r['level']} {delta}")
    L.append("")
    if r.get("cap_note"):
        L.append(f"> {r['cap_note']}")
        L.append("")
    L.append(f"> {r['action']}")
    L.append("")
    L.append("| 维度 | 灯 | 得分 | 权重 |")
    L.append("|---|---|---|---|")
    for k, v in d.items():
        icon = {"亮": "🟢", "半亮": "🟡", "灭": "🔴"}[r["lights"][k]]
        L.append(f"| {k} | {icon}{r['lights'][k]} | {v['score']:.1f} | {v['max']} |")
    L.append("")
    x = d["信贷"]["detail"]
    L.append("## ① 信贷（定方向，25分）")
    m1_txt = f"{x['m1_yoy']:+.1f}%" if x.get("m1_yoy") is not None else "待获取"
    loan_txt = f"{x['loan_yoy']:+.1f}%" if x.get("loan_yoy") is not None else "待获取"
    L.append(f"- M1同比 {m1_txt}，连续回升 {x['m1_up_months']} 个月 → {x['score_m1_up']}/10；水平分 {x['score_m1_level']}/4")
    L.append(f"- 新增人民币贷款累计同比 {loan_txt} → {x['score_loan']}/6")
    if x.get("hh_increments"):
        L.append(f"- 居民中长期贷款单月增量 {x['hh_increments']}（亿元）→ {x['score_hh']}/5，{x['hh_note']}")
    else:
        L.append(f"- 居民中长期贷款：{x['hh_note']} → {x['score_hh']}/5")
    L.append("")
    x = d["周期"]["detail"]
    L.append("## ② 周期（定时序，20分）")
    ppi_txt = f"{x['ppi_yoy']:+.1f}%" if x.get("ppi_yoy") is not None else "待获取"
    pmi_txt = f"{x['pmi']:.1f}" if x.get("pmi") is not None else "待获取"
    L.append(f"- PPI同比 {ppi_txt}，连续改善 {x['ppi_up_months']} 个月 → {x['score_ppi_up']}/6；水平分 {x['score_ppi_level']}/3")
    L.append(f"- 制造业PMI {pmi_txt}，连续回升 {x['pmi_up_months']} 个月 → {x['score_pmi_level'] + x['score_pmi_up']:.1f}/3")
    if x.get("revenue_yoy") is not None:
        L.append(f"- 规上工业企业营业收入累计同比 {x['revenue_yoy']:+.1f}% → {x['score_revenue']}/4")
    if x.get("inventory_yoy") is not None:
        inv_tag = "去库存" if x["inventory_yoy"] < 0 else "库存累积" if x["inventory_yoy"] > 6 else "库存温和"
        L.append(f"- 产成品存货同比 {x['inventory_yoy']:+.1f}% → {x['score_inventory']}/4（{inv_tag}）")
    L.append("")
    x = d["政策方向"]["detail"]
    has_rr = bool(x["last_rrr"] and (today - datetime.date.fromisoformat(x["last_rrr"])).days <= 180)
    lpr_txt = f"LPR 1Y {x['lpr_1y']}% / 5Y {x['lpr_5y']}%（最近降息：{x['last_lpr_cut'] or '无'}）" if x.get("lpr_1y") is not None else "LPR 待获取"
    L.append("## ③ 政策方向（定下限，20分）")
    L.append(f"- 货币 {x['score_monetary']}/8（近180天降准：{'有' if has_rr else '无'}；{lpr_txt}）｜财政 {x['score_fiscal']}/6｜资本市场 {x['score_capital']}/6")
    pa = r.get("policy_alerts") or {}
    if pa.get("expiring_soon"):
        L.append(f"- ⚠️ 政策库即将过期 {len(pa['expiring_soon'])} 条（最近复核：{pa.get('last_reviewed_at')}）")
    for e in x["events"]:
        L.append(f"  - {e}")
    L.append("")
    x = d["政策落地"]["detail"]
    L.append("## ④ 政策落地（定节奏，11分）")
    gap_txt = f"{x['m1_m2_gap']:+.2f}pct" if x.get("m1_m2_gap") is not None else "待获取"
    L.append(f"- 工具直接性 {x['score_direct']:.1f}/7｜M1-M2剪刀差 {gap_txt}，收窄传导分 {x['score_transmit']}/4")
    L.append("")
    x = d["情绪"]["detail"]
    L.append("## ⑤ 情绪（定性价比，24分）")
    bn = f"{x['below_net_asset_ratio']:.2f}%" if x["below_net_asset_ratio"] is not None else "取数失败"
    L.append(f"- 破净率 {bn} → {x['score_bn']}/4")
    amt_txt = f"{x['amount_ratio']:.2f}" if x.get("amount_ratio") is not None else "待获取"
    L.append(f"- 成交额/60日均值 {amt_txt} → {x['score_amount']}/4")
    if x["fund_pct36m"] is not None:
        L.append(f"- 基金发行：近3月月均 {x['fund_recent_month_yi']:.0f} 亿份，近3年分位 {x['fund_pct36m']:.0f}% → {x['score_fund']}/4")
    if x["erp_pct10y"] is not None:
        L.append(f"- 股债性价比 ERP {x['erp']:.2f}%，10年分位 {x['erp_pct10y']:.0f}% → {x['score_erp']}/4")
    if x["margin_chg20"] is not None:
        L.append(f"- 融资余额20日变化 {x['margin_chg20']:+.2f}% → {x['score_margin']}/4")
    if x["up_ratio"] is not None:
        L.append(f"- 涨跌家数比 {x['up_ratio']*100:.0f}% → {x['score_updown']}/4")
    L.append("")
    L.append("---")
    L.append("*模型按“信贷→周期→政策方向→政策落地→情绪”顺序加权。技术参考，不构成投资建议。*")
    return "\n".join(L)


if __name__ == "__main__":
    raise SystemExit(run(strict_date="--strict-date" in sys.argv))

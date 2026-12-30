#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中国流动性 6 层级每日监控（100% 免费官方源：央行官网 + 外汇交易中心 CFETS + 上交所/腾讯 + akshare）。

覆盖原 Excel 6 层级：
- L1 政策利率与价格锚：央行 OMO 公告利率（隔夜/7天）、LPR 1Y/5Y、RRR
- L2 央行流动性供给：央行 OMO 当日/近 5 日操作量、央行资产负债表总资产（月度）
- L3 货币市场即时松紧（每日核心）：DR001/DR007、FR007/FDR007 及分层利差、Shibor、GC001/GC007 及交易所溢价
- L4 银行负债与准备金：AAA 商行债 1Y（NCD 代理）与 DR007 背离、银行准备金存款（月度）
- L5 财政与季节性缺口：政府存款与发行货币变动（月度）、自动税期/月末/季末日历扰动提示
- L6 广义货币信用传导 + 跨境利差：M1/M2 剪刀差、新增信贷、居民中长贷（复用底部模型）、中美 10Y 利差
"""
from __future__ import annotations

import bisect
import json
import math
import re
import sys
import urllib.parse
from datetime import date, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.http_utils import http_get_text
from src.common.json_utils import dump_json, safe_float
from src.common.tz import sh_timestamp, sh_today, sh_today_str

OUT_DIR = REPO_ROOT / "data" / "liquidity"
CN_DIR = OUT_DIR / "cn"
HH_LOAN_PATH = REPO_ROOT / "data" / "bottom" / "household_loan.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0"
MIN_HISTORY_ROWS = 30


def _http_get_text(url: str, referer: str = "", timeout: int = 12) -> str:
    headers = {"User-Agent": UA}
    if referer:
        headers["Referer"] = referer
    return http_get_text(url, headers=headers, timeout=timeout, retries=3)


def _lookup_le(series_map: dict[str, float], sorted_dates: list[str], dt: str) -> float | None:
    """Return latest value with date <= dt using binary search."""
    if not sorted_dates:
        return None
    idx = bisect.bisect_right(sorted_dates, dt) - 1
    if idx < 0:
        return None
    return series_map.get(sorted_dates[idx])


def detect_calendar_disturbance(d: date) -> list[str]:
    """Identify technical liquidity disturbances (tax period, month-end, quarter-end)."""
    tags: list[str] = []
    if 15 <= d.day <= 18:
        tags.append("税期扰动窗口(15-18日)")
    # Remaining weekdays in current month including d
    cur = d
    rem_wd = 0
    while cur.month == d.month:
        if cur.weekday() < 5:
            rem_wd += 1
        cur += timedelta(days=1)
    if d.month in (3, 6, 9, 12) and rem_wd <= 5:
        tags.append("季末跨季扰动")
    elif rem_wd <= 3:
        tags.append("月末跨月扰动")
    return tags


def fetch_pboc_omo(limit: int = 8) -> dict[str, Any]:
    """Parse recent PBOC open market operation notices."""
    from bs4 import BeautifulSoup

    idx_url = "https://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125431/125475/index.html"
    html = _http_get_text(idx_url, timeout=12)
    links = re.findall(r'href="([^"]+\.html)"[^>]*title="([^"]*公开市场[^"]*)"', html)
    ops: list[dict[str, Any]] = []
    for href, title in links[:limit]:
        u = urllib.parse.urljoin(idx_url, href)
        try:
            art = _http_get_text(u, timeout=10)
            txt = BeautifulSoup(art, "lxml").get_text(" ", strip=True)
            # Extract date
            dm = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", txt)
            dt = f"{int(dm.group(1)):04d}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}" if dm else ""
            # Match tenor, rate, amount cleanly (handles spaced numbers like "1. 25 %")
            items = []
            for m in re.finditer(r"(隔夜|7\s*天|14\s*天|28\s*天|1\s*个月)[^\d]{0,12}(\d\.\s*\d+)\s*%\s*([\d,]+)\s*亿元", txt):
                tenor = re.sub(r"\s+", "", m.group(1))
                rate = float(re.sub(r"\s+", "", m.group(2)))
                amt = float(m.group(3).replace(",", ""))
                items.append({"tenor": tenor, "rate": rate, "amount_yi": amt})
            if not items:
                # Fallback: match narrative "开展了1030亿元隔夜逆回购操作"
                m2 = re.search(r"开展了\s*([\d,]+)\s*亿元\s*(隔夜|7天|14天)", txt)
                if m2:
                    items.append({"tenor": m2.group(2), "rate": None, "amount_yi": float(m2.group(1).replace(",", ""))})
            if dt and items:
                ops.append({"date": dt, "title": title, "items": items, "total_yi": sum(x["amount_yi"] for x in items)})
        except Exception:
            continue
    ops.sort(key=lambda x: x["date"], reverse=True)
    latest_7d_rate = None
    latest_on_rate = None
    for op in ops:
        for it in op["items"]:
            if "7天" in it["tenor"] and it["rate"] is not None and latest_7d_rate is None:
                latest_7d_rate = it["rate"]
            if it["tenor"] == "隔夜" and it["rate"] is not None and latest_on_rate is None:
                latest_on_rate = it["rate"]
    last5_sum = sum(op["total_yi"] for op in ops[:5]) if ops else None
    return {
        "latest_date": ops[0]["date"] if ops else None,
        "latest_total_yi": ops[0]["total_yi"] if ops else None,
        "latest_items": ops[0]["items"] if ops else [],
        "latest_7d_rate": latest_7d_rate,
        "latest_on_rate": latest_on_rate,
        "last5_ops_sum_yi": last5_sum,
        "recent_ops": ops[:5],
    }


def _normalize_close_series(rows: list[tuple[str, float]]) -> list[tuple[str, float]]:
    dedup: dict[str, float] = {}
    for dt, val in rows:
        if not dt:
            continue
        fv = safe_float(val)
        if fv is not None and fv > 0:
            dedup[str(dt)[:10]] = fv
    return sorted(dedup.items())


def _fetch_tx_kline_close(sym: str, count: int = 120) -> list[tuple[str, float]]:
    url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={sym},day,,,{count}"
    d = json.loads(_http_get_text(url, referer="https://gu.qq.com/", timeout=10))
    arr = (d.get("data") or {}).get(sym, {}).get("day") or []
    out: list[tuple[str, float]] = []
    for r in arr:
        if len(r) >= 3:
            fv = safe_float(r[2])
            if fv is not None and fv > 0:
                out.append((str(r[0])[:10], fv))
    return _normalize_close_series(out)


def _fetch_em_kline_close(sym: str, count: int = 180) -> list[tuple[str, float]]:
    code = sym[2:] if sym.startswith(("sh", "sz")) else sym
    market = "1" if sym.startswith("sh") else "0"
    url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?"
        f"secid={market}.{code}&fields1=f1,f2&fields2=f51,f53&klt=101&fqt=0&end=20500101&lmt={count}"
    )
    d = json.loads(_http_get_text(url, referer="https://quote.eastmoney.com/", timeout=10))
    klines = ((d.get("data") or {}).get("klines")) or []
    out: list[tuple[str, float]] = []
    for ln in klines:
        parts = str(ln).split(",")
        if len(parts) >= 2:
            fv = safe_float(parts[1])
            if fv is not None and fv > 0:
                out.append((parts[0][:10], fv))
    return _normalize_close_series(out)


def _fetch_sina_kline_close(sym: str, count: int = 180) -> list[tuple[str, float]]:
    url = (
        f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen={count}"
    )
    arr = json.loads(_http_get_text(url, referer="https://finance.sina.com.cn/", timeout=10))
    out: list[tuple[str, float]] = []
    if isinstance(arr, list):
        for r in arr:
            if isinstance(r, dict):
                fv = safe_float(r.get("close"))
                dt = str(r.get("day") or "")[:10]
                if dt and fv is not None and fv > 0:
                    out.append((dt, fv))
    return _normalize_close_series(out)


def _fetch_sse_gc_close(sym: str, count: int = 180) -> list[tuple[str, float]]:
    """Fetch unadjusted SSE repo close series with fallback chain: Tencent -> Eastmoney -> Sina."""
    last_err: Exception | None = None
    for fetcher in (_fetch_tx_kline_close, _fetch_em_kline_close, _fetch_sina_kline_close):
        try:
            rows = fetcher(sym, count=count)
            if rows:
                return rows
        except Exception as e:
            last_err = e
            continue
    if last_err is not None:
        raise last_err
    return []


def _status_high_bad(val: float | None, warn_th: float, alert_th: float) -> str:
    if val is None:
        return "na"
    if val >= alert_th:
        return "alert"
    if val >= warn_th:
        return "warn"
    return "ok"


def _worst(statuses: list[str]) -> str:
    valid = [s for s in statuses if s in ("ok", "warn", "alert")]
    if not valid:
        return "na"
    if "alert" in valid:
        return "alert"
    if "warn" in valid:
        return "warn"
    return "ok"


def evaluate_cn_stance(
    dr007: float | None,
    anchor: float | None,
    r_dr_bp: float | None,
    gc_dr_bp: float | None,
    ncd_dr_bp: float | None = None,
) -> tuple[str, str]:
    """Compute overall CN money-market stance from DR vs policy anchor & stratification/NCD spreads."""
    if dr007 is None or anchor is None:
        return "na", "数据不足"
    dev_bp = round((dr007 - anchor) * 100.0, 6)
    if (
        dev_bp >= 40
        or (r_dr_bp is not None and r_dr_bp >= 35)
        or (gc_dr_bp is not None and gc_dr_bp >= 80)
        or (ncd_dr_bp is not None and ncd_dr_bp >= 60)
    ):
        return "alert", "偏紧"
    if (
        dev_bp >= 20
        or (r_dr_bp is not None and r_dr_bp >= 15)
        or (gc_dr_bp is not None and gc_dr_bp >= 30)
        or (ncd_dr_bp is not None and ncd_dr_bp >= 35)
    ):
        return "warn", "边际偏紧"
    if dev_bp <= 5 and (r_dr_bp is None or r_dr_bp < 10):
        return "ok", "宽松"
    return "ok", "中性"


def run() -> dict[str, Any]:
    import akshare as ak

    CN_DIR.mkdir(parents=True, exist_ok=True)
    today = sh_today()
    today_s = today.isoformat()
    health: dict[str, str] = {}

    # L1/L2: PBOC OMO
    omo: dict[str, Any] = {}
    try:
        omo = fetch_pboc_omo(limit=8)
        health["pboc_omo"] = "ok" if omo.get("latest_date") else "empty"
    except Exception as e:
        health["pboc_omo"] = f"err:{type(e).__name__}"

    # L1: LPR
    lpr_1y = lpr_5y = lpr_date = None
    try:
        df = ak.interest_rate_lpr_em()
        if df is not None and not df.empty:
            date_col = "日期" if "日期" in df.columns else ("TRADE_DATE" if "TRADE_DATE" in df.columns else df.columns[0])
            r = df.sort_values(date_col).iloc[-1]
            lpr_date = str(r[date_col])[:10]
            for c in df.columns:
                cu = c.upper()
                if "1年期LPR" in c or "LPR1Y" in cu:
                    lpr_1y = float(r[c])
                elif "5年期以上LPR" in c or "LPR5Y" in cu:
                    lpr_5y = float(r[c])
        health["lpr"] = "ok" if lpr_1y is not None else "empty"
    except Exception as e:
        health["lpr"] = f"err:{type(e).__name__}"

    # L1: RRR
    rrr_large = rrr_small = rrr_date = None
    try:
        df = ak.macro_china_reserve_requirement_ratio()
        if df is not None and not df.empty:
            if "生效时间" in df.columns:
                df = df.sort_values("生效时间", ascending=False)
            r = df.iloc[0]
            rrr_date = str(r["生效时间"])
            rrr_large = safe_float(r["大型金融机构-调整后"])
            rrr_small = safe_float(r["中小金融机构-调整后"])
        health["rrr"] = "ok" if rrr_large is not None else "empty"
    except Exception as e:
        health["rrr"] = f"err:{type(e).__name__}"

    # L2/L4/L5: PBOC Balance Sheet (monthly, with 1 retry on transient timeout)
    cb_month = cb_assets_t = cb_assets_mom_yi = None
    res_dep_t = res_dep_mom_yi = gov_dep_t = gov_dep_mom_yi = cic_t = cic_mom_yi = None
    try:
        df = None
        last_err: Exception | None = None
        for _ in range(2):
            try:
                df = ak.macro_china_central_bank_balance()
                if df is not None and not df.empty:
                    break
            except Exception as e:
                last_err = e
        if df is None and last_err is not None:
            raise last_err
        if df is not None and not df.empty:
            if "统计时间" in df.columns:
                df = df.sort_values("统计时间", ascending=False)
            r0 = df.iloc[0]
            r1 = df.iloc[1] if len(df) > 1 else None
            cb_month = str(r0["统计时间"])
            cb_assets_t = float(r0["总资产"]) / 1e4  # 亿元 -> 万亿
            res_dep_t = float(r0["其他存款性公司"]) / 1e4
            gov_dep_t = float(r0["政府存款"]) / 1e4
            cic_t = float(r0["发行货币"]) / 1e4
            if r1 is not None:
                cb_assets_mom_yi = float(r0["总资产"]) - float(r1["总资产"])
                res_dep_mom_yi = float(r0["其他存款性公司"]) - float(r1["其他存款性公司"])
                gov_dep_mom_yi = float(r0["政府存款"]) - float(r1["政府存款"])
                cic_mom_yi = float(r0["发行货币"]) - float(r1["发行货币"])
        health["cb_balance"] = "ok" if cb_month else "empty"
    except Exception as e:
        health["cb_balance"] = f"err:{type(e).__name__}"

    # L3: CFETS DR001 / DR007
    dr_date = dr001 = dr007 = dr014 = None
    try:
        d = json.loads(_http_get_text(
            "https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/currency/prr-md.json",
            referer="https://www.chinamoney.com.cn/",
        ))
        dr_date = str((d.get("data") or {}).get("showDateCN", ""))[:10]
        for rec in d.get("records") or []:
            pc = rec.get("productCode")
            val = float(rec["weightedRate"]) if rec.get("weightedRate") not in (None, "", "---") else None
            if pc == "DR001":
                dr001 = val
            elif pc == "DR007":
                dr007 = val
            elif pc == "DR014":
                dr014 = val
        health["cfets_dr"] = "ok" if dr007 is not None else "empty"
    except Exception as e:
        health["cfets_dr"] = f"err:{type(e).__name__}"

    # L3: CFETS Shibor
    shibor_date = shibor_on = shibor_1w = shibor_3m = None
    try:
        d = json.loads(_http_get_text(
            "https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/shibor/shibor.json",
            referer="https://www.chinamoney.com.cn/",
        ))
        shibor_date = str((d.get("data") or {}).get("showDateCN", ""))[:10]
        for rec in d.get("records") or []:
            tc = rec.get("termCode")
            v = float(rec["shibor"]) if rec.get("shibor") not in (None, "", "---") else None
            if tc == "O/N":
                shibor_on = v
            elif tc == "1W":
                shibor_1w = v
            elif tc == "3M":
                shibor_3m = v
        health["cfets_shibor"] = "ok" if shibor_1w is not None else "empty"
    except Exception as e:
        health["cfets_shibor"] = f"err:{type(e).__name__}"

    # L3: FR001/FR007/FDR001/FDR007 history (~250 days)
    repo_hist: dict[str, dict[str, float | None]] = {}
    fr007 = fdr007 = fr001 = fdr001 = repo_date = None
    try:
        s_dt = (today - timedelta(days=270)).strftime("%Y%m%d")
        e_dt = today.strftime("%Y%m%d")
        df = ak.interest_rate_repo_hist_cm(start_date=s_dt, end_date=e_dt)
        if df is not None and not df.empty:
            df = df.sort_values("date")
            for _, r in df.iterrows():
                dt = str(r["date"])[:10]
                repo_hist[dt] = {
                    "fr001": float(r["FR001"]) if r["FR001"] == r["FR001"] else None,
                    "fr007": float(r["FR007"]) if r["FR007"] == r["FR007"] else None,
                    "fdr001": float(r["FDR001"]) if r["FDR001"] == r["FDR001"] else None,
                    "fdr007": float(r["FDR007"]) if r["FDR007"] == r["FDR007"] else None,
                }
            last_dt = max(repo_hist.keys())
            repo_date = last_dt
            lr = repo_hist[last_dt]
            fr001, fr007, fdr001, fdr007 = lr["fr001"], lr["fr007"], lr["fdr001"], lr["fdr007"]
        health["repo_hist_cm"] = "ok" if repo_hist else "empty"
    except Exception as e:
        health["repo_hist_cm"] = f"err:{type(e).__name__}"

    # Fallback DR007 / DR001 if CFETS PRR endpoint fails
    if dr007 is None and fdr007 is not None:
        dr007, dr001, dr_date = fdr007, fdr001, repo_date

    # L3: Exchange GC001 / GC007 (Tencent unadjusted -> Eastmoney -> Sina)
    gc001_s: list[tuple[str, float]] = []
    gc007_s: list[tuple[str, float]] = []
    try:
        gc001_s = _fetch_sse_gc_close("sh204001", count=180)
        gc007_s = _fetch_sse_gc_close("sh204007", count=180)
        health["sse_gc"] = "ok" if gc007_s else "empty"
    except Exception as e:
        health["sse_gc"] = f"err:{type(e).__name__}"
    gc_date = gc007_s[-1][0] if gc007_s else None
    gc001 = gc001_s[-1][1] if gc001_s else None
    gc007 = gc007_s[-1][1] if gc007_s else None
    gc007_map = dict(gc007_s)

    # L4: 1Y AAA Commercial Bank Bond Yield (proxy for 1Y AAA NCD funding cost)
    ncd_date = ncd_1y = None
    try:
        s_dt = (today - timedelta(days=30)).strftime("%Y%m%d")
        e_dt = today.strftime("%Y%m%d")
        df = ak.bond_china_yield(start_date=s_dt, end_date=e_dt)
        if df is not None and not df.empty:
            sub = df[df["曲线名称"].astype(str).str.contains("商业银行普通债.*AAA", regex=True)].sort_values("日期")
            if not sub.empty:
                r = sub.iloc[-1]
                ncd_date = str(r["日期"])[:10]
                ncd_1y = safe_float(r["1年"])
        health["bond_aaa_1y"] = "ok" if ncd_1y is not None else "empty"
    except Exception as e:
        health["bond_aaa_1y"] = f"err:{type(e).__name__}"

    # L6: M1/M2 & New Loans & Household mid/long-term loans
    m1_m = m1_yoy = m2_yoy = m1_m2_gap = None
    try:
        df = ak.macro_china_money_supply_em()
        if df is not None and not df.empty:
            if "月份" in df.columns:
                df = df.sort_values("月份", ascending=False)
            r = df.iloc[0]
            m1_m = str(r["月份"])
            m2_yoy = safe_float(r["货币和准货币(M2)-同比增长"])
            m1_yoy = safe_float(r["货币(M1)-同比增长"])
            m1_m2_gap = (m1_yoy - m2_yoy) if (m1_yoy is not None and m2_yoy is not None) else None
        health["money_supply"] = "ok" if m1_yoy is not None else "empty"
    except Exception as e:
        health["money_supply"] = f"err:{type(e).__name__}"

    loan_m = loan_amt = loan_yoy = None
    try:
        df = ak.macro_china_new_financial_credit()
        if df is not None and not df.empty:
            if "月份" in df.columns:
                df = df.sort_values("月份", ascending=False)
            r = df.iloc[0]
            loan_m = str(r["月份"])
            loan_amt = safe_float(r["当月"])
            loan_yoy = safe_float(r["累计-同比增长"])
        health["new_loans"] = "ok" if loan_amt is not None else "empty"
    except Exception as e:
        health["new_loans"] = f"err:{type(e).__name__}"

    hh_month = hh_val = None
    if HH_LOAN_PATH.exists():
        try:
            with open(HH_LOAN_PATH, encoding="utf-8") as fp:
                hh = json.load(fp)
            raw = hh if isinstance(hh, list) else (hh.get("records") or [])
            recs = []
            for x in raw:
                v = safe_float(x.get("ytd_yi", x.get("increment_yi", x.get("value_yi"))))
                if x.get("status") == "ok" and v is not None:
                    recs.append((str(x["month"]), v))
            if recs:
                recs.sort()
                hh_month, hh_val = recs[-1]
            health["household_loan"] = "ok" if hh_val is not None else "empty"
        except Exception as e:
            health["household_loan"] = f"err:{type(e).__name__}"

    # Cross-border CN-US 10Y yield spread (independent latest lookup to avoid US timezone lag wiping spread)
    yield_map: dict[str, dict[str, float | None]] = {}
    cn10y_map: dict[str, float] = {}
    us10y_map: dict[str, float] = {}
    cn_us_date = cn10y_date = us10y_date = None
    cn10y = cn2y = cn_slope = us10y = cn_us_bp = None
    try:
        s_dt = (today - timedelta(days=270)).strftime("%Y%m%d")
        df = ak.bond_zh_us_yield_em(start_date=s_dt)
        if df is not None and not df.empty:
            df = df.sort_values("日期")
            for _, r in df.iterrows():
                dt = str(r["日期"])[:10]
                c10 = safe_float(r["中国国债收益率10年"])
                c2 = safe_float(r["中国国债收益率2年"])
                u10 = safe_float(r["美国国债收益率10年"])
                yield_map[dt] = {"cn10y": c10, "cn2y": c2, "us10y": u10}
                if c10 is not None:
                    cn10y_map[dt] = c10
                if u10 is not None:
                    us10y_map[dt] = u10
            for dt in sorted(yield_map.keys(), reverse=True):
                row_y = yield_map[dt]
                if cn10y is None and row_y["cn10y"] is not None:
                    cn10y_date = dt
                    cn10y = row_y["cn10y"]
                if cn2y is None and row_y["cn2y"] is not None:
                    cn2y = row_y["cn2y"]
                if us10y is None and row_y["us10y"] is not None:
                    us10y_date = dt
                    us10y = row_y["us10y"]
                if cn10y is not None and cn2y is not None and us10y is not None:
                    break
            cn_us_date = cn10y_date or us10y_date
            if cn10y is not None and cn2y is not None:
                cn_slope = (cn10y - cn2y) * 100.0
            if cn10y is not None and us10y is not None:
                cn_us_bp = (cn10y - us10y) * 100.0
        health["cn_us_yield"] = "ok" if (cn10y is not None and cn_us_bp is not None) else ("empty" if cn10y is None else "partial")
    except Exception as e:
        health["cn_us_yield"] = f"err:{type(e).__name__}"

    # Core failure guard: never overwrite good snapshots/history on total/core outage
    ok_cnt = sum(1 for v in health.values() if v == "ok")
    if ok_cnt == 0 or (dr007 is None and not repo_hist):
        raise RuntimeError(
            f"CN liquidity core sources unavailable (ok={ok_cnt}/{len(health)}, dr007={dr007}, repo_rows={len(repo_hist)})"
        )

    # Spreads & status checks (align DR tenor with policy anchor tenor!)
    if omo.get("latest_7d_rate") is not None:
        anchor = omo.get("latest_7d_rate")
        anchor_name = "7天逆回购"
        anchor_tenor = "7d"
    elif omo.get("latest_on_rate") is not None:
        anchor = omo.get("latest_on_rate")
        anchor_name = "隔夜逆回购"
        anchor_tenor = "on"
    else:
        anchor = None
        anchor_name = "政策锚"
        anchor_tenor = None

    if anchor_tenor == "on" and dr001 is not None:
        dr_ref = dr001
        dr_ref_name = "DR001"
    else:
        dr_ref = dr007
        dr_ref_name = "DR007"

    dr_dev_bp = (dr_ref - anchor) * 100.0 if (dr_ref is not None and anchor is not None) else None
    r_dr_bp = (fr007 - fdr007) * 100.0 if (fr007 is not None and fdr007 is not None) else None
    gc_dr_bp = (gc007 - dr007) * 100.0 if (gc007 is not None and dr007 is not None) else None
    ncd_dr_bp = (ncd_1y - dr007) * 100.0 if (ncd_1y is not None and dr007 is not None) else None

    st_dr = _status_high_bad(dr_dev_bp, 20.0, 40.0)
    st_rdr = _status_high_bad(r_dr_bp, 15.0, 35.0)
    st_gcdr = _status_high_bad(gc_dr_bp, 30.0, 80.0)
    st_ncd = _status_high_bad(ncd_dr_bp, 35.0, 60.0)
    st_cn_us = "ok" if (cn10y is not None and cn_us_bp is not None) else ("warn" if cn10y is not None else "na")
    overall_status, overall_label = evaluate_cn_stance(dr_ref, anchor, r_dr_bp, gc_dr_bp, ncd_dr_bp=ncd_dr_bp)
    disturbance_tags = detect_calendar_disturbance(today)

    # Build ~180d history aligned on repo_hist dates (with _lookup_le for yields)
    cn10y_dates = sorted(cn10y_map)
    us10y_dates = sorted(us10y_map)
    history: list[dict[str, Any]] = []
    for dt in sorted(repo_hist.keys())[-180:]:
        rp = repo_hist[dt]
        rdb = ((rp["fr007"] - rp["fdr007"]) * 100.0) if (rp.get("fr007") is not None and rp.get("fdr007") is not None) else None
        c10 = _lookup_le(cn10y_map, cn10y_dates, dt)
        u10 = _lookup_le(us10y_map, us10y_dates, dt)
        history.append({
            "date": dt,
            "fdr007": rp.get("fdr007"),
            "fr007": rp.get("fr007"),
            "r_dr_bp": round(rdb, 1) if rdb is not None else None,
            "gc007": gc007_map.get(dt),
            "cn10y": c10,
            "us10y": u10,
            "cn_us_bp": round((c10 - u10) * 100.0, 0) if (c10 is not None and u10 is not None) else None,
        })

    tiers = [
        {"id": 1, "name": "政策利率锚", "status": "ok" if anchor is not None else "na"},
        {"id": 2, "name": "央行投放", "status": "ok" if omo.get("latest_date") else "na"},
        {"id": 3, "name": "货币市场松紧", "status": _worst([st_dr, st_rdr, st_gcdr])},
        {"id": 4, "name": "银行负债", "status": st_ncd},
        {"id": 5, "name": "财政与季节", "status": "warn" if disturbance_tags else "ok"},
        {"id": 6, "name": "实体信用传导", "status": "ok" if m1_yoy is not None else "na"},
    ]

    summary = f"DR007 {dr007:.2f}%" if dr007 is not None else "DR007 待刷新"
    if dr_dev_bp is not None:
        summary += f"（{dr_ref_name}相对{anchor_name} {dr_dev_bp:+.0f}bp）"
    if r_dr_bp is not None:
        summary += f"｜FR007−FDR007 {r_dr_bp:+.0f}bp"
    if gc007 is not None:
        summary += f"｜GC007 {gc007:.2f}%"
    if cn_us_bp is not None:
        summary += f"｜中美10Y利差 {cn_us_bp:+.0f}bp"
    if disturbance_tags:
        summary += f"。提示：{'、'.join(disturbance_tags)}，单日波动勿误判政策转向。"

    cn_us_val_txt = (
        f"{cn10y:.2f}% / {cn_us_bp:+.0f}bp" if (cn10y is not None and cn_us_bp is not None)
        else (f"{cn10y:.2f}% / -" if cn10y is not None else "-")
    )
    cn_us_det_parts = []
    if cn_slope is not None:
        cn_us_det_parts.append(f"CN 10Y-2Y {cn_slope:+.0f}bp")
    if us10y is not None:
        us_tag = f"US10Y {us10y:.2f}%"
        if us10y_date and cn10y_date and us10y_date != cn10y_date:
            us_tag += f"({us10y_date})"
        cn_us_det_parts.append(us_tag)
    cn_us_detail = " | ".join(cn_us_det_parts) if cn_us_det_parts else "-"

    omo_items_txt = " / ".join(f"{x['tenor']} {x['rate']:.2f}% {x['amount_yi']:.0f}亿" if x["rate"] else f"{x['tenor']} {x['amount_yi']:.0f}亿" for x in omo.get("latest_items", []))
    indicators = [
        {"tier": "L1 政策利率", "code": "OMO_RATE", "name": f"央行{anchor_name}利率", "value": f"{anchor:.2f}%" if anchor is not None else "-", "detail": omo_items_txt or "-", "status": "ok" if anchor is not None else "na", "freq": "每交易日", "source": "中国人民银行"},
        {"tier": "L1 政策利率", "code": "LPR", "name": "LPR 1Y / 5Y", "value": f"{lpr_1y:.2f}% / {lpr_5y:.2f}%" if (lpr_1y is not None and lpr_5y is not None) else "-", "detail": "信贷利率定价锚", "status": "ok" if lpr_1y is not None else "na", "freq": "每月20日", "source": "外汇交易中心"},
        {"tier": "L1 政策利率", "code": "RRR", "name": "存款准备金率(大/中小)", "value": f"{rrr_large:.1f}% / {rrr_small:.1f}%" if (rrr_large is not None and rrr_small is not None) else "-", "detail": f"生效 {rrr_date}" if rrr_date else "-", "status": "ok" if rrr_large is not None else "na", "freq": "按调整", "source": "中国人民银行"},
        {"tier": "L2 央行投放", "code": "OMO_AMT", "name": "公开市场当日操作量", "value": f"{omo['latest_total_yi']:.0f} 亿元" if omo.get("latest_total_yi") is not None else "-", "detail": f"近5次累计 {omo['last5_ops_sum_yi']:.0f} 亿" if omo.get("last5_ops_sum_yi") is not None else "-", "status": "ok" if omo.get("latest_total_yi") is not None else "na", "freq": "每交易日", "source": f"央行 ({omo.get('latest_date') or '-'})"},
        {"tier": "L2 央行投放", "code": "CB_ASSETS", "name": "央行总资产", "value": f"{cb_assets_t:.2f} 万亿" if cb_assets_t is not None else "-", "detail": f"环比 {cb_assets_mom_yi:+.0f} 亿" if cb_assets_mom_yi is not None else "-", "status": "ok" if cb_assets_t is not None else "na", "freq": "月度", "source": f"央行 ({cb_month or '-'})"},
        {"tier": "L3 货币市场", "code": "DR001_007", "name": "DR001 / DR007（银行间）", "value": f"{dr001:.2f}% / {dr007:.2f}%" if (dr001 is not None and dr007 is not None) else "-", "detail": f"{dr_ref_name}相对{anchor_name} {dr_dev_bp:+.0f}bp" if dr_dev_bp is not None else "-", "status": st_dr, "freq": "每交易日", "source": f"CFETS ({dr_date or '-'})"},
        {"tier": "L3 货币市场", "code": "R_DR_SP", "name": "FR007 − FDR007 分层利差", "value": f"{r_dr_bp:+.0f} bp" if r_dr_bp is not None else "-", "detail": f"FR007 {fr007:.2f}% vs FDR007 {fdr007:.2f}%" if (fr007 is not None and fdr007 is not None) else "-", "status": st_rdr, "freq": "每交易日", "source": f"CFETS ({repo_date or '-'})"},
        {"tier": "L3 货币市场", "code": "GC001_007", "name": "GC001 / GC007（交易所）", "value": f"{gc001:.2f}% / {gc007:.2f}%" if (gc001 is not None and gc007 is not None) else "-", "detail": f"GC007−DR007 {gc_dr_bp:+.0f}bp" if gc_dr_bp is not None else "-", "status": st_gcdr, "freq": "每交易日", "source": f"上交所 ({gc_date or '-'})"},
        {"tier": "L3 货币市场", "code": "SHIBOR", "name": "Shibor O/N · 1W · 3M", "value": f"{shibor_on:.2f}% / {shibor_1w:.2f}% / {shibor_3m:.2f}%" if (shibor_on is not None and shibor_1w is not None and shibor_3m is not None) else "-", "detail": "银行无担保拆借报价", "status": "ok" if shibor_1w is not None else "na", "freq": "每交易日", "source": f"CFETS ({shibor_date or '-'})"},
        {"tier": "L4 银行负债", "code": "NCD_PROXY", "name": "AAA商行债1Y [代理 NCD]", "value": f"{ncd_1y:.2f}%" if ncd_1y is not None else "-", "detail": f"较DR007利差 {ncd_dr_bp:+.0f}bp" if ncd_dr_bp is not None else "-", "status": st_ncd, "freq": "每交易日", "source": f"中债 ({ncd_date or '-'})"},
        {"tier": "L4 银行负债", "code": "RES_DEP", "name": "其他存款性公司存款(准备金)", "value": f"{res_dep_t:.2f} 万亿" if res_dep_t is not None else "-", "detail": f"环比 {res_dep_mom_yi:+.0f} 亿" if res_dep_mom_yi is not None else "-", "status": "ok" if res_dep_t is not None else "na", "freq": "月度", "source": f"央行 ({cb_month or '-'})"},
        {"tier": "L5 财政季节", "code": "GOV_DEP", "name": "政府存款 / 发行货币", "value": f"{gov_dep_t:.2f}T / {cic_t:.2f}T" if (gov_dep_t is not None and cic_t is not None) else "-", "detail": f"财政环比 {gov_dep_mom_yi:+.0f}亿(增=抽水)" if gov_dep_mom_yi is not None else "-", "status": "warn" if disturbance_tags else ("ok" if gov_dep_t is not None else "na"), "freq": "月度+日历", "source": f"央行 ({cb_month or '-'})"},
        {"tier": "L5 财政季节", "code": "CAL_TAG", "name": "日历技术扰动检测", "value": " / ".join(disturbance_tags) if disturbance_tags else "无特殊窗口", "detail": "税期(15-18日)/月末/季末防误判", "status": "warn" if disturbance_tags else "ok", "freq": "每日", "source": "自动日历"},
        {"tier": "L6 信用传导", "code": "M1_M2", "name": "M1 / M2 同比（剪刀差）", "value": f"{m1_yoy:.1f}% / {m2_yoy:.1f}%" if (m1_yoy is not None and m2_yoy is not None) else "-", "detail": f"M1−M2 = {m1_m2_gap:+.1f}%" if m1_m2_gap is not None else "-", "status": "ok" if m1_yoy is not None else "na", "freq": "月度", "source": f"东财 ({m1_m or '-'})"},
        {"tier": "L6 信用传导", "code": "LOAN", "name": "新增人民币贷款(当月) / 居民中长贷(年内累计)", "value": f"{loan_amt:.0f}亿 / {hh_val:.0f}亿" if (loan_amt is not None and hh_val is not None) else (f"{loan_amt:.0f}亿" if loan_amt is not None else "-"), "detail": f"累计同比 {loan_yoy:+.1f}% ({hh_month or '-'})" if loan_yoy is not None else "-", "status": "ok" if loan_amt is not None else "na", "freq": "月度", "source": f"央行/东财 ({loan_m or '-'})"},
        {"tier": "L6 跨境锚", "code": "CN_US_10Y", "name": "中债10Y / 中美10Y利差", "value": cn_us_val_txt, "detail": cn_us_detail, "status": st_cn_us, "freq": "每交易日", "source": f"东财 ({cn_us_date or '-'})"},
    ]

    payload = {
        "date": today_s,
        "data_date": dr_date or repo_date or gc_date,
        "generated_at": sh_timestamp(),
        "overall_status": overall_status,
        "overall_label": overall_label,
        "disturbance_tags": disturbance_tags,
        "summary": summary,
        "key": {
            "omo_anchor": anchor,
            "anchor_tenor": anchor_tenor,
            "dr_ref_name": dr_ref_name,
            "dr001": dr001,
            "dr007": dr007,
            "dr_dev_bp": round(dr_dev_bp, 1) if dr_dev_bp is not None else None,
            "fr007": fr007,
            "fdr007": fdr007,
            "r_dr_bp": round(r_dr_bp, 1) if r_dr_bp is not None else None,
            "gc001": gc001,
            "gc007": gc007,
            "gc_dr_bp": round(gc_dr_bp, 1) if gc_dr_bp is not None else None,
            "ncd_1y_proxy": ncd_1y,
            "m1_yoy": m1_yoy,
            "m2_yoy": m2_yoy,
            "cn10y": cn10y,
            "us10y": us10y,
            "cn_us_bp": round(cn_us_bp, 0) if cn_us_bp is not None else None,
        },
        "tiers": tiers,
        "indicators": indicators,
        "data_health": health,
    }

    with open(CN_DIR / f"{today_s}.json", "w", encoding="utf-8") as fp:
        dump_json(payload, fp, ensure_ascii=False, indent=2)
    with open(CN_DIR / "latest.json", "w", encoding="utf-8") as fp:
        dump_json(payload, fp, ensure_ascii=False, indent=2)
    hist_path = OUT_DIR / "cn_history.json"
    if len(history) >= MIN_HISTORY_ROWS or (not hist_path.exists() and len(history) > 0):
        with open(hist_path, "w", encoding="utf-8") as fp:
            dump_json(history, fp, ensure_ascii=False)
    else:
        print(
            f"[cn_liquidity] WARN: history rows ({len(history)}) < {MIN_HISTORY_ROWS}; preserving existing cn_history.json",
            file=sys.stderr,
        )

    print(
        f"[cn_liquidity] {today_s} (data={payload['data_date']}) | {overall_label} | "
        f"DR007={dr007}% | R-DR={payload['key']['r_dr_bp']}bp | GC007={gc007}% | CN-US10Y={payload['key']['cn_us_bp']}bp"
    )
    return payload


if __name__ == "__main__":
    run()

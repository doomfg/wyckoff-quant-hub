#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch current HS300 constituents + 45-stock pool union (2015-01-01 to latest closed bar).

Uses uniform multiplicative total-return adjustment (`adjust="hfq"`) via
`ak.stock_zh_a_hist_tx` for all 336 stocks to avoid additive `qfq` distortion
on high-dividend blue chips (e.g. sh600519, sh600036, sh601088, sz000333).

Outputs:
- config/universe_hs300.json (tracked: 300 constituents)
- research/data_hs300/{code}.csv (gitignored: clean hfq daily OHLCV + turnover + amount, vol in shares)
- research/hs300_data_audit.json (tracked: coverage & integrity summary)
"""
from __future__ import annotations

import csv
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from src.common.market_data import _fetch_sina_kline
from src.common.tz import is_market_closed_sh, sh_timestamp, sh_today, sh_today_str

UNI_45_PATH = REPO_ROOT / "config" / "universe_45.json"
UNI_HS300_PATH = REPO_ROOT / "config" / "universe_hs300.json"
DATA_45_DIR = REPO_ROOT / "data" / "market"
OUT_DIR = REPO_ROOT / "research" / "data_hs300"
AUDIT_PATH = REPO_ROOT / "research" / "hs300_data_audit.json"
CSV_HEADER = ["date", "open", "close", "high", "low", "vol", "turnover", "amount"]


def detect_board(code: str) -> str:
    if code.startswith("sh688"):
        return "科创板"
    if code.startswith(("sz300", "sz301", "sz302")):
        return "创业板"
    if code.startswith("bj"):
        return "北交所"
    if code.startswith("sh60"):
        return "沪市主板"
    if code.startswith("sz00"):
        return "深市主板"
    return "A股"


def limit_pct_for(code: str) -> float:
    if code.startswith("bj"):
        return 0.30
    if code.startswith(("sh688", "sz300", "sz301", "sz302")):
        return 0.20
    return 0.10


def fetch_hs300_constituents() -> list[dict[str, Any]]:
    import akshare as ak
    df = ak.index_stock_cons_csindex(symbol="000300")
    stocks = []
    for _, r in df.iterrows():
        sym = str(r["成分券代码"]).strip().zfill(6)
        ex = str(r["交易所"])
        prefix = "sh" if "上海" in ex else "sz"
        code = prefix + sym
        name = str(r["成分券名称"]).strip()
        stocks.append({
            "code": code,
            "symbol": sym,
            "name": name,
            "board": detect_board(code),
            "min_lot": 200 if code.startswith("sh688") else 100,
            "limit_pct": 20 if code.startswith(("sh688", "sz300", "sz301", "sz302")) else 10,
        })
    stocks.sort(key=lambda x: x["code"])
    assert len(stocks) == 300, f"Expected 300 HS300 stocks, got {len(stocks)}"
    payload = {
        "updated_at": sh_timestamp(),
        "index": "sh000300",
        "count": len(stocks),
        "stocks": stocks,
    }
    with open(UNI_HS300_PATH, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    return stocks


def check_csv_integrity(p: Path, code: str) -> tuple[bool, dict[str, Any]]:
    if not p.exists() or p.stat().st_size < 1000:
        return False, {"reason": "missing_or_tiny"}
    try:
        with open(p, encoding="utf-8") as fp:
            reader = csv.reader(fp)
            header = next(reader, None)
            if header != CSV_HEADER:
                return False, {"reason": "bad_header", "header": header}
            rows = list(reader)
        if len(rows) < 50:
            return False, {"reason": "too_few_rows", "rows": len(rows)}
        lim = limit_pct_for(code)
        min_low = float("inf")
        prev_c = None
        extreme_days = 0
        vwap_samples = []
        for idx, r in enumerate(rows):
            o, c, h, l = float(r[1]), float(r[2]), float(r[3]), float(r[4])
            v, _to, amt = float(r[5]), float(r[6]), float(r[7])
            if l < min_low:
                min_low = l
            if l <= 0 or c <= 0:
                return False, {"reason": "non_positive_price", "min_low": min_low}
            if prev_c is not None and prev_c > 0 and idx >= 5:
                ret = abs(c / prev_c - 1.0)
                if ret > lim + 0.025:
                    extreme_days += 1
            prev_c = c
            if v > 0 and amt > 0 and idx >= len(rows) - 20:
                vwap_samples.append(amt / v)
        ok = (min_low > 0.0) and (extreme_days <= 3)
        info = {
            "rows": len(rows),
            "first": rows[0][0],
            "last": rows[-1][0],
            "min_low": round(min_low, 4),
            "extreme_days": extreme_days,
            "recent_median_vwap": round(statistics.median(vwap_samples), 2) if vwap_samples else None,
        }
        return ok, info
    except Exception as e:
        return False, {"reason": f"{type(e).__name__}: {str(e)[:80]}"}


def fetch_ak_hfq_rows(code: str, start_date: str, end_date: str) -> list[list[Any]]:
    import akshare as ak
    df = ak.stock_zh_a_hist_tx(symbol=code, start_date=start_date, end_date=end_date, adjust="hfq")
    if df is None or df.empty:
        return []
    cols = {c.lower(): c for c in df.columns}
    d_col = cols["date"]
    o_col = cols["open"]
    c_col = cols["close"]
    h_col = cols["high"]
    l_col = cols["low"]
    v_col = cols.get("volume") or cols.get("vol")
    t_col = cols.get("turnover")
    a_col = cols.get("amount")
    if v_col is None:
        raise ValueError(f"Missing volume column for {code}: {list(df.columns)}")
    out = []
    for _, r in df.iterrows():
        d = str(r[d_col])[:10]
        o = float(r[o_col])
        c = float(r[c_col])
        h = float(r[h_col])
        l = float(r[l_col])
        v = float(r[v_col]) if r[v_col] == r[v_col] else 0.0
        to = float(r[t_col]) if (t_col and r[t_col] == r[t_col]) else 0.0
        amt = float(r[a_col]) if (a_col and r[a_col] == r[a_col]) else 0.0
        if c > 0 and l > 0:
            out.append([d, o, c, h, l, v, to, amt])
    return out


def fetch_one(code: str, name: str, end_str: str, today_s: str, closed: bool) -> dict[str, Any]:
    dst = OUT_DIR / f"{code}.csv"
    ok, _info = check_csv_integrity(dst, code)
    if ok:
        return {"code": code, "status": "cached"}

    last_err = None
    for attempt in range(3):
        try:
            rows = fetch_ak_hfq_rows(code, "20150101", end_str)
            if not closed:
                rows = [r for r in rows if r[0] < today_s]
            if rows:
                by_d = {r[0]: r for r in rows}
                ordered = [by_d[k] for k in sorted(by_d)]
                with open(dst, "w", newline="", encoding="utf-8") as fp:
                    w = csv.writer(fp)
                    w.writerow(CSV_HEADER)
                    w.writerows(ordered)
                return {"code": code, "status": "fetched_hfq", "rows": len(ordered)}
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:100]}"
            time.sleep(0.5 * (attempt + 1))

    # Fallback only for BSE (e.g. bj920298 recent 2026 IPO with no dividends/splits)
    if code.startswith("bj"):
        try:
            srows = _fetch_sina_kline(code, datalen=240)
            if not closed:
                srows = [r for r in srows if r[0] < today_s]
            if srows:
                by_d = {r[0]: [r[0], r[1], r[2], r[3], r[4], r[5], 0.0, 0.0] for r in srows if r[2] > 0 and r[4] > 0}
                ordered = [by_d[k] for k in sorted(by_d)]
                with open(dst, "w", newline="", encoding="utf-8") as fp:
                    w = csv.writer(fp)
                    w.writerow(CSV_HEADER)
                    w.writerows(ordered)
                return {"code": code, "status": "fetched_sina_bj_fallback", "rows": len(ordered)}
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:100]}"

    return {"code": code, "name": name, "status": "failed", "error": last_err}


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    today_s = sh_today_str()
    end_str = sh_today().strftime("%Y%m%d")
    closed = is_market_closed_sh()

    if UNI_HS300_PATH.exists():
        with open(UNI_HS300_PATH, encoding="utf-8") as fp:
            hs300 = json.load(fp)["stocks"]
    else:
        hs300 = fetch_hs300_constituents()
    with open(UNI_45_PATH, encoding="utf-8") as fp:
        uni45 = json.load(fp)["stocks"]

    union: dict[str, str] = {}
    for s in hs300:
        union[s["code"]] = s["name"]
    for s in uni45:
        union[s["code"]] = s["name"]

    # Keep benchmark sh000300 copied from data/market/
    bench_src = DATA_45_DIR / "sh000300.csv"
    bench_dst = OUT_DIR / "sh000300.csv"
    with open(bench_src, encoding="utf-8") as fp:
        bench_rows = list(csv.reader(fp))
    with open(bench_dst, "w", newline="", encoding="utf-8") as fp:
        w = csv.writer(fp)
        w.writerows(bench_rows)

    print(f"[hs300-hfq] HS300={len(hs300)} | Pool45={len(uni45)} | Union={len(union)}", flush=True)
    failed = []
    counts: dict[str, int] = {}
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_one, c, n, end_str, today_s, closed): c for c, n in union.items()}
        done = 0
        for fut in as_completed(futs):
            res = fut.result()
            st = res["status"]
            counts[st] = counts.get(st, 0) + 1
            if st == "failed":
                failed.append(res)
            done += 1
            if done % 50 == 0 or done == len(union):
                print(f"  [hs300-hfq] progress {done}/{len(union)} ({time.time()-t0:.1f}s) counts={counts}", flush=True)

    # Full integrity audit
    row_counts = []
    short_stocks = []
    first_dates = []
    last_dates = []
    distorted = []
    non_pos = []
    board_vwap: dict[str, list[float]] = {}
    for c in sorted(union.keys()):
        p = OUT_DIR / f"{c}.csv"
        ok, info = check_csv_integrity(p, c)
        if "rows" not in info:
            distorted.append({"code": c, "name": union[c], **info})
            continue
        row_counts.append(info["rows"])
        first_dates.append(info["first"])
        last_dates.append(info["last"])
        if info["min_low"] <= 0:
            non_pos.append({"code": c, "name": union[c], **info})
        if info["extreme_days"] > 3 or not ok:
            distorted.append({"code": c, "name": union[c], **info})
        if info["rows"] < 250:
            short_stocks.append({"code": c, "name": union[c], "rows": info["rows"], "first": info["first"]})
        if info["recent_median_vwap"] is not None:
            b = detect_board(c)
            board_vwap.setdefault(b, []).append(info["recent_median_vwap"])

    row_counts.sort()
    median_rows = row_counts[len(row_counts) // 2] if row_counts else 0
    board_vwap_summary = {
        b: {
            "count": len(vals),
            "min": round(min(vals), 2),
            "median": round(statistics.median(vals), 2),
            "max": round(max(vals), 2),
        }
        for b, vals in sorted(board_vwap.items())
    }

    audit = {
        "generated_at": sh_timestamp(),
        "adjust": "hfq",
        "source": "ak.stock_zh_a_hist_tx (adjust='hfq'), bj fallback sina",
        "columns": CSV_HEADER,
        "hs300_count": len(hs300),
        "pool45_count": len(uni45),
        "union_count": len(union),
        "overlap_count": len(hs300) + len(uni45) - len(union),
        "succeeded": len(union) - len(failed),
        "failed_count": len(failed),
        "failed": failed,
        "status_counts": counts,
        "median_rows": median_rows,
        "min_rows": min(row_counts) if row_counts else 0,
        "max_rows": max(row_counts) if row_counts else 0,
        "earliest_first_date": min(first_dates) if first_dates else None,
        "latest_last_date": max(last_dates) if last_dates else None,
        "non_positive_price_count": len(non_pos),
        "distortion_gt3_extreme_days_count": len(distorted),
        "distorted_samples": distorted[:20],
        "board_recent_vwap_check": board_vwap_summary,
        "short_lt250": short_stocks,
    }
    with open(AUDIT_PATH, "w", encoding="utf-8") as fp:
        json.dump(audit, fp, ensure_ascii=False, indent=2)
    print(
        f"[DONE] audit saved: succeeded={audit['succeeded']}/{audit['union_count']} "
        f"median_rows={median_rows} non_pos={len(non_pos)} distorted={len(distorted)}",
        flush=True,
    )
    print("[VWAP check by board]", json.dumps(board_vwap_summary, ensure_ascii=False), flush=True)
    if distorted:
        print("[DISTORTED SAMPLES]", distorted[:10], flush=True)
    return 0 if (len(failed) == 0 and len(non_pos) == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())

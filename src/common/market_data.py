# -*- coding: utf-8 -*-
"""Unified free market data loader & updater (336 A-shares: HS300 ∪ Pool45 + HS300 benchmark).

Key features:
1. Merged universe: config/universe_hs300.json (300) ∪ config/universe_45.json (45) = 336 unique stocks.
2. Standardized CSV naming: data/market/{code}.csv (immune to stock renames).
3. qfq split/dividend seam guard:
   - For HS300-only stocks (new or seam refetch): Tencent fqkline count=1000 (~641-1000 clean qfq
     bars, zero additive-qfq distortion on high-dividend blue chips, proper sh688 share multiplier),
     with akshare 20230101 fallback.
   - For Pool45 stocks: keeps existing anti-truncation guard from 20040101 so long history is preserved.
4. Concurrent updates via ThreadPoolExecutor(max_workers=6) (~20-35s for 337 symbols).
5. Retry + Sina fallback for BSE (bj*), drops today's incomplete intraday bar before 15:05 CST.
6. Explicit freshness & failure tracking saved to data/market/_update_status.json.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import atomic_write_json, atomic_write_text, dump_json
from src.common.tz import is_market_closed_sh, sh_timestamp, sh_today, sh_today_str

CONFIG_UNIVERSE_45 = REPO_ROOT / "config" / "universe_45.json"
CONFIG_UNIVERSE_HS300 = REPO_ROOT / "config" / "universe_hs300.json"
MARKET_DIR = REPO_ROOT / "data" / "market"
STATUS_FILE = MARKET_DIR / "_update_status.json"
QFQ_ADJ_FILE = MARKET_DIR / "_qfq_adjustments.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"


def load_universe() -> dict[str, Any]:
    """Load merged 336-stock universe (HS300 ∪ Pool45) with pool membership tags."""
    with open(CONFIG_UNIVERSE_45, encoding="utf-8") as fp:
        u45 = json.load(fp)
    bench = u45.get("benchmark") or {"code": "sh000300", "name": "沪深300"}

    hs_map: dict[str, dict[str, Any]] = {}
    if CONFIG_UNIVERSE_HS300.exists():
        with open(CONFIG_UNIVERSE_HS300, encoding="utf-8") as fp:
            u300 = json.load(fp)
        for s in u300.get("stocks", []):
            hs_map[s["code"]] = dict(s)

    p45_map: dict[str, dict[str, Any]] = {s["code"]: dict(s) for s in u45.get("stocks", [])}
    all_codes = sorted(set(hs_map.keys()) | set(p45_map.keys()))

    stocks: list[dict[str, Any]] = []
    for code in all_codes:
        in_hs = code in hs_map
        in_p45 = code in p45_map
        # Prefer Pool45 metadata for Pool45 entries, supplement from HS300
        base = dict(p45_map[code]) if in_p45 else dict(hs_map[code])
        if in_hs and in_p45:
            tag = "HS300+Pool45"
        elif in_hs:
            tag = "HS300"
        else:
            tag = "Pool45"
        base["in_hs300"] = in_hs
        base["in_pool45"] = in_p45
        base["pool_tag"] = tag
        base["min_lot"] = 200 if code.startswith("sh688") else int(base.get("min_lot", 100))
        if "ST" in str(base.get("name", "")).upper():
            base["limit_pct"] = 5
        elif code.startswith("bj"):
            base["limit_pct"] = 30
        elif code.startswith(("sh688", "sz300", "sz301", "sz302")):
            base["limit_pct"] = 20
        else:
            base["limit_pct"] = int(base.get("limit_pct", 10))
        stocks.append(base)

    return {
        "version": "v6",
        "benchmark": bench,
        "count": len(stocks),
        "hs300_count": len(hs_map),
        "pool45_count": len(p45_map),
        "stocks": stocks,
    }


def universe_map() -> dict[str, dict[str, Any]]:
    u = load_universe()
    return {s["code"]: s for s in u["stocks"]}


def benchmark_code() -> str:
    return load_universe()["benchmark"]["code"]


def read_csv_bars(code: str, drop_intraday: bool = True) -> list[dict[str, Any]]:
    p = MARKET_DIR / f"{code}.csv"
    if not p.exists():
        return []
    today_s = sh_today_str()
    market_closed = is_market_closed_sh()
    rows: list[dict[str, Any]] = []
    with open(p, encoding="utf-8") as fp:
        for x in csv.DictReader(fp):
            d = (x.get("date") or "").strip()[:10]
            if not d:
                continue
            if drop_intraday and d == today_s and not market_closed:
                continue
            try:
                o = float(x["open"])
                c = float(x["close"])
                h = float(x["high"])
                l = float(x["low"])
                v = float(x.get("vol") or x.get("volume") or 0)
            except (KeyError, ValueError, TypeError):
                continue
            if o > 0 and c > 0 and l > 0 and h >= max(o, c) and l <= min(o, c) and v >= 0:
                rows.append({"date": d, "o": o, "c": c, "h": h, "l": l, "v": v})
    rows.sort(key=lambda r: r["date"])
    return rows


def _write_csv_bars(code: str, rows: list[tuple[str, float, float, float, float, float]]) -> None:
    MARKET_DIR.mkdir(parents=True, exist_ok=True)
    p = MARKET_DIR / f"{code}.csv"
    by_date = {
        r[0]: r for r in rows
        if r[0] and r[1] > 0 and r[2] > 0 and r[4] > 0 and r[3] >= max(r[1], r[2]) and r[4] <= min(r[1], r[2]) and r[5] >= 0
    }
    ordered = [by_date[k] for k in sorted(by_date)]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["date", "open", "close", "high", "low", "vol"])
    w.writerows(ordered)
    atomic_write_text(p, buf.getvalue(), encoding="utf-8", newline="")


def _fetch_tencent_kline(code: str, count: int = 120, is_index: bool = False) -> list[tuple[str, float, float, float, float, float]]:
    """Direct Tencent fqkline fetch. Converts volume from lots (手) to shares (股),
    except STAR Market (sh688xxx) which Tencent already returns in shares."""
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{count},qfq"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    node = data.get("data", {}).get(code, {})
    k = node.get("qfqday") or node.get("day") or []
    mult = 1.0 if code.startswith("sh688") else 100.0
    out = []
    for r in k:
        if len(r) < 6:
            continue
        try:
            out.append((str(r[0])[:10], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]) * mult))
        except (ValueError, TypeError):
            continue
    return out


def _fetch_sina_kline(code: str, datalen: int = 120) -> list[tuple[str, float, float, float, float, float]]:
    """Sina public K-line API (reliable for BSE/北交所 stocks like bj920298). Volume in shares."""
    url = (
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/"
        f"CN_MarketDataService.getKLineData?symbol={code}&scale=240&ma=no&datalen={datalen}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", "ignore")
    lb, rb = raw.find("["), raw.rfind("]")
    if lb < 0 or rb <= lb:
        return []
    arr = json.loads(raw[lb : rb + 1])
    out = []
    for x in arr:
        try:
            out.append((str(x["day"])[:10], float(x["open"]), float(x["close"]),
                        float(x["high"]), float(x["low"]), float(x["volume"])))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def _fetch_ak_hist_tx(code: str, start_date: str, end_date: str, is_index: bool = False) -> list[tuple[str, float, float, float, float, float]]:
    import akshare as ak
    if is_index:
        df = ak.stock_zh_index_daily_tx(symbol=code)
        if df is None or len(df) == 0:
            return []
        cols = {c.lower(): c for c in df.columns}
        vol_col = cols.get("volume") or cols.get("vol")
        if not vol_col:
            raise ValueError(f"Missing volume column for {code}")
        s_iso = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"
        e_iso = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}"
        out = []
        for _, r in df.iterrows():
            d = str(r[cols["date"]])[:10]
            if s_iso <= d <= e_iso:
                out.append((d, float(r[cols["open"]]), float(r[cols["close"]]),
                            float(r[cols["high"]]), float(r[cols["low"]]), float(r[vol_col])))
        return out
    df = ak.stock_zh_a_hist_tx(symbol=code, start_date=start_date, end_date=end_date, adjust="qfq")
    if df is None or len(df) == 0:
        return []
    cols = {c.lower(): c for c in df.columns}
    vol_col = cols.get("volume") or cols.get("vol")
    if not vol_col:
        raise ValueError(f"Missing volume column for {code}")
    out = []
    for _, r in df.iterrows():
        d = str(r[cols["date"]])[:10]
        v = float(r[vol_col])
        out.append((d, float(r[cols["open"]]), float(r[cols["close"]]),
                    float(r[cols["high"]]), float(r[cols["low"]]), v))
    return out


def _fetch_bars_with_retry(code: str, start_date: str, end_date: str, is_index: bool = False, count_override: int | None = None, retries: int = 3) -> list[tuple[str, float, float, float, float, float]]:
    last_err: Exception | None = None
    if code.startswith("bj"):
        for attempt in range(retries):
            try:
                rows = _fetch_sina_kline(code, datalen=240 if start_date <= "20250101" else 100)
                if rows:
                    return rows
            except Exception as e:
                last_err = e
                time.sleep(0.4 * (attempt + 1))

    if is_index:
        cnt = count_override or (1500 if start_date <= "20210101" else 160)
        for attempt in range(retries):
            try:
                rows = _fetch_tencent_kline(code, count=cnt, is_index=True)
                if rows:
                    return rows
            except Exception as e:
                last_err = e
                time.sleep(0.4 * (attempt + 1))

    cnt = count_override or (1000 if start_date <= "20240101" else 100)
    for attempt in range(retries):
        try:
            if not is_index:
                rows = _fetch_tencent_kline(code, count=cnt, is_index=False)
                if rows:
                    if count_override is not None:
                        return rows
                    s_iso = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"
                    e_iso = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}"
                    filtered = [r for r in rows if s_iso <= r[0] <= e_iso]
                    if filtered:
                        return filtered
            rows = _fetch_ak_hist_tx(code, start_date, end_date, is_index=is_index)
            if rows:
                return rows
        except Exception as e:
            last_err = e
            time.sleep(0.4 * (attempt + 1))
    # Final fallback (never fall back to unadjusted Sina for SH/SZ stocks)
    try:
        return _fetch_ak_hist_tx(code, start_date, end_date, is_index=is_index)
    except Exception as e:
        raise last_err or e


def _has_corrupted_history(old_rows: list[dict[str, Any]], code: str, is_index: bool = False) -> bool:
    """Detect Sina 240-bar truncation, severe ex-div cliffs (>=2025), or index 100x volume seams."""
    if not old_rows:
        return False
    if is_index:
        vols = [float(r["v"]) for r in old_rows if r.get("v", 0) > 0]
        if len(vols) >= 10:
            for i in range(5, len(vols) - 4):
                prev_med = sorted(vols[i - 5 : i])[2]
                next_med = sorted(vols[i : i + 5])[2]
                if prev_med > 0 and (next_med / prev_med > 20.0 or next_med / prev_med < 0.05):
                    return True
        return False
    if code.startswith("bj"):
        return False
    # Sina 240-bar truncation on mature stocks (does not flag genuine 2026 IPOs)
    if len(old_rows) <= 245 and old_rows[0]["date"] <= "2026-01-10":
        return True
    # Severe unadjusted ex-div cliff after IPO window (avoids Tencent additive-qfq ~12% false positives)
    limit = 0.20 if code.startswith(("sh688", "sz30")) else 0.10
    thresh = limit + 0.08
    for i in range(5, len(old_rows)):
        if old_rows[i]["date"] < "2025-01-01":
            continue
        c_prev = old_rows[i - 1]["c"]
        if c_prev > 0 and abs(old_rows[i]["c"] / c_prev - 1.0) > thresh:
            return True
    return False


def _has_qfq_seam(old_rows: list[dict[str, Any]], new_rows: list[tuple[str, float, float, float, float, float]], tol: float = 0.0005) -> bool:
    """Detect whether qfq adjustment factor shifted on overlapping dates."""
    if not old_rows or not new_rows:
        return False
    old_map = {r["date"]: r["c"] for r in old_rows}
    for d, _, c, _, _, _ in new_rows:
        if d in old_map and old_map[d] > 0:
            if abs(c - old_map[d]) / old_map[d] > tol:
                return True
    return False


def _compute_qfq_ratio(
    old_rows: list[dict[str, Any]],
    new_rows: list[tuple[str, float, float, float, float, float]],
    tol: float = 0.0005,
) -> tuple[str, float, float, float] | None:
    """Compute (ref_date, new_c / old_c, old_c, new_c) on the latest overlapping date when a qfq seam occurred."""
    if not old_rows or not new_rows:
        return None
    old_map = {r["date"]: float(r["c"]) for r in old_rows if r.get("c", 0) > 0}
    overlaps = [(d, old_map[d], float(c)) for d, _, c, _, _, _ in new_rows if d in old_map and c > 0]
    if not overlaps:
        return None
    d_ref, old_c, new_c = max(overlaps, key=lambda x: x[0])
    ratio = new_c / old_c
    if abs(ratio - 1.0) <= tol or not (0.05 < ratio < 20.0):
        return None
    return d_ref, round(ratio, 8), round(old_c, 4), round(new_c, 4)


def _ensure_unit_alignment(old_rows: list[dict[str, Any]], new_rows: list[tuple[str, float, float, float, float, float]]) -> bool:
    """Detect if old CSV volume unit matches new volume unit."""
    if not old_rows or not new_rows:
        return True
    old_v = {r["date"]: r["v"] for r in old_rows if r["v"] > 0}
    ratios = []
    for d, _, _, _, _, v in new_rows:
        if d in old_v and v > 0:
            ratios.append(v / old_v[d])
    if not ratios:
        return True
    ratios.sort()
    med = ratios[len(ratios) // 2]
    return 0.5 <= med <= 2.0


def _update_one(
    code: str,
    name: str,
    is_idx: bool,
    in_pool45: bool,
    start_short: str,
    end_str: str,
    today_s: str,
    market_closed: bool,
    sleep_sec: float,
) -> dict[str, Any]:
    res: dict[str, Any] = {"code": code, "updated": False, "refetched_full": False, "latest_date": None, "error": None}
    try:
        old = read_csv_bars(code, drop_intraday=True)
        # First-time seed for HS300-only stocks: grab clean 1000-bar Tencent qfq window directly
        if not old and not is_idx and not code.startswith("bj") and not in_pool45:
            seed_rows = _fetch_bars_with_retry(code, "20230101", end_str, is_index=False, count_override=1000)
            if not market_closed:
                seed_rows = [r for r in seed_rows if r[0] < today_s]
            seed_rows = [r for r in seed_rows if r[2] > 0 and r[4] > 0]
            if seed_rows:
                _write_csv_bars(code, seed_rows)
                res["updated"] = True
                res["refetched_full"] = True
                res["latest_date"] = max(r[0] for r in seed_rows)
                if sleep_sec > 0:
                    time.sleep(sleep_sec)
                return res

        new_short = _fetch_bars_with_retry(code, start_short, end_str, is_index=is_idx)
        if not market_closed:
            new_short = [r for r in new_short if r[0] < today_s]

        has_seam = _has_qfq_seam(old, new_short)
        need_full = (
            (not old)
            or has_seam
            or (not _ensure_unit_alignment(old, new_short))
            or _has_corrupted_history(old, code, is_index=is_idx)
        )
        if need_full and is_idx:
            try:
                full_rows = _fetch_tencent_kline(code, count=1500, is_index=True)
                if not market_closed:
                    full_rows = [r for r in full_rows if r[0] < today_s]
                full_rows = [r for r in full_rows if r[2] > 0 and r[4] > 0]
                if full_rows and (not old or len(full_rows) >= min(len(old) * 0.85, 1000)):
                    _write_csv_bars(code, full_rows)
                    res["updated"] = True
                    res["refetched_full"] = True
                    res["latest_date"] = max(r[0] for r in full_rows)
                    return res
            except Exception:
                pass
            if old and not _has_corrupted_history(old, code, is_index=True) and not _ensure_unit_alignment(old, new_short):
                old_v = {r["date"]: r["v"] for r in old if r["v"] > 0}
                ratios = sorted(r[5] / old_v[r[0]] for r in new_short if r[0] in old_v and r[5] > 0)
                if ratios:
                    med = ratios[len(ratios) // 2]
                    new_short = [(r[0], r[1], r[2], r[3], r[4], r[5] / med) for r in new_short]
        elif need_full and not is_idx and not code.startswith("bj"):
            def _finish_full(full_rows: list[tuple[str, float, float, float, float, float]]) -> dict[str, Any]:
                _write_csv_bars(code, full_rows)
                res["updated"] = True
                res["refetched_full"] = True
                res["latest_date"] = max(r[0] for r in full_rows)
                if has_seam and old:
                    adj = _compute_qfq_ratio(old, full_rows)
                    if adj is not None:
                        res["qfq_adjustment"] = {
                            "code": code,
                            "ref_date": adj[0],
                            "ratio": adj[1],
                            "old_close": adj[2],
                            "new_close": adj[3],
                            "ex_date": res["latest_date"],
                        }
                return res

            if in_pool45:
                # Preserve long Pool45 history: refetch from 20040101 with anti-truncation guard
                try:
                    full_rows = _fetch_ak_hist_tx(code, "20040101", end_str, is_index=False)
                    if not market_closed:
                        full_rows = [r for r in full_rows if r[0] < today_s]
                    if full_rows and (not old or len(full_rows) >= len(old) * 0.85):
                        return _finish_full(full_rows)
                except Exception:
                    pass
            else:
                # HS300-only: clean Tencent 1000-bar qfq (zero additive-qfq distortion!), fallback ak 20230101
                try:
                    full_rows = _fetch_tencent_kline(code, count=1000, is_index=False)
                    if not market_closed:
                        full_rows = [r for r in full_rows if r[0] < today_s]
                    full_rows = [r for r in full_rows if r[2] > 0 and r[4] > 0]
                    if full_rows and (not old or len(full_rows) >= min(len(old) * 0.85, 500)):
                        return _finish_full(full_rows)
                except Exception:
                    pass
                try:
                    full_rows = _fetch_ak_hist_tx(code, "20230101", end_str, is_index=False)
                    if not market_closed:
                        full_rows = [r for r in full_rows if r[0] < today_s]
                    if full_rows and (not old or len(full_rows) >= min(len(old) * 0.85, 500)):
                        return _finish_full(full_rows)
                except Exception:
                    pass

            if old:
                res["latest_date"] = old[-1]["date"]
                if not _has_qfq_seam(old, new_short):
                    old_v = {r["date"]: r["v"] for r in old if r["v"] > 0}
                    ratios = sorted(r[5] / old_v[r[0]] for r in new_short if r[0] in old_v and r[5] > 0)
                    if ratios:
                        med = ratios[len(ratios) // 2]
                        new_short = [(r[0], r[1], r[2], r[3], r[4], r[5] / med) for r in new_short]
                else:
                    res["error"] = "qfq_seam_refetch_incomplete"
                    return res

        if not new_short and old:
            res["latest_date"] = old[-1]["date"]
            if market_closed:
                res["error"] = "empty_response"
            return res

        merged: dict[str, tuple[str, float, float, float, float, float]] = {
            r["date"]: (r["date"], r["o"], r["c"], r["h"], r["l"], r["v"]) for r in old
        }
        for r in new_short:
            merged[r[0]] = r
        if merged:
            _write_csv_bars(code, list(merged.values()))
            res["latest_date"] = max(merged.keys())
            res["updated"] = True
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        old = read_csv_bars(code, drop_intraday=True)
        if old:
            res["latest_date"] = old[-1]["date"]
    if sleep_sec > 0:
        time.sleep(sleep_sec)
    return res


def _pick_canonical_date(latest_by_code: dict[str, str], bench_code: str) -> str | None:
    """Use benchmark latest date if present; otherwise mode (ties broken by latest date)."""
    if not latest_by_code:
        return None
    if bench_code in latest_by_code and latest_by_code[bench_code]:
        return latest_by_code[bench_code]
    date_counts: dict[str, int] = {}
    for d in latest_by_code.values():
        if d:
            date_counts[d] = date_counts.get(d, 0) + 1
    if not date_counts:
        return None
    return max(date_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def update_all(days: int = 90, sleep_sec: float = 0.0, include_benchmark: bool = True, max_workers: int = 6) -> dict[str, Any]:
    """Concurrently update all 336 A-share CSVs (HS300 ∪ Pool45) + sh000300 benchmark safely."""
    MARKET_DIR.mkdir(parents=True, exist_ok=True)
    today = sh_today()
    today_s = today.isoformat()
    market_closed = is_market_closed_sh()
    start_short = (today - timedelta(days=days)).strftime("%Y%m%d")
    end_str = today.strftime("%Y%m%d")

    uni = load_universe()
    targets: list[tuple[str, str, bool, bool]] = [
        (s["code"], s["name"], False, bool(s.get("in_pool45", False))) for s in uni["stocks"]
    ]
    if include_benchmark:
        targets.append((uni["benchmark"]["code"], uni["benchmark"]["name"], True, False))

    updated: list[str] = []
    refetched_full: list[str] = []
    failed: dict[str, str] = {}
    latest_by_code: dict[str, str] = {}
    qfq_adjustments: list[dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [
            ex.submit(_update_one, code, name, is_idx, in_p45, start_short, end_str, today_s, market_closed, sleep_sec)
            for code, name, is_idx, in_p45 in targets
        ]
        for fut in as_completed(futs):
            r = fut.result()
            code = r["code"]
            if r["latest_date"]:
                latest_by_code[code] = r["latest_date"]
            if r["updated"]:
                updated.append(code)
            if r["refetched_full"]:
                refetched_full.append(code)
            if r.get("qfq_adjustment"):
                qfq_adjustments.append(r["qfq_adjustment"])
            if r["error"]:
                failed[code] = r["error"]

    if qfq_adjustments:
        existing_adj = load_qfq_adjustments()
        for ev in qfq_adjustments:
            code = ev["code"]
            bucket = existing_adj.setdefault(code, [])
            key = (ev["ref_date"], ev["ratio"])
            if not any((x.get("ref_date"), x.get("ratio")) == key for x in bucket):
                bucket.append(ev)
                bucket.sort(key=lambda x: x.get("ref_date", ""))
        atomic_write_json(QFQ_ADJ_FILE, existing_adj, ensure_ascii=False, indent=2)

    updated.sort()
    refetched_full.sort()
    canonical_date = _pick_canonical_date(latest_by_code, uni["benchmark"]["code"])
    stale_codes = sorted([c for c, d in latest_by_code.items() if canonical_date and d < canonical_date])

    status = {
        "updated_at": sh_timestamp(),
        "shanghai_today": today_s,
        "market_closed": market_closed,
        "canonical_latest_date": canonical_date,
        "universe_version": "v6",
        "total_count": len(targets),
        "updated_count": len(updated),
        "refetched_full_count": len(refetched_full),
        "refetched_full_codes": refetched_full,
        "qfq_adjustments_count": len(qfq_adjustments),
        "failed_count": len(failed),
        "failed_codes": failed,
        "stale_count": len(stale_codes),
        "stale_codes": stale_codes,
        "stale_details": {c: latest_by_code.get(c) for c in stale_codes},
        "latest_by_code": latest_by_code,
    }
    atomic_write_json(STATUS_FILE, status, ensure_ascii=False, indent=2)
    return status


def load_status() -> dict[str, Any]:
    if STATUS_FILE.exists():
        try:
            with open(STATUS_FILE, encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            pass
    return {}


def load_qfq_adjustments() -> dict[str, list[dict[str, Any]]]:
    if QFQ_ADJ_FILE.exists():
        try:
            with open(QFQ_ADJ_FILE, encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _check_update_health(
    st: dict[str, Any],
    acc_path: Path | None = None,
    plans_dir: Path | None = None,
) -> list[str]:
    """Return blocking health failure reasons for market data updates (FIX-05)."""
    reasons: list[str] = []
    failed = st.get("failed_codes") or {}
    total = int(st.get("total_count") or 0)
    failed_cnt = int(st.get("failed_count") or len(failed))
    bench = benchmark_code()
    if bench in failed:
        reasons.append(f"benchmark {bench} failed: {failed[bench]}")
    max_fail = max(5, int(0.03 * total)) if total > 0 else 5
    if failed_cnt > max_fail:
        reasons.append(f"failed_count {failed_cnt} exceeds threshold {max_fail} (total={total})")

    critical_codes: set[str] = set()
    if acc_path is None:
        acc_path = REPO_ROOT / "data" / "wyckoff" / "paper" / "account.json"
    if plans_dir is None:
        plans_dir = REPO_ROOT / "data" / "wyckoff" / "paper" / "plans"
    if acc_path.exists():
        try:
            with open(acc_path, encoding="utf-8") as fp:
                acc = json.load(fp)
            critical_codes.update((acc.get("positions") or {}).keys())
        except Exception:
            pass
    if plans_dir.exists():
        plan_files = sorted(plans_dir.glob("20??-??-??.json"))
        if plan_files:
            try:
                with open(plan_files[-1], encoding="utf-8") as fp:
                    plan = json.load(fp)
                for o in plan.get("orders") or []:
                    if o.get("code"):
                        critical_codes.add(o["code"])
            except Exception:
                pass
    bad_critical = sorted(c for c in critical_codes if c in failed)
    if bad_critical:
        reasons.append(f"critical position/plan codes failed: {bad_critical}")
    return reasons


def main() -> int:
    ap = argparse.ArgumentParser(description="Update HS300 + Pool45 daily market data CSVs")
    ap.add_argument("--days", type=int, default=90, help="Lookback window in calendar days")
    ap.add_argument("--workers", type=int, default=6, help="Concurrent fetch worker count")
    args = ap.parse_args()
    days = args.days
    workers = args.workers
    t0 = time.time()
    st = update_all(days=days, max_workers=workers)
    print(
        f"[market_data] {st['updated_at']} | latest={st['canonical_latest_date']} | "
        f"updated={st['updated_count']}/{st['total_count']} | "
        f"full_refetch={st['refetched_full_count']} | "
        f"stale={st['stale_count']} | failed={st['failed_count']} | {time.time()-t0:.1f}s"
    )
    if st["stale_codes"]:
        print("  stale:", st["stale_details"])
    if st["failed_codes"]:
        print("  failed:", st["failed_codes"])
    reasons = _check_update_health(st)
    if reasons:
        for r in reasons:
            print(f"[market_data] HEALTH_FAIL: {r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

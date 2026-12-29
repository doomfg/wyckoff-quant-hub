# -*- coding: utf-8 -*-
"""Unified free market data loader & updater (A-shares + HS300 benchmark).

Key fixes over legacy scripts:
1. Standardized CSV naming: data/market/{code}.csv (immune to stock renames).
2. qfq split/dividend seam guard: fetches recent 90 calendar days, checks overlap
   closes against local CSV; if any overlap differs >0.05%, automatically
   re-downloads full history from 20100101 so the whole file shares one qfq factor.
3. Retry + Tencent HTTP fallback when akshare fails or rate-limits.
4. Drops today's incomplete intraday bar before 15:05 CST.
5. Explicit freshness & failure tracking saved to data/market/_update_status.json.
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.tz import is_market_closed_sh, is_weekday_sh, sh_timestamp, sh_today, sh_today_str

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_UNIVERSE = REPO_ROOT / "config" / "universe_45.json"
MARKET_DIR = REPO_ROOT / "data" / "market"
STATUS_FILE = MARKET_DIR / "_update_status.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"


def load_universe() -> dict[str, Any]:
    with open(CONFIG_UNIVERSE, encoding="utf-8") as f:
        return json.load(f)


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
            if c > 0 and l > 0:
                rows.append({"date": d, "o": o, "c": c, "h": h, "l": l, "v": v})
    rows.sort(key=lambda r: r["date"])
    return rows


def _write_csv_bars(code: str, rows: list[tuple[str, float, float, float, float, float]]) -> None:
    MARKET_DIR.mkdir(parents=True, exist_ok=True)
    p = MARKET_DIR / f"{code}.csv"
    by_date = {r[0]: r for r in rows if r[0] and r[2] > 0 and r[4] > 0}
    ordered = [by_date[k] for k in sorted(by_date)]
    with open(p, "w", newline="", encoding="utf-8") as fp:
        w = csv.writer(fp)
        w.writerow(["date", "open", "close", "high", "low", "vol"])
        w.writerows(ordered)


def _fetch_tencent_kline(code: str, count: int = 120, is_index: bool = False) -> list[tuple[str, float, float, float, float, float]]:
    """Direct Tencent fqkline fallback. Converts stock volume from lots (手) to shares (股)."""
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{count},qfq"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", "ignore"))
    node = data.get("data", {}).get(code, {})
    k = node.get("qfqday") or node.get("day") or []
    mult = 1.0 if (is_index or code.startswith("sh688")) else 100.0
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
        cols = {c.lower(): c for c in df.columns}
        s_iso = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"
        e_iso = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}"
        out = []
        for _, r in df.iterrows():
            d = str(r[cols["date"]])[:10]
            if s_iso <= d <= e_iso:
                out.append((d, float(r[cols["open"]]), float(r[cols["close"]]),
                            float(r[cols["high"]]), float(r[cols["low"]]), float(r[cols.get("volume") or cols.get("vol") or cols.get("amount")])))
        return out
    df = ak.stock_zh_a_hist_tx(symbol=code, start_date=start_date, end_date=end_date, adjust="qfq")
    if df is None or len(df) == 0:
        return []
    cols = {c.lower(): c for c in df.columns}
    vol_col = cols.get("volume") or cols.get("vol") or cols.get("amount")
    out = []
    for _, r in df.iterrows():
        d = str(r[cols["date"]])[:10]
        v = float(r[vol_col]) if vol_col else 0.0
        out.append((d, float(r[cols["open"]]), float(r[cols["close"]]),
                    float(r[cols["high"]]), float(r[cols["low"]]), v))
    return out


def _fetch_bars_with_retry(code: str, start_date: str, end_date: str, is_index: bool = False, retries: int = 3) -> list[tuple[str, float, float, float, float, float]]:
    last_err: Exception | None = None
    if code.startswith("bj"):
        for attempt in range(retries):
            try:
                rows = _fetch_sina_kline(code, datalen=240 if start_date <= "20250101" else 100)
                if rows:
                    return rows
            except Exception as e:
                last_err = e
                time.sleep(0.5 * (attempt + 1))

    if is_index:
        for attempt in range(retries):
            try:
                rows = _fetch_tencent_kline(code, count=1500 if start_date <= "20210101" else 160, is_index=True)
                if rows:
                    return rows
            except Exception as e:
                last_err = e
                time.sleep(0.5 * (attempt + 1))

    for attempt in range(retries):
        try:
            if not is_index:
                rows = _fetch_tencent_kline(code, count=2000 if start_date <= "20200101" else 100, is_index=False)
                if rows:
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
    # Final fallback
    try:
        if not is_index:
            rows = _fetch_sina_kline(code, datalen=100)
            if rows:
                return rows
        return _fetch_ak_hist_tx(code, start_date, end_date, is_index=is_index)
    except Exception as e:
        raise last_err or e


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


def update_all(days: int = 90, sleep_sec: float = 0.08, include_benchmark: bool = True) -> dict[str, Any]:
    """Update all 45 A-share CSVs + sh000300 benchmark safely."""
    MARKET_DIR.mkdir(parents=True, exist_ok=True)
    today = sh_today()
    today_s = today.isoformat()
    market_closed = is_market_closed_sh()
    start_short = (today - timedelta(days=days)).strftime("%Y%m%d")
    end_str = today.strftime("%Y%m%d")

    uni = load_universe()
    targets: list[tuple[str, str, bool]] = [(s["code"], s["name"], False) for s in uni["stocks"]]
    if include_benchmark:
        targets.append((uni["benchmark"]["code"], uni["benchmark"]["name"], True))

    updated: list[str] = []
    refetched_full: list[str] = []
    failed: dict[str, str] = {}
    latest_by_code: dict[str, str] = {}

    for code, name, is_idx in targets:
        try:
            old = read_csv_bars(code, drop_intraday=True)
            new_short = _fetch_bars_with_retry(code, start_short, end_str, is_index=is_idx)
            # Strip incomplete intraday bar before 15:05 CST
            if not market_closed:
                new_short = [r for r in new_short if r[0] < today_s]

            need_full = (not old) or _has_qfq_seam(old, new_short) or (not _ensure_unit_alignment(old, new_short))
            if need_full and not is_idx and not code.startswith("bj"):
                try:
                    full_rows = _fetch_ak_hist_tx(code, "20040101", end_str, is_index=False)
                    if not market_closed:
                        full_rows = [r for r in full_rows if r[0] < today_s]
                    # Safety guard: NEVER overwrite a long history CSV with a short snippet
                    if full_rows and (not old or len(full_rows) >= len(old) * 0.85):
                        _write_csv_bars(code, full_rows)
                        refetched_full.append(code)
                        latest_by_code[code] = max(r[0] for r in full_rows)
                        updated.append(code)
                        time.sleep(sleep_sec)
                        continue
                except Exception:
                    pass
                # Do NOT overwrite old long history with short snippet! Keep old and merge only if qfq matches.
                if old:
                    latest_by_code[code] = old[-1]["date"]
                    if not _has_qfq_seam(old, new_short):
                        # Only volume unit differed -> rescale new_short to match old median ratio
                        old_v = {r["date"]: r["v"] for r in old if r["v"] > 0}
                        ratios = sorted(r[5] / old_v[r[0]] for r in new_short if r[0] in old_v and r[5] > 0)
                        if ratios:
                            med = ratios[len(ratios) // 2]
                            new_short = [(r[0], r[1], r[2], r[3], r[4], r[5] / med) for r in new_short]
                    else:
                        failed[code] = "qfq_seam_refetch_incomplete"
                        continue

            if not new_short and old:
                latest_by_code[code] = old[-1]["date"]
                if not market_closed:
                    updated.append(code)
                else:
                    failed[code] = "empty_response"
                continue

            merged: dict[str, tuple[str, float, float, float, float, float]] = {
                r["date"]: (r["date"], r["o"], r["c"], r["h"], r["l"], r["v"]) for r in old
            }
            for r in new_short:
                merged[r[0]] = r
            if merged:
                _write_csv_bars(code, list(merged.values()))
                latest_by_code[code] = max(merged.keys())
                updated.append(code)
        except Exception as e:
            failed[code] = f"{type(e).__name__}: {str(e)[:120]}"
            old = read_csv_bars(code, drop_intraday=True)
            if old:
                latest_by_code[code] = old[-1]["date"]
        time.sleep(sleep_sec)

    # Determine canonical latest date (mode/max of successfully updated bars)
    date_counts: dict[str, int] = {}
    for c, d in latest_by_code.items():
        date_counts[d] = date_counts.get(d, 0) + 1
    canonical_date = max(date_counts.keys()) if date_counts else None
    stale_codes = sorted([c for c, d in latest_by_code.items() if canonical_date and d < canonical_date])

    status = {
        "updated_at": sh_timestamp(),
        "shanghai_today": today_s,
        "market_closed": market_closed,
        "canonical_latest_date": canonical_date,
        "total_count": len(targets),
        "updated_count": len(updated),
        "refetched_full_count": len(refetched_full),
        "refetched_full_codes": refetched_full,
        "failed_count": len(failed),
        "failed_codes": failed,
        "stale_count": len(stale_codes),
        "stale_codes": stale_codes,
        "stale_details": {c: latest_by_code.get(c) for c in stale_codes},
        "latest_by_code": latest_by_code,
    }
    with open(STATUS_FILE, "w", encoding="utf-8") as fp:
        json.dump(status, fp, ensure_ascii=False, indent=2)
    return status


def load_status() -> dict[str, Any]:
    if STATUS_FILE.exists():
        try:
            return json.load(open(STATUS_FILE, encoding="utf-8"))
        except Exception:
            pass
    return {}


def main() -> int:
    days = 90
    if "--days" in sys.argv:
        days = int(sys.argv[sys.argv.index("--days") + 1])
    st = update_all(days=days)
    print(
        f"[market_data] {st['updated_at']} | latest={st['canonical_latest_date']} | "
        f"updated={st['updated_count']}/{st['total_count']} | "
        f"full_refetch={st['refetched_full_count']} | "
        f"stale={st['stale_count']} | failed={st['failed_count']}"
    )
    if st["stale_codes"]:
        print("  stale:", st["stale_details"])
    if st["failed_codes"]:
        print("  failed:", st["failed_codes"])
    return 0 if st["failed_count"] < st["total_count"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

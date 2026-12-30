#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2-year intraday empirical study on 2025-2026 Wyckoff v6 passing signals.

Uses free unadjusted Sina minute bars:
- 60m (~2 years, 2024-12..2026-12) for all 2025-2026 v6 signals
- 15m (~6 months, 2026-07..2026-12) for 2026H2 v6 signals
Caches raw CSVs under research/intraday_cache/ (gitignored) for resumable runs.
Evaluates signal-level bucket returns, single-feature splits, and 2025-2026
portfolio ablation on HS300_excl45 (primary) and Pool45 (secondary).
"""
from __future__ import annotations

import csv
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import akshare as ak
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.wyckoff.paper_trade import BREAKEVEN_BUF, calc_buy_fee, calc_sell_fee, is_locked_limit
from src.wyckoff.scan_v6 import (
    compute_dist_veto_series,
    compute_rs_60,
    detect_v5_signal,
    prep_indicators,
)

DATA_DIR = REPO_ROOT / "research" / "data_hs300"
CACHE_DIR = REPO_ROOT / "research" / "intraday_cache"
UNI_HS300_PATH = REPO_ROOT / "config" / "universe_hs300.json"
UNI_45_PATH = REPO_ROOT / "config" / "universe_45.json"
OUT_JSON = REPO_ROOT / "research" / "wyckoff_intraday_results.json"
OUT_MD = REPO_ROOT / "research" / "wyckoff_intraday_report.md"

START_60M = "2025-01-01"
START_15M = "2026-07-01"
END_DATE = "2026-12-28"
FEE_BASE_PCT = 0.13        # 0bps slip (buy 0.03% + sell 0.08% + rounding ~0.13%)
SLIP_BPS = 10.0            # 10bps per side
FEE_SLIP10_PCT = 0.33      # 0.13% + 0.20% round-trip slippage


def _clean_num(v: Any) -> float | int | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v
    return v


def _sanitize(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj]
    return _clean_num(obj)


def _read_hfq_csv(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fp:
        for r in csv.DictReader(fp):
            try:
                dt = str(r["date"])[:10]
                o, c, h, l = float(r["open"]), float(r["close"]), float(r["high"]), float(r["low"])
                v = float(r["vol"])
                amt = float(r["amount"]) if r.get("amount") not in (None, "") else 0.0
                if c <= 0 or o <= 0:
                    continue
                rows.append({"date": dt, "o": o, "c": c, "h": h, "l": l, "v": v, "amount": amt})
            except Exception:
                continue
    rows.sort(key=lambda x: x["date"])
    return rows


def _load_universe_meta() -> list[dict[str, Any]]:
    with open(UNI_HS300_PATH, encoding="utf-8") as fp:
        hs300 = json.load(fp)["stocks"]
    with open(UNI_45_PATH, encoding="utf-8") as fp:
        pool45 = json.load(fp)["stocks"]
    hs_set = {s["code"] for s in hs300}
    p45_set = {s["code"] for s in pool45}
    by_code: dict[str, dict[str, Any]] = {}
    for s in hs300 + pool45:
        c = s["code"]
        if c not in by_code:
            by_code[c] = dict(s)
        by_code[c]["in_hs300"] = c in hs_set
        by_code[c]["in_pool45"] = c in p45_set
    return sorted(by_code.values(), key=lambda x: x["code"])


def _fetch_sina_cached(code: str, period: str) -> tuple[str, str, int]:
    """Fetch unadjusted Sina minute bars and cache locally. Returns (code, status, rows)."""
    pdir = CACHE_DIR / f"{period}m"
    pdir.mkdir(parents=True, exist_ok=True)
    out_csv = pdir / f"{code}.csv"
    if out_csv.exists() and out_csv.stat().st_size > 100:
        try:
            df = pd.read_csv(out_csv)
            if not df.empty and "day" in df.columns:
                return code, "cached", len(df)
        except Exception:
            pass
    last_err = ""
    for attempt in range(3):
        try:
            time.sleep(0.15 + attempt * 0.6)
            df = ak.stock_zh_a_hist_min_sina(symbol=code, period=period, adjust="")
            if df is None or df.empty:
                last_err = "empty"
                continue
            df.to_csv(out_csv, index=False)
            return code, "ok", len(df)
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:80]}"
    return code, f"err:{last_err}", 0


def _load_min_by_date(code: str, period: str) -> dict[str, list[dict[str, float]]]:
    p = CACHE_DIR / f"{period}m" / f"{code}.csv"
    if not p.exists():
        return {}
    by_date: dict[str, list[dict[str, float]]] = {}
    with open(p, encoding="utf-8") as fp:
        for r in csv.DictReader(fp):
            day_s = str(r.get("day", ""))
            if len(day_s) < 10:
                continue
            dt = day_s[:10]
            try:
                bar = {
                    "t": day_s,
                    "o": float(r["open"]),
                    "h": float(r["high"]),
                    "l": float(r["low"]),
                    "c": float(r["close"]),
                    "v": float(r["volume"]),
                    "amt": float(r["amount"]) if r.get("amount") not in (None, "") else 0.0,
                }
            except Exception:
                continue
            by_date.setdefault(dt, []).append(bar)
    for dt in by_date:
        by_date[dt].sort(key=lambda x: x["t"])
    return by_date


def extract_intraday_features(bars: list[dict[str, float]], period: str) -> dict[str, Any] | None:
    """Compute objective within-day Wyckoff microstructure features from raw minute bars."""
    expected_n = 4 if period == "60" else 16
    if len(bars) != expected_n:
        return None
    total_vol = sum(b["v"] for b in bars)
    if total_vol <= 0:
        return None
    total_amt = sum(b["amt"] for b in bars)
    if total_amt > 0:
        vwap = total_amt / total_vol
        use_amt = True
    else:
        vwap = sum(((b["h"] + b["l"] + b["c"]) / 3.0) * b["v"] for b in bars) / total_vol
        use_amt = False
    if vwap <= 0:
        return None

    open_day = bars[0]["o"]
    close_last = bars[-1]["c"]
    day_high = max(b["h"] for b in bars)
    if open_day <= 0 or day_high <= 0:
        return None

    tail_bars = bars[-1:] if period == "60" else bars[-2:]
    tail_vol = sum(b["v"] for b in tail_bars)
    open_tail = tail_bars[0]["o"]
    tail_vol_pct = tail_vol / total_vol * 100.0
    tail_ret_pct = (close_last / open_tail - 1.0) * 100.0 if open_tail > 0 else 0.0
    denom = max(close_last - open_day, 0.005 * close_last)
    tail_ret_share_pct = (close_last - open_tail) / denom * 100.0

    # Cumulative VWAP check per bar
    cum_v = 0.0
    cum_pv = 0.0
    above_cnt = 0
    for b in bars:
        cum_v += b["v"]
        if use_amt and b["amt"] > 0:
            cum_pv += b["amt"]
        else:
            cum_pv += ((b["h"] + b["l"] + b["c"]) / 3.0) * b["v"]
        c_vwap = cum_pv / cum_v if cum_v > 0 else vwap
        if b["c"] >= c_vwap:
            above_cnt += 1

    above_vwap_ratio_pct = above_cnt / len(bars) * 100.0
    close_vs_vwap_pct = (close_last / vwap - 1.0) * 100.0
    up_vol = sum(b["v"] for b in bars if b["c"] >= b["o"])
    up_bar_vol_share_pct = up_vol / total_vol * 100.0
    dd_from_high_pct = (day_high - close_last) / day_high * 100.0
    first_bar_ret_pct = (bars[0]["c"] / bars[0]["o"] - 1.0) * 100.0 if bars[0]["o"] > 0 else 0.0

    # Classification thresholds (60m tail bar covers 60min vs 15m last 2 bars = 30min)
    if (dd_from_high_pct >= 3.0 and close_vs_vwap_pct < 0.0) or (close_vs_vwap_pct < -0.5 and up_bar_vol_share_pct < 45.0):
        label = "隐蔽派发"
    elif (period == "60" and (tail_vol_pct >= 38.0 or (tail_ret_pct >= 1.8 and above_vwap_ratio_pct < 50.0))) or (
        period != "60" and (tail_vol_pct >= 28.0 or (tail_ret_pct >= 1.8 and above_vwap_ratio_pct < 45.0))
    ):
        label = "尾盘突袭"
    elif dd_from_high_pct >= 2.2:
        label = "冲高分歧"
    elif above_vwap_ratio_pct >= 60.0 and close_vs_vwap_pct >= 0.0 and dd_from_high_pct < 2.2:
        label = "健康推升"
    else:
        label = "中性震荡"

    return {
        "bars_count": len(bars),
        "tail_vol_pct": round(tail_vol_pct, 2),
        "tail_ret_pct": round(tail_ret_pct, 2),
        "tail_ret_share_pct": round(tail_ret_share_pct, 1),
        "close_vs_vwap_pct": round(close_vs_vwap_pct, 2),
        "above_vwap_ratio_pct": round(above_vwap_ratio_pct, 1),
        "up_bar_vol_share_pct": round(up_bar_vol_share_pct, 1),
        "dd_from_high_pct": round(dd_from_high_pct, 2),
        "first_bar_ret_pct": round(first_bar_ret_pct, 2),
        "label": label,
    }


def _stats(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "wr": None, "mean": None, "pf": None}
    n = len(vals)
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v < 0]
    wr = len(wins) / n * 100.0
    mean = sum(vals) / n
    g_win = sum(wins)
    g_loss = abs(sum(losses))
    pf = (g_win / g_loss) if g_loss > 1e-9 else (99.9 if g_win > 0 else 0.0)
    return {"n": n, "wr": round(wr, 1), "mean": round(mean, 2), "pf": round(pf, 2)}


def _bucket_summary(records: list[dict[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        k = str(rec.get(key, "unknown"))
        groups.setdefault(k, []).append(rec)
    out: dict[str, Any] = {}
    for gname, rows in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        gaps = [r["next_open_gap_pct"] for r in rows if r.get("next_open_gap_pct") is not None]
        dds = [r["max_dd_10d_pct"] for r in rows if r.get("max_dd_10d_pct") is not None]
        out[gname] = {
            "n": len(rows),
            "next_gap_mean": round(sum(gaps) / len(gaps), 2) if gaps else None,
            "dd10_mean": round(sum(dds) / len(dds), 2) if dds else None,
            "r5_base": _stats([r["r5"] for r in rows if r.get("r5") is not None]),
            "r10_base": _stats([r["r10"] for r in rows if r.get("r10") is not None]),
            "r_adapt_base": _stats([r["r_adapt"] for r in rows if r.get("r_adapt") is not None]),
            "r20_base": _stats([r["r20"] for r in rows if r.get("r20") is not None]),
            "r_adapt_s10": _stats([r["r_adapt_s10"] for r in rows if r.get("r_adapt_s10") is not None]),
        }
    return out


def _single_feature_splits(records: list[dict[str, Any]], feat_prefix: str, thresholds: list[tuple[str, str, float]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for fname, label_desc, th in thresholds:
        hi = [r for r in records if r.get(f"{feat_prefix}_{fname}") is not None and r[f"{feat_prefix}_{fname}"] >= th]
        lo = [r for r in records if r.get(f"{feat_prefix}_{fname}") is not None and r[f"{feat_prefix}_{fname}"] < th]
        out[label_desc] = {
            f">={th}": {
                "n": len(hi),
                "gap": round(sum(r["next_open_gap_pct"] for r in hi if r["next_open_gap_pct"] is not None) / max(1, sum(1 for r in hi if r["next_open_gap_pct"] is not None)), 2) if hi else None,
                "r5": _stats([r["r5"] for r in hi if r.get("r5") is not None]),
                "r_adapt": _stats([r["r_adapt"] for r in hi if r.get("r_adapt") is not None]),
                "r20": _stats([r["r20"] for r in hi if r.get("r20") is not None]),
            },
            f"<{th}": {
                "n": len(lo),
                "gap": round(sum(r["next_open_gap_pct"] for r in lo if r["next_open_gap_pct"] is not None) / max(1, sum(1 for r in lo if r["next_open_gap_pct"] is not None)), 2) if lo else None,
                "r5": _stats([r["r5"] for r in lo if r.get("r5") is not None]),
                "r_adapt": _stats([r["r_adapt"] for r in lo if r.get("r_adapt") is not None]),
                "r20": _stats([r["r20"] for r in lo if r.get("r20") is not None]),
            },
        }
    return out


def run_portfolio_ablation(
    mode: str,
    dates: list[str],
    date_to_idx: dict[str, int],
    bench_soft05: dict[str, float],
    bars_by_code: dict[str, dict[str, dict[str, Any]]],
    sigs_by_date: dict[str, list[dict[str, Any]]],
    slip_bps: float = SLIP_BPS,
) -> dict[str, Any]:
    """2025-2026 causal portfolio simulation matching Wyckoff v6 rules."""
    cash = 1_000_000.0
    pos: dict[str, dict[str, Any]] = {}
    pending_orders: list[dict[str, Any]] = []
    nav_hist: list[float] = []
    trade_pnls: list[float] = []
    slip = slip_bps / 10000.0

    for dt in dates:
        # 1. Execute pending orders at today's open (skip locked limit-up)
        for o in pending_orders:
            code = o["code"]
            if code in pos or len(pos) >= 5:
                continue
            r = bars_by_code.get(code, {}).get(dt)
            if not r:
                continue
            lim = 30.0 if code.startswith("bj") else (20.0 if code.startswith(("sh688", "sz300", "sz301", "sz302")) else 10.0)
            if is_locked_limit(r, lim, "buy"):
                continue
            buy_px = r["o"] * (1.0 + slip)
            if buy_px <= 0:
                continue
            budget = min(o["amount"], cash * 0.995)
            min_lot = 200 if code.startswith("sh688") else 100
            raw_px = (r["amount"] / r["v"]) if (r.get("amount", 0) > 0 and r["v"] > 0) else buy_px
            raw_shares = int(budget / (raw_px * min_lot)) * min_lot if raw_px > 0 else 0
            while raw_shares >= min_lot:
                gross = raw_shares * raw_px
                fee = calc_buy_fee(gross)
                if gross + fee <= cash:
                    break
                raw_shares -= min_lot
            if raw_shares < min_lot:
                continue
            gross = raw_shares * raw_px
            fee = calc_buy_fee(gross)
            spend = gross + fee
            qty_hfq = gross / buy_px
            cash -= spend
            init_stop = float(o["stop"])
            if init_stop >= buy_px:
                init_stop = buy_px * 0.94
            pos[code] = {
                "entry_date": dt,
                "cost": buy_px,
                "spend": spend,
                "qty": qty_hfq,
                "shares": raw_shares,
                "stop": init_stop,
                "init_stop": init_stop,
                "highest": buy_px,
                "protected_1r": False,
                "days": 0,
                "hold": int(o["hold_days"]),
            }
        pending_orders = []

        # 2. Check exits (T+1: entry_date < dt; zero lookahead 1R)
        to_close: list[tuple[str, float, str]] = []
        for code, p in pos.items():
            r = bars_by_code.get(code, {}).get(dt)
            if not r:
                continue
            p["days"] += 1
            lim = 30.0 if code.startswith("bj") else (20.0 if code.startswith(("sh688", "sz300", "sz301", "sz302")) else 10.0)
            if p["entry_date"] == dt:
                p["highest"] = max(p["highest"], r["c"])
                continue
            if is_locked_limit(r, lim, "sell"):
                continue
            exit_px: float | None = None
            reason = ""
            if r["l"] <= p["stop"]:
                exit_px = min(r["o"], p["stop"]) * (1.0 - slip)
                reason = "stop"
            elif p["days"] >= p["hold"]:
                exit_px = r["c"] * (1.0 - slip)
                reason = "time"
            else:
                # Zero-lookahead 1R update for NEXT trading day
                if r["h"] > p["highest"]:
                    p["highest"] = r["h"]
                r_unit = max(p["cost"] - p["init_stop"], p["cost"] * 0.015)
                if not p["protected_1r"] and p["highest"] >= p["cost"] + r_unit:
                    p["stop"] = max(p["stop"], p["cost"] * BREAKEVEN_BUF)
                    p["protected_1r"] = True
            if exit_px is not None:
                to_close.append((code, exit_px, reason))

        for code, exit_px, _ in to_close:
            p = pos.pop(code)
            gross = p["qty"] * exit_px
            fee = calc_sell_fee(gross)
            net = gross - fee
            cash += net
            trade_pnls.append(net - p["spend"])

        # 3. Mark-to-market NAV
        mv = 0.0
        for code, p in pos.items():
            r = bars_by_code.get(code, {}).get(dt)
            if r:
                p["last_c"] = r["c"]
            mv += p["qty"] * p.get("last_c", p["cost"])
        nav = cash + mv
        nav_hist.append(nav)

        # 4. Generate tomorrow's orders from today's signals
        slots = max(0, 5 - len(pos))
        if slots <= 0:
            continue
        cands = [s for s in sigs_by_date.get(dt, []) if s["code"] not in pos]
        if not cands:
            continue
        if mode == "v6_veto_bad":
            cands = [s for s in cands if s.get("m60_label") != "隐蔽派发"]
        elif mode == "v6_veto_tail":
            cands = [s for s in cands if s.get("m60_label") not in ("隐蔽派发", "尾盘突袭")]
        if mode == "v6_rank_boost":
            cands.sort(key=lambda s: (0 if s.get("m60_label") == "健康推升" else (2 if s.get("m60_label") in ("隐蔽派发", "尾盘突袭") else 1), 0 if "B1" in s["signal"] else 1, -s["score"]))
        else:
            cands.sort(key=lambda s: (0 if "B1" in s["signal"] else 1, -s["score"]))

        scale = bench_soft05.get(dt, 1.0)
        avail = cash * 0.995
        for s in cands[:slots]:
            mult = 1.0
            if mode == "v6_half_warn" and s.get("m60_label") in ("尾盘突袭", "冲高分歧", "隐蔽派发"):
                mult = 0.5
            amt = min(nav * 0.20 * scale * mult, avail)
            if amt < 5000.0:
                continue
            avail -= amt
            pending_orders.append({
                "code": s["code"],
                "amount": amt,
                "stop": s["struct_stop"],
                "hold_days": s["hold_days"],
            })

    if not nav_hist:
        return {}
    total_ret = (nav_hist[-1] / 1_000_000.0 - 1.0) * 100.0
    from datetime import date as _date
    if len(dates) >= 2:
        cal_days = (_date.fromisoformat(dates[-1]) - _date.fromisoformat(dates[0])).days
        years = max(cal_days / 365.25, 0.2) if cal_days > 0 else max(len(nav_hist) / 243.0, 0.2)
    else:
        years = max(len(nav_hist) / 243.0, 0.2)
    cagr = ((nav_hist[-1] / 1_000_000.0) ** (1.0 / years) - 1.0) * 100.0
    peak = 1_000_000.0
    max_dd = 0.0
    for v in nav_hist:
        if v > peak:
            peak = v
        dd = (v / peak - 1.0) * 100.0
        if dd < max_dd:
            max_dd = dd
    daily_rets = [(nav_hist[i] / nav_hist[i - 1] - 1.0) for i in range(1, len(nav_hist)) if nav_hist[i - 1] > 0]
    if len(daily_rets) > 10:
        mu = sum(daily_rets) / len(daily_rets)
        sd = math.sqrt(sum((x - mu) ** 2 for x in daily_rets) / (len(daily_rets) - 1))
        td_per_year = max(200.0, min(260.0, len(daily_rets) / years))
        sharpe = (mu / sd) * math.sqrt(td_per_year) if sd > 1e-9 else 0.0
    else:
        sharpe = 0.0
    wins = [x for x in trade_pnls if x > 0]
    losses = [x for x in trade_pnls if x < 0]
    wr = len(wins) / len(trade_pnls) * 100.0 if trade_pnls else 0.0
    pf = sum(wins) / abs(sum(losses)) if losses else (99.9 if wins else 0.0)
    return {
        "mode": mode,
        "total_ret_pct": round(total_ret, 2),
        "cagr_pct": round(cagr, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "trades": len(trade_pnls),
        "wr_pct": round(wr, 1),
        "pf": round(pf, 2),
    }


def main() -> int:
    t0 = time.time()
    uni = _load_universe_meta()
    bm_rows = _read_hfq_csv(DATA_DIR / "sh000300.csv")
    bench_ret_map: dict[str, float] = {}
    bench_soft05: dict[str, float] = {}
    bench_cs = [r["c"] for r in bm_rows]
    for i, r in enumerate(bm_rows):
        if i > 0 and bench_cs[i - 1] > 0:
            bench_ret_map[r["date"]] = r["c"] / bench_cs[i - 1] - 1.0
        ma60 = sum(bench_cs[i - 59 : i + 1]) / 60.0 if i >= 59 else None
        bench_soft05[r["date"]] = 0.5 if (ma60 is not None and r["c"] < ma60) else 1.0
    dates_25_26 = [r["date"] for r in bm_rows if START_60M <= r["date"] <= END_DATE]

    print(f"[intraday_study] Scanning {len(uni)} stocks on clean hfq ({START_60M}..{END_DATE})...")
    signals: list[dict[str, Any]] = []
    bars_by_code: dict[str, dict[str, dict[str, Any]]] = {}
    codes_60m: set[str] = set()
    codes_15m: set[str] = set()

    for s in uni:
        code = s["code"]
        p = DATA_DIR / f"{code}.csv"
        if not p.exists():
            continue
        rows = _read_hfq_csv(p)
        if len(rows) < 80:
            continue
        prep_indicators(rows)
        dv = compute_dist_veto_series(rows)
        fired = False
        lim_pct = 30.0 if code.startswith("bj") else (20.0 if code.startswith(("sh688", "sz300", "sz301", "sz302")) else 10.0)

        for i, r in enumerate(rows):
            dt = r["date"]
            if dt < START_60M or dt > END_DATE:
                continue
            sig = detect_v5_signal(rows, i)
            if not sig:
                continue
            dist_rhs, _ = dv[i]
            if dist_rhs or r["is_narrow_huge_vol"]:
                continue
            rs_d, rs_u, rs_ok = compute_rs_60(rows, i, bench_ret_map)
            if not rs_ok:
                continue
            fired = True
            codes_60m.add(code)
            if dt >= START_15M:
                codes_15m.add(code)

            # Strictly causal forward metrics from t+1 open
            nxt = rows[i + 1] if i + 1 < len(rows) else None
            next_gap = ((nxt["o"] / r["c"] - 1.0) * 100.0) if (nxt and r["c"] > 0) else None
            locked_up = is_locked_limit(nxt, lim_pct, "buy") if nxt else False
            entry_o = nxt["o"] if (nxt and not locked_up and nxt["o"] > 0) else None

            def fwd_ret(h: int, fee_pct: float) -> float | None:
                if entry_o is None or i + h >= len(rows):
                    return None
                return round((rows[i + h]["c"] / entry_o - 1.0) * 100.0 - fee_pct, 3)

            dd10 = None
            if entry_o is not None and i + 1 < len(rows):
                end_k = min(len(rows), i + 11)
                min_l = min(rows[k]["l"] for k in range(i + 1, end_k))
                dd10 = round((min_l / entry_o - 1.0) * 100.0, 2)

            hold_d = int(r["hold_days"])
            low_3d = min(rows[k]["l"] for k in range(max(0, i - 2), i + 1))
            atr20 = r.get("atr") or (r["c"] * 0.03)
            struct_stop = round(low_3d - 0.25 * atr20, 4)
            vr_val = r.get("vr") or 0.0
            score = vr_val + 0.5 * (rs_d if rs_d is not None else 0.0) * 100.0

            signals.append({
                "date": dt,
                "code": code,
                "name": s["name"],
                "in_hs300": bool(s["in_hs300"]),
                "in_pool45": bool(s["in_pool45"]),
                "signal": sig,
                "vr": round(vr_val, 2),
                "cp": round(r["cp"], 2),
                "chg_pct": round(r["chg"], 2),
                "hold_days": hold_d,
                "struct_stop": struct_stop,
                "score": round(score, 2),
                "next_open_gap_pct": round(next_gap, 2) if next_gap is not None else None,
                "locked_t1_up": locked_up,
                "max_dd_10d_pct": dd10,
                "r5": fwd_ret(5, FEE_BASE_PCT),
                "r10": fwd_ret(10, FEE_BASE_PCT),
                "r_adapt": fwd_ret(hold_d, FEE_BASE_PCT),
                "r20": fwd_ret(20, FEE_BASE_PCT),
                "r_adapt_s10": fwd_ret(hold_d, FEE_SLIP10_PCT),
            })

        if fired:
            bars_by_code[code] = {r["date"]: r for r in rows if r["date"] >= START_60M}

    print(f"[intraday_study] Found {len(signals)} signals across {len(codes_60m)} stocks (15m: {len(codes_15m)} stocks).")

    # Fetch Sina 60m
    print(f"[intraday_study] Fetching Sina 60m (cached) for {len(codes_60m)} stocks...")
    ok60 = fail60 = 0
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(_fetch_sina_cached, c, "60") for c in sorted(codes_60m)]
        for fut in as_completed(futs):
            _, st, _ = fut.result()
            if st in ("ok", "cached"):
                ok60 += 1
            else:
                fail60 += 1
    print(f"[intraday_study] Sina 60m done: ok={ok60} fail={fail60} ({time.time()-t0:.1f}s)")

    # Fetch Sina 15m
    print(f"[intraday_study] Fetching Sina 15m (cached) for {len(codes_15m)} stocks...")
    ok15 = fail15 = 0
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(_fetch_sina_cached, c, "15") for c in sorted(codes_15m)]
        for fut in as_completed(futs):
            _, st, _ = fut.result()
            if st in ("ok", "cached"):
                ok15 += 1
            else:
                fail15 += 1
    print(f"[intraday_study] Sina 15m done: ok={ok15} fail={fail15} ({time.time()-t0:.1f}s)")

    if fail60 > 0.30 * max(1, len(codes_60m)):
        print(f"[ERROR] Sina 60m failure rate too high: {fail60}/{len(codes_60m)}")
        return 2

    # Attach intraday features
    m60_cache: dict[str, dict[str, list[dict[str, float]]]] = {}
    m15_cache: dict[str, dict[str, list[dict[str, float]]]] = {}
    for code in sorted(codes_60m):
        m60_cache[code] = _load_min_by_date(code, "60")
    for code in sorted(codes_15m):
        m15_cache[code] = _load_min_by_date(code, "15")

    matched60 = matched15 = total_h2 = 0
    for rec in signals:
        code, dt = rec["code"], rec["date"]
        f60 = extract_intraday_features(m60_cache.get(code, {}).get(dt, []), "60")
        if f60:
            matched60 += 1
            rec["m60_label"] = f60["label"]
            for k, v in f60.items():
                if k != "label":
                    rec[f"m60_{k}"] = v
        else:
            rec["m60_label"] = "missing"
        if dt >= START_15M:
            total_h2 += 1
            f15 = extract_intraday_features(m15_cache.get(code, {}).get(dt, []), "15")
            if f15:
                matched15 += 1
                rec["m15_label"] = f15["label"]
                for k, v in f15.items():
                    if k != "label":
                        rec[f"m15_{k}"] = v
            else:
                rec["m15_label"] = "missing"

    print(f"[intraday_study] Matched 60m={matched60}/{len(signals)} ({matched60/max(1,len(signals))*100:.1f}%) | 15m={matched15}/{total_h2} ({matched15/max(1,total_h2)*100:.1f}%)")

    # Separate pools
    excl45_60 = [r for r in signals if r["in_hs300"] and not r["in_pool45"] and r["m60_label"] != "missing"]
    pool45_60 = [r for r in signals if r["in_pool45"] and r["m60_label"] != "missing"]
    excl45_15 = [r for r in signals if r["in_hs300"] and not r["in_pool45"] and r.get("m15_label") not in (None, "missing")]
    pool45_15 = [r for r in signals if r["in_pool45"] and r.get("m15_label") not in (None, "missing")]

    splits_cfg_60 = [
        ("tail_vol_pct", "尾盘1h量占比", 35.0),
        ("tail_ret_pct", "尾盘1h涨幅%", 1.5),
        ("close_vs_vwap_pct", "收盘相对VWAP%", 0.5),
        ("above_vwap_ratio_pct", "站上VWAP柱占比%", 75.0),
        ("up_bar_vol_share_pct", "阳线成交量占比%", 60.0),
        ("dd_from_high_pct", "盘中高点回撤%", 2.0),
    ]
    splits_cfg_15 = [
        ("tail_vol_pct", "尾盘30m量占比", 20.0),
        ("tail_ret_pct", "尾盘30m涨幅%", 1.0),
        ("close_vs_vwap_pct", "收盘相对VWAP%", 0.5),
        ("above_vwap_ratio_pct", "站上VWAP柱占比%", 60.0),
        ("up_bar_vol_share_pct", "阳线成交量占比%", 55.0),
        ("dd_from_high_pct", "盘中高点回撤%", 2.0),
    ]

    # Portfolio ablation on HS300_excl45 (2025-2026)
    sigs_excl45_by_dt: dict[str, list[dict[str, Any]]] = {}
    for r in signals:
        if r["in_hs300"] and not r["in_pool45"]:
            sigs_excl45_by_dt.setdefault(r["date"], []).append(r)

    date_to_idx = {d: i for i, d in enumerate(dates_25_26)}
    ablations = [
        run_portfolio_ablation(m, dates_25_26, date_to_idx, bench_soft05, bars_by_code, sigs_excl45_by_dt, slip_bps=10.0)
        for m in ("v6_baseline", "v6_veto_bad", "v6_veto_tail", "v6_half_warn", "v6_rank_boost")
    ]

    results = {
        "window_60m": f"{START_60M}..{END_DATE}",
        "window_15m": f"{START_15M}..{END_DATE}",
        "coverage": {
            "total_signals_25_26": len(signals),
            "matched_60m": matched60,
            "matched_60m_pct": round(matched60 / max(1, len(signals)) * 100.0, 1),
            "total_signals_26h2": total_h2,
            "matched_15m": matched15,
            "matched_15m_pct": round(matched15 / max(1, total_h2) * 100.0, 1),
            "stocks_60m_ok": ok60,
            "stocks_60m_fail": fail60,
            "stocks_15m_ok": ok15,
            "stocks_15m_fail": fail15,
        },
        "hs300_excl45_60m_buckets": _bucket_summary(excl45_60, "m60_label"),
        "pool45_60m_buckets": _bucket_summary(pool45_60, "m60_label"),
        "hs300_excl45_15m_buckets": _bucket_summary(excl45_15, "m15_label"),
        "pool45_15m_buckets": _bucket_summary(pool45_15, "m15_label"),
        "hs300_excl45_60m_splits": _single_feature_splits(excl45_60, "m60", splits_cfg_60),
        "hs300_excl45_15m_splits": _single_feature_splits(excl45_15, "m15", splits_cfg_15),
        "portfolio_ablation_excl45_10bps": ablations,
    }
    results = _sanitize(results)
    with open(OUT_JSON, "w", encoding="utf-8") as fp:
        json.dump(results, fp, ensure_ascii=False, indent=2)

    # Render concise markdown report
    def fmt_b(row: dict[str, Any]) -> str:
        def s(x: dict[str, Any]) -> str:
            return f"{x['wr']}% / {x['mean']:+.2f}% / {x['pf']}" if x["n"] else "-"
        return f"| {row['n']} | {row['next_gap_mean'] if row['next_gap_mean'] is not None else '-'}% | {row['dd10_mean'] if row['dd10_mean'] is not None else '-'}% | {s(row['r5_base'])} | {s(row['r_adapt_base'])} | {s(row['r20_base'])} |"

    lines = [
        "# 威科夫 v6 关键日分钟线实证报告（2025–2026）",
        "",
        f"> **数据源**：新浪免费未复权分钟线（`60m` 覆盖 `{START_60M}..{END_DATE}`，匹配 `{matched60}/{len(signals)}` = `{results['coverage']['matched_60m_pct']}%`；`15m` 覆盖 `{START_15M}..{END_DATE}`，匹配 `{matched15}/{total_h2}` = `{results['coverage']['matched_15m_pct']}%`）。  ",
        "> **前瞻收益口径**：clean 乘法 `hfq` 日线，`t+1` 开盘买入（跳过一字涨停），扣基础交易成本 `0.13%`（组合消融另加双边 `10bps` 滑点、T+1、1R 保本 `1.003`、`HS300 < MA60` 半仓、`max_pos=5`）。",
        "",
        "## 1. 主验收场 `HS300_excl45` — 2 年 `60m` 分桶表现",
        "| 分桶 | n | 次日开盘跳空 | 10日最大下探 | r5 (WR/均值/PF) | r_adapt (WR/均值/PF) | r20 (WR/均值/PF) |",
        "|---|---:|---:|---:|---|---|---|",
    ]
    for k, v in results["hs300_excl45_60m_buckets"].items():
        lines.append(f"| `{k}` {fmt_b(v)}")

    lines += [
        "",
        "## 2. 主验收场 `HS300_excl45` — 近半年 `15m` 分桶表现",
        "| 分桶 | n | 次日开盘跳空 | 10日最大下探 | r5 (WR/均值/PF) | r_adapt (WR/均值/PF) | r20 (WR/均值/PF) |",
        "|---|---:|---:|---:|---|---|---|",
    ]
    for k, v in results["hs300_excl45_15m_buckets"].items():
        lines.append(f"| `{k}` {fmt_b(v)}")

    lines += [
        "",
        "## 3. 副对照 `Pool45` — 2 年 `60m` 分桶表现",
        "| 分桶 | n | 次日开盘跳空 | 10日最大下探 | r5 (WR/均值/PF) | r_adapt (WR/均值/PF) | r20 (WR/均值/PF) |",
        "|---|---:|---:|---:|---|---|---|",
    ]
    for k, v in results["pool45_60m_buckets"].items():
        lines.append(f"| `{k}` {fmt_b(v)}")

    lines += [
        "",
        "## 4. 单特征切分检验（`HS300_excl45` · `60m` 2 年）",
        "| 特征 | 组别 | n | 次日跳空 | r5 均值/PF | r_adapt 均值/PF | r20 均值/PF |",
        "|---|---|---:|---:|---|---|---|",
    ]
    for fname, grp in results["hs300_excl45_60m_splits"].items():
        for side, sv in grp.items():
            r5s = f"{sv['r5']['mean']:+.2f}% / {sv['r5']['pf']}" if sv["r5"]["n"] else "-"
            ras = f"{sv['r_adapt']['mean']:+.2f}% / {sv['r_adapt']['pf']}" if sv["r_adapt"]["n"] else "-"
            r20s = f"{sv['r20']['mean']:+.2f}% / {sv['r20']['pf']}" if sv["r20"]["n"] else "-"
            lines.append(f"| {fname} | `{side}` | {sv['n']} | {sv['gap'] if sv['gap'] is not None else '-'}% | {r5s} | {ras} | {r20s} |")

    lines += [
        "",
        "## 5. 单特征切分检验（`HS300_excl45` · `15m` 近半年）",
        "| 特征 | 组别 | n | 次日跳空 | r5 均值/PF | r_adapt 均值/PF | r20 均值/PF |",
        "|---|---|---:|---:|---|---|---|",
    ]
    for fname, grp in results["hs300_excl45_15m_splits"].items():
        for side, sv in grp.items():
            r5s = f"{sv['r5']['mean']:+.2f}% / {sv['r5']['pf']}" if sv["r5"]["n"] else "-"
            ras = f"{sv['r_adapt']['mean']:+.2f}% / {sv['r_adapt']['pf']}" if sv["r_adapt"]["n"] else "-"
            r20s = f"{sv['r20']['mean']:+.2f}% / {sv['r20']['pf']}" if sv["r20"]["n"] else "-"
            lines.append(f"| {fname} | `{side}` | {sv['n']} | {sv['gap'] if sv['gap'] is not None else '-'}% | {r5s} | {ras} | {r20s} |")

    lines += [
        "",
        "## 6. 组合层消融（`HS300_excl45` · `2025–2026` · `max_pos=5` · `soft05` · `10bps` 滑点）",
        "| 策略变体 | 总收益 | CAGR | MaxDD | Sharpe | 笔数 | WR | PF |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for a in ablations:
        lines.append(f"| `{a['mode']}` | {a['total_ret_pct']:+.2f}% | {a['cagr_pct']:+.2f}% | {a['max_dd_pct']:.2f}% | {a['sharpe']:.2f} | {a['trades']} | {a['wr_pct']:.1f}% | {a['pf']:.2f} |")

    lines += [
        "",
        "*注：本报告严格基于样本外免费历史分钟线真实测算；是否将分钟体检晋升为 `v6.2` 硬过滤规则，以主验收场 `HS300_excl45` 跨特征与组合消融稳定性为准。*",
    ]
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[intraday_study] Saved {OUT_JSON.name} & {OUT_MD.name} in {time.time()-t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

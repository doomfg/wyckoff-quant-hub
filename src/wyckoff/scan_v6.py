#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""威科夫 v6 每日全池扫描（方案A：HS300 ∪ Pool45 = 336 只，adaptive_12）。

规则要点（均经 2015–2026 clean hfq 池外实证与零前视截断测试验证）：
1. 入场内核：保留实证最强 A起涨点 / B1三高确认（vr20 分母为前 20 日均量）。
2. 派发否决闸门（DistVeto）：对偶派发状态机（BC → AR(ICE) → ST(vol<vol_BC) → RHS）+ 窄幅巨量滞涨禁买。
3. RS 相对强弱过滤（60 日 vs sh000300）：大盘跌日抗跌均值 >= 0 或涨日领涨均值 >= 0，并参与排序。
4. 软大盘仓位缩放：HS300 >= MA60 时 1.0x，HS300 < MA60 时降半仓 0.5x。
5. 波动率自适应持有期（adaptive_12）：hold_days = clip(round(12 * RV_med250 / RV20), 5, 25)。
6. 辅助观察：《擒庄》表 18.2 动态四线市场宽度、被否决信号清单、地量黄金坑（M2d_GOLDEN_PIT）影子观察。
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import atomic_write_json, dump_json, should_update_latest
from src.common.market_data import benchmark_code, load_status, load_universe, read_csv_bars
from src.common.tz import sh_timestamp

SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans"


def prep_indicators(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strictly causal bar-by-bar indicators for v6 scanning & paper execution."""
    cs = [r["c"] for r in rows]
    vs = [r["v"] for r in rows]
    hs = [r["h"] for r in rows]
    ls = [r["l"] for r in rows]

    log_rets: list[float | None] = [None] * len(rows)
    rv20_hist: list[float] = []

    for i, r in enumerate(rows):
        c, h, l, v = r["c"], r["h"], r["l"], r["v"]
        r["ma5"] = sum(cs[i - 4 : i + 1]) / 5 if i >= 4 else None
        r["ma10"] = sum(cs[i - 9 : i + 1]) / 10 if i >= 9 else None
        r["ma20"] = sum(cs[i - 19 : i + 1]) / 20 if i >= 19 else None
        r["ma60"] = sum(cs[i - 59 : i + 1]) / 60 if i >= 59 else None
        r["ma200"] = sum(cs[i - 199 : i + 1]) / 200 if i >= 199 else None

        v20_prev = sum(vs[i - 20 : i]) / 20 if i >= 20 else None
        r["vr"] = (v / v20_prev) if (v20_prev and v20_prev > 0) else None
        rng = h - l
        r["rng"] = rng
        r["cp"] = (c - l) / rng if rng > 1e-9 else 0.5
        r["chg"] = (c / cs[i - 1] - 1.0) * 100.0 if i > 0 and cs[i - 1] > 0 else 0.0
        r["ret1"] = (c / cs[i - 1] - 1.0) if i > 0 and cs[i - 1] > 0 else 0.0
        r["ret10"] = (c / cs[i - 10] - 1.0) if i >= 10 and cs[i - 10] > 0 else None
        r["ret60"] = (c / cs[i - 60] - 1.0) if i >= 60 and cs[i - 60] > 0 else None

        if i > 0 and cs[i - 1] > 0 and c > 0:
            log_rets[i] = math.log(c / cs[i - 1])

        tr = max(
            rng,
            abs(h - cs[i - 1]) if i > 0 else 0.0,
            abs(l - cs[i - 1]) if i > 0 else 0.0,
        )
        r["tr"] = tr
        r["atr14"] = sum(rows[k]["tr"] for k in range(i - 13, i + 1)) / 14 if i >= 13 else tr
        r["atr"] = sum(rows[k]["tr"] for k in range(i - 19, i + 1)) / 20 if i >= 19 else tr
        atr14_prev = rows[i - 1]["atr14"] if i >= 1 else None
        atr20_prev = rows[i - 1]["atr"] if i >= 1 else None
        r["atr14_prev"] = atr14_prev
        r["rr20"] = (rng / atr20_prev) if (atr20_prev and atr20_prev > 1e-9) else None

        # Previous 60d range position & 20d amplitude
        if i >= 60:
            p60_h = max(hs[i - 60 : i])
            p60_l = min(ls[i - 60 : i])
            r["pos_60"] = (c - p60_l) / (p60_h - p60_l) if p60_h > p60_l else 0.5
        else:
            r["pos_60"] = 0.5

        if i >= 20:
            p20_h = max(hs[i - 20 : i])
            p20_l = min(ls[i - 20 : i])
            r["amp20"] = (p20_h / p20_l - 1.0) if p20_l > 0 else None
        else:
            r["amp20"] = None

        # OKR / VDB primitives for Distribution FSM
        r["is_OKR"] = (i >= 1) and (h > hs[i - 1]) and (l < ls[i - 1]) and (c <= 0.5 * (h + l))
        r["is_VDB"] = (
            bool(atr14_prev)
            and (c > r["o"])
            and ((c - r["o"]) >= 1.5 * atr14_prev)
            and ((r["vr"] or 0.0) >= 1.5)
            and (r["cp"] >= 0.70)
        )
        r["is_narrow_huge_vol"] = (
            r["amp20"] is not None
            and r["amp20"] <= 0.18
            and (r["vr"] or 0.0) >= 2.5
            and r["rr20"] is not None
            and r["rr20"] <= 0.85
        )

        # Structural ground volume (20% of prior 500d peak volume, min 120 bars)
        if i >= 120:
            pk_start = max(0, i - 500)
            pk_v = max(vs[pk_start:i])
            r["is_ground_vol"] = (pk_v > 0) and (v / pk_v <= 0.20)
        else:
            r["is_ground_vol"] = False

        # Realized vol RV20 & causal 250d median -> adaptive_12 hold days [5, 25]
        if i >= 20:
            lr_win = [x for x in log_rets[i - 19 : i + 1] if x is not None]
            if len(lr_win) >= 15:
                mu = sum(lr_win) / len(lr_win)
                var = sum((x - mu) ** 2 for x in lr_win) / len(lr_win)
                rv = math.sqrt(var) * math.sqrt(252.0)
                r["rv20"] = rv
                rv20_hist.append(rv)
            else:
                r["rv20"] = None
        else:
            r["rv20"] = None

        if r["rv20"] is not None and r["rv20"] > 1e-6 and len(rv20_hist) >= 60:
            rv_med = statistics.median(rv20_hist[-250:])
            r["rv_med250"] = rv_med
            r["hold_days"] = int(max(5, min(25, round(12.0 * (rv_med / r["rv20"])))))
        else:
            r["rv_med250"] = None
            r["hold_days"] = 12

    return rows


def detect_v5_signal(rows: list[dict[str, Any]], i: int) -> str | None:
    """Core proven A起涨点 / B1三高确认 trigger."""
    r = rows[i]
    if r.get("ma20") is None or r["ma20"] <= 0:
        return None
    d20 = (r["c"] / r["ma20"] - 1.0) * 100.0
    vr = r.get("vr") or 0.0
    if r["chg"] >= 3.0 and vr >= 1.5 and d20 < 3.0 and r["cp"] >= 0.70:
        if i >= 2:
            p, pp = rows[i - 1], rows[i - 2]
            day1_3h = p["h"] > pp["h"] and p["l"] > pp["l"] and p["c"] > pp["c"]
            day2_3h = r["h"] > p["h"] and r["l"] > p["l"] and r["c"] > p["c"]
            if day1_3h and day2_3h:
                return "B1三高确认"
        return "A起涨点"
    return None


def detect_shadow_signal(rows: list[dict[str, Any]], i: int) -> tuple[str | None, list[str]]:
    r = rows[i]
    if r.get("ma20") is None or r["chg"] < 3.0:
        return None, []
    d20 = (r["c"] / r["ma20"] - 1.0) * 100.0
    vr = r.get("vr") or 0.0
    reasons: list[str] = []
    if vr < 1.5:
        reasons.append(f"量比{vr:.2f}<1.5")
    if d20 >= 3.0:
        reasons.append(f"距MA20 {d20:.1f}%≥3%")
    if r["cp"] < 0.70:
        reasons.append(f"收盘位{r['cp']:.2f}<0.7")
    if not reasons:
        return None, []
    return "未触发：" + "；".join(reasons), reasons


def compute_dist_veto_series(rows: list[dict[str, Any]]) -> list[tuple[bool, int]]:
    """Dual Distribution Veto FSM: D_IDLE(0) -> D_BC(1) -> D_AR(2) -> D_RHS(3).

    Returns list of (dist_veto_bool, dist_state_int) aligned to rows.
    """
    D_IDLE, D_BC, D_AR, D_RHS = 0, 1, 2, 3
    dst = D_IDLE
    bc_high = bc_vol = ice = 0.0
    bc_t = ar_dt = rhs_dt = -9999
    out: list[tuple[bool, int]] = []
    for t, r in enumerate(rows):
        if t < 40 or r.get("vr") is None:
            out.append((False, D_IDLE))
            continue
        h, l, c, v = r["h"], r["l"], r["c"], r["v"]
        vr = r["vr"]
        p60 = r["pos_60"]
        if dst == D_IDLE:
            if p60 >= 0.80 and vr >= 2.0 and (r["is_OKR"] or r["ret1"] >= 0.05 or r["cp"] <= 0.45):
                dst = D_BC
                bc_high, bc_vol, bc_t, ice = h, v, t, l
        elif dst == D_BC:
            if t - bc_t <= 3 and h > bc_high and vr >= 1.8:
                bc_high, bc_vol, bc_t = h, max(bc_vol, v), t
            if l < ice:
                ice = l
            if 2 <= t - bc_t <= 12 and c < bc_high * 0.96:
                dst = D_AR
                ar_dt = t
            elif t - bc_t > 12:
                dst = D_IDLE
        elif dst == D_AR:
            if l < ice:
                ice = l
            if c > bc_high * 1.03 and r["is_VDB"]:
                dst = D_IDLE
            elif t - ar_dt >= 2 and 0.94 * bc_high <= h <= 1.02 * bc_high and v < bc_vol:
                dst = D_RHS
                rhs_dt = t
            elif t - ar_dt > 30:
                dst = D_IDLE
        elif dst == D_RHS:
            if (c > bc_high * 1.03 and r["is_VDB"]) or (t - rhs_dt > 45):
                dst = D_IDLE
            elif c < ice * 0.92 and t - rhs_dt > 20:
                dst = D_IDLE
        out.append((dst == D_RHS, dst))
    return out


def compute_rs_60(rows: list[dict[str, Any]], idx: int, bench_ret_map: dict[str, float]) -> tuple[float | None, float | None, bool]:
    """Compute 60d RS_Down / RS_Up excess vs sh000300.

    Matches research fsm.py: rs_ok = (rs_down_60 >= 0) or (rs_up_60 >= 0).
    If fewer than 60 bars exist or both buckets have <5 index days, returns True so new IPOs don't crash.
    """
    start = max(1, idx - 59)
    dn_ex: list[float] = []
    up_ex: list[float] = []
    for k in range(start, idx + 1):
        d = rows[k]["date"]
        br = bench_ret_map.get(d)
        if br is None:
            continue
        ex = rows[k]["ret1"] - br
        if br < -0.005:
            dn_ex.append(ex)
        elif br > 0.005:
            up_ex.append(ex)
    rs_down = (sum(dn_ex) / len(dn_ex)) if len(dn_ex) >= 5 else None
    rs_up = (sum(up_ex) / len(up_ex)) if len(up_ex) >= 5 else None
    if rs_down is None and rs_up is None:
        return None, None, False
    ok = (rs_down is not None and rs_down >= 0.0) or (rs_up is not None and rs_up >= 0.0)
    return rs_down, rs_up, ok


def detect_golden_pit(rows: list[dict[str, Any]], idx: int) -> dict[str, Any] | None:
    """Book-8 M2d_GOLDEN_PIT shadow detector (strictly causal isolated-pivot box)."""
    if idx < 130:
        return None

    def _is_pit_at(t_end: int) -> tuple[bool, float | None, float | None, int]:
        cur_ph = cur_pl = None
        last_ph_t = last_pl_t = -9999
        for t in range(2, t_end + 1):
            hm2, hm1, h0 = rows[t - 2]["h"], rows[t - 1]["h"], rows[t]["h"]
            lm2, lm1, l0 = rows[t - 2]["l"], rows[t - 1]["l"], rows[t]["l"]
            if hm1 > hm2 and hm1 > h0 and lm1 > lm2 and lm1 > l0:
                cur_ph = hm1
                last_ph_t = t - 1
            if hm1 < hm2 and hm1 < h0 and lm1 < lm2 and lm1 < l0:
                cur_pl = lm1
                last_pl_t = t - 1
        if cur_ph is None or cur_pl is None or cur_pl <= 0:
            return False, None, None, 0
        box_age = t_end - min(last_ph_t, last_pl_t)
        box_width = (cur_ph - cur_pl) / cur_pl
        r = rows[t_end]
        if r.get("ma60") is None or r["c"] > r["ma60"]:
            return False, cur_pl, cur_ph, box_age
        g_cnt = sum(1 for k in range(max(0, t_end - 9), t_end + 1) if rows[k]["is_ground_vol"])
        if g_cnt < 4 or box_age < 15 or box_width > 0.35:
            return False, cur_pl, cur_ph, box_age
        eps_box = max(0.01, 0.5 * (r.get("atr14_prev") or 0.0) / r["c"])
        prev_min_l = min(rows[k]["l"] for k in range(max(0, t_end - 5), t_end))
        vr = r.get("vr") or 0.0
        ok = (prev_min_l < cur_pl * (1.0 - eps_box)) and (r["c"] > cur_pl) and (vr >= 1.2) and (r["cp"] >= 0.50)
        return ok, cur_pl, cur_ph, box_age

    hit_now, bl, bh, age = _is_pit_at(idx)
    if not hit_now:
        return None
    hit_prev, _, _, _ = _is_pit_at(idx - 1)
    if hit_prev:
        return None
    return {
        "box_low": round(bl, 2) if bl is not None else None,
        "box_high": round(bh, 2) if bh is not None else None,
        "box_age": int(age),
    }


def compute_breadth_4line(
    data_hs300: dict[str, list[dict[str, Any]]],
    bench_dates: list[str],
    target_date: str,
) -> dict[str, Any]:
    """Dynamic 4-line Position Sheet (《擒庄》Table 18.2) across HS300 constituents.

    Enforces (2,4)/(1,3) exclusion and forbids 2->1 / 4->3 downgrades.
    """
    if target_date not in bench_dates:
        idx_t = len(bench_dates) - 1
    else:
        idx_t = bench_dates.index(target_date)
    sample_dates = [
        bench_dates[idx_t],
        bench_dates[max(0, idx_t - 5)],
        bench_dates[max(0, idx_t - 10)],
    ]
    counts: dict[str, list[int]] = {d: [0, 0, 0, 0] for d in sample_dates}
    active_by_d: dict[str, int] = {d: 0 for d in sample_dates}
    active_stocks = 0

    for _code, rows in data_hs300.items():
        if len(rows) < 65:
            continue
        active_stocks += 1
        lt = 0  # 0 neutral, 2 long up, 4 long down
        st = 0
        # Walk causal states forward and forward-fill each sample_date with latest bar <= sample_date (FIX-38)
        states_at: dict[str, tuple[int, int]] = {}
        sample_sorted = sorted(set(sample_dates))
        s_ptr = 0
        for r in rows:
            d = r["date"]
            while s_ptr < len(sample_sorted) and sample_sorted[s_ptr] < d:
                if states_at:
                    states_at[sample_sorted[s_ptr]] = (st, lt)
                s_ptr += 1
            if d > target_date:
                break
            m60, m10 = r.get("ma60"), r.get("ma10")
            r60, r10 = r.get("ret60"), r.get("ret10")
            st = 0
            if m60 is not None and m10 is not None and r60 is not None and r10 is not None:
                c = r["c"]
                if lt == 2 and c < m60 * 0.97 and r60 < 0.05:
                    lt = 0
                elif lt == 4 and c > m60 * 1.03 and r60 > -0.05:
                    lt = 0
                if c > m60 and r60 >= 0.15:
                    lt = 2
                elif c < m60 and r60 <= -0.15:
                    lt = 4

                if c > m10 and r10 >= 0.04:
                    st = 1
                elif c < m10 and r10 <= -0.04:
                    st = 3

            states_at["__last__"] = (st, lt)
            while s_ptr < len(sample_sorted) and sample_sorted[s_ptr] == d:
                states_at[sample_sorted[s_ptr]] = (st, lt)
                s_ptr += 1
        while s_ptr < len(sample_sorted):
            if "__last__" in states_at:
                states_at[sample_sorted[s_ptr]] = states_at["__last__"]
            s_ptr += 1

        for sd in sample_dates:
            if sd not in states_at:
                continue
            s_val, l_val = states_at[sd]
            active_by_d[sd] += 1
            if s_val == 1:
                counts[sd][0] += 1
            if l_val == 2:
                counts[sd][1] += 1
            if s_val == 3:
                counts[sd][2] += 1
            if l_val == 4:
                counts[sd][3] += 1

    c0 = counts[sample_dates[0]]
    c5 = counts[sample_dates[1]]
    c10 = counts[sample_dates[2]]
    denom0 = max(1, active_by_d[sample_dates[0]])
    ratio = round(c0[1] / (c0[3] + 1.0), 2)
    delta_b5 = (c0[1] - c5[1]) - (c0[3] - c5[3])
    delta_b10 = (c0[1] - c10[1]) - (c0[3] - c10[3])
    if ratio >= 3.0:
        label = "强多头格局（位置2显著占优）"
    elif ratio >= 1.2:
        label = "偏多震荡"
    elif ratio >= 0.7:
        label = "多空均衡"
    else:
        label = "偏空防守（位置4占优）"
    return {
        "date": sample_dates[0],
        "sample_size": active_stocks,
        "active_count": active_by_d[sample_dates[0]],
        "pos1": c0[0],
        "pos2": c0[1],
        "pos3": c0[2],
        "pos4": c0[3],
        "pos1_pct": round(c0[0] / denom0 * 100.0, 1),
        "pos2_pct": round(c0[1] / denom0 * 100.0, 1),
        "pos3_pct": round(c0[2] / denom0 * 100.0, 1),
        "pos4_pct": round(c0[3] / denom0 * 100.0, 1),
        "breadth_ratio": ratio,
        "delta_b5": delta_b5,
        "delta_b10": delta_b10,
        "label": label,
    }


def build_benchmark_regime(bench_code: str, target_date: str | None = None) -> tuple[dict[str, Any], dict[str, float], list[str]]:
    rows = read_csv_bars(bench_code, drop_intraday=True)
    if not rows:
        return {"code": bench_code, "available": False, "regime_slot_scale": 1.0}, {}, []
    prep_indicators(rows)
    bench_dates = [r["date"] for r in rows]
    bench_ret_map = {r["date"]: r["ret1"] for r in rows[1:]}
    if target_date:
        idx = next((k for k, r in enumerate(rows) if r["date"] == target_date), len(rows) - 1)
    else:
        idx = len(rows) - 1
    r = rows[idx]
    above_ma60 = bool(r["ma60"] and r["c"] >= r["ma60"])
    above_ma200 = bool(r["ma200"] and r["c"] > r["ma200"])
    bull_ma = bool(r["ma60"] and r["ma200"] and r["ma60"] > r["ma200"])
    slot_scale = 1.0 if above_ma60 else 0.5
    if bull_ma and above_ma60:
        label = "多头背景（1.0x满配）"
    elif above_ma60:
        label = "站上MA60（1.0x满配）"
    elif above_ma200:
        label = "跌破MA60·MA200上方（0.5x降半仓）"
    else:
        label = "空头背景·MA60下方（0.5x降半仓）"
    info = {
        "code": bench_code,
        "name": "沪深300",
        "available": True,
        "date": r["date"],
        "close": round(r["c"], 2),
        "chg_pct": round(r["chg"], 2),
        "ma20": round(r["ma20"], 2) if r["ma20"] else None,
        "ma60": round(r["ma60"], 2) if r["ma60"] else None,
        "ma200": round(r["ma200"], 2) if r["ma200"] else None,
        "above_ma60": above_ma60,
        "above_ma200": above_ma200,
        "bull_ma60_ma200": bull_ma,
        "regime_slot_scale": slot_scale,
        "regime_label": label,
    }
    return info, bench_ret_map, bench_dates


def scan(target_date: str | None = None) -> dict[str, Any]:
    uni = load_universe()
    stocks = uni["stocks"]
    bench_code = benchmark_code()
    status = load_status()

    bm_info, bench_ret_map, bench_dates = build_benchmark_regime(bench_code, target_date=target_date)
    if target_date and target_date not in bench_dates:
        raise ValueError(f"Target date {target_date} not found in {bench_code} trading calendar")
    canonical = target_date or bm_info.get("date") or status.get("canonical_latest_date")

    loaded: dict[str, list[dict[str, Any]]] = {}
    hs300_loaded: dict[str, list[dict[str, Any]]] = {}
    stale_codes: list[str] = []
    stale_details: dict[str, Any] = {}
    all_dates: list[str] = []

    for s in stocks:
        code = s["code"]
        rows = read_csv_bars(code, drop_intraday=True)
        if len(rows) <= 25:
            stale_codes.append(code)
            stale_details[code] = {"name": s["name"], "last_date": rows[-1]["date"] if rows else None, "reason": "bars<=25"}
            continue
        prep_indicators(rows)
        loaded[code] = rows
        if s.get("in_hs300"):
            hs300_loaded[code] = rows
        all_dates.append(rows[-1]["date"])

    if not canonical and all_dates:
        canonical = max(all_dates)
    if canonical and bm_info.get("date") != canonical:
        bm_info, bench_ret_map, bench_dates = build_benchmark_regime(bench_code, target_date=canonical)

    breadth = compute_breadth_4line(hs300_loaded, bench_dates, canonical) if canonical and bench_dates else {}

    signals: list[dict[str, Any]] = []
    vetoed_signals: list[dict[str, Any]] = []
    golden_pits: list[dict[str, Any]] = []
    shadows: list[dict[str, Any]] = []
    scanned = 0

    for s in stocks:
        code = s["code"]
        rows = loaded.get(code)
        if not rows:
            continue
        last_d = rows[-1]["date"]
        if canonical and last_d < canonical:
            stale_codes.append(code)
            stale_details[code] = {"name": s["name"], "last_date": last_d, "reason": "lagging"}
        idx = next((k for k in range(len(rows) - 1, -1, -1) if rows[k]["date"] == canonical), None)
        if idx is None or idx < 20:
            continue
        scanned += 1
        r = rows[idx]
        d20 = (r["c"] / r["ma20"] - 1.0) * 100.0 if r.get("ma20") else 0.0
        low_3d = min(rows[k]["l"] for k in range(max(0, idx - 2), idx + 1))
        atr20 = r.get("atr") or (r["c"] * 0.03)
        struct_stop = round(low_3d - 0.25 * atr20, 2)

        sig = detect_v5_signal(rows, idx)
        if sig:
            dv_series = compute_dist_veto_series(rows[: idx + 1])
            dist_rhs, dist_state = dv_series[idx]
            narrow_huge = bool(r["is_narrow_huge_vol"])
            rs_down, rs_up, rs_ok = compute_rs_60(rows, idx, bench_ret_map)
            vr_val = r.get("vr") or 0.0
            score = vr_val + 0.5 * (rs_down if rs_down is not None else 0.0) * 100.0

            rec = {
                "date": r["date"],
                "code": code,
                "name": s["name"],
                "board": s["board"],
                "pool_tag": s["pool_tag"],
                "in_pool45": bool(s.get("in_pool45")),
                "in_hs300": bool(s.get("in_hs300")),
                "signal": sig,
                "close": round(r["c"], 2),
                "open": round(r["o"], 2),
                "high": round(r["h"], 2),
                "low": round(r["l"], 2),
                "chg_pct": round(r["chg"], 2),
                "vr": round(vr_val, 2),
                "cp": round(r["cp"], 2),
                "dist_ma20_pct": round(d20, 2),
                "ma20": round(r["ma20"], 2) if r.get("ma20") else None,
                "ma60": round(r["ma60"], 2) if r.get("ma60") else None,
                "low_3d": round(low_3d, 2),
                "atr": round(atr20, 2),
                "struct_stop": struct_stop,
                "rv20_pct": round(r["rv20"] * 100.0, 1) if r.get("rv20") is not None else None,
                "hold_days": int(r["hold_days"]),
                "rs_down_60_pct": round(rs_down * 100.0, 2) if rs_down is not None else None,
                "rs_up_60_pct": round(rs_up * 100.0, 2) if rs_up is not None else None,
                "dist_state": int(dist_state),
                "score": round(score, 2),
            }

            veto_reasons: list[str] = []
            if dist_rhs:
                veto_reasons.append("派发状态机RHS")
            if narrow_huge:
                veto_reasons.append("窄幅巨量滞涨")
            if not rs_ok:
                veto_reasons.append("60日RS弱势")

            if veto_reasons:
                rec["veto_reasons"] = veto_reasons
                vetoed_signals.append(rec)
            else:
                signals.append(rec)
        else:
            sh_txt, reasons = detect_shadow_signal(rows, idx)
            if sh_txt:
                shadows.append({
                    "date": r["date"],
                    "code": code,
                    "name": s["name"],
                    "pool_tag": s["pool_tag"],
                    "in_pool45": bool(s.get("in_pool45")),
                    "sig": sh_txt,
                    "reasons": reasons,
                    "close": round(r["c"], 2),
                    "chg_pct": round(r["chg"], 2),
                    "vr": round(r["vr"] or 0.0, 2),
                })

        gp = detect_golden_pit(rows, idx)
        if gp:
            golden_pits.append({
                "date": r["date"],
                "code": code,
                "name": s["name"],
                "board": s["board"],
                "pool_tag": s["pool_tag"],
                "close": round(r["c"], 2),
                "chg_pct": round(r["chg"], 2),
                "vr": round(r["vr"] or 0.0, 2),
                "cp": round(r["cp"], 2),
                **gp,
            })

    # Rank signals purely by score (aligned with backtest.py; no forced B1 top-ranking)
    signals.sort(key=lambda x: (-x["score"], x["code"]))
    vetoed_signals.sort(key=lambda x: (0 if x["in_pool45"] else 1, -x["score"]))
    golden_pits.sort(key=lambda x: -x["vr"])
    # Prioritize Pool45 stocks in shadows, then highest volume ratio
    shadows.sort(key=lambda x: (0 if x["in_pool45"] else 1, -x["vr"]))

    if len(stocks) >= 10 and scanned / len(stocks) < 0.90:
        raise RuntimeError(f"Scan coverage too low: {scanned}/{len(stocks)} (<90%)")

    slot_scale = float(bm_info.get("regime_slot_scale", 1.0))
    payload = {
        "version": "v6",
        "date": canonical,
        "generated_at": sh_timestamp(),
        "universe_size": len(stocks),
        "scanned_count": scanned,
        "signals_count": len(signals),
        "signals": signals,
        "vetoed_count": len(vetoed_signals),
        "vetoed_signals": vetoed_signals[:30],
        "golden_pits_count": len(golden_pits),
        "golden_pits": golden_pits[:20],
        "shadows_count": len(shadows),
        "shadows": shadows[:30],
        "benchmark": bm_info,
        "breadth_4line": breadth,
        "regime_slot_scale": slot_scale,
        "stale_codes": sorted(set(stale_codes)),
        "stale_details": stale_details,
        "data_updated_at": status.get("updated_at"),
        "baseline_note": (
            "威科夫 v6（方案A）：HS300∪Pool45 共336只 · A/B1起涨点 + DistVeto派发否决 + 60日RS过滤 + "
            "HS300<MA60降半仓 + adaptive_12自适应周期(5-25日)。HS300_excl45 最新重跑(10bps+分日期税费，剔除sh601377，"
            "pit_mode=false 静态2026成分股池含幸存者偏差)：V6_PROD_EXACT_MOO 2015-2026 +14.47%(超额等权 -2.24%) / "
            "DD -23.3% / Sh 0.95；2019-2026 +18.69%(超额等权 -0.66%) / DD -23.5% / Sh 1.17。"
            "LIMIT1005 2015-2026 +14.45%(-2.25%) / DD -22.4% / Sh 0.97；2019-2026 +18.55%(-0.80%) / DD -21.1% / Sh 1.17。"
            "嵌套WF DSR=0.8100（n_trials=5）。"
        ),
    }

    if not canonical:
        raise RuntimeError("Unable to determine canonical scan date")
    SCANS_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(SCANS_DIR / f"{canonical}.json", payload, ensure_ascii=False, indent=2)
    if should_update_latest(SCANS_DIR / "latest.json", canonical, target_date):
        atomic_write_json(SCANS_DIR / "latest.json", payload, ensure_ascii=False, indent=2)

    print(
        f"[scan_v6] {canonical} | scanned={scanned}/{len(stocks)} | "
        f"signals={len(signals)} | vetoed={len(vetoed_signals)} | golden_pits={len(golden_pits)} | "
        f"shadows={len(shadows)} | stale={len(stale_codes)} | "
        f"HS300={bm_info.get('close')} ({slot_scale}x) | 4L={breadth.get('pos1')}/{breadth.get('pos2')}/{breadth.get('pos3')}/{breadth.get('pos4')}"
    )
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Wyckoff v6 daily universe scan")
    ap.add_argument("--date", default=None, help="Target trading date YYYY-MM-DD")
    args = ap.parse_args()
    scan(target_date=args.date)

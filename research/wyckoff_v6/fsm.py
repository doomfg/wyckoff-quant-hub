#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strictly causal Wyckoff v6 state machines (Accumulation / Re-acc / Distribution Veto)
and M0-M2 signal generators.

Every output array at index t depends ONLY on bars <= t.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from research.wyckoff_v6.data_loader import MarketPanel


def _roll_max_prev(arr: np.ndarray, w: int) -> np.ndarray:
    m = pd.DataFrame(arr).rolling(w, min_periods=w).max().to_numpy(dtype=np.float64)
    out = np.full_like(m, np.nan)
    out[1:] = m[:-1]
    return out


def _roll_min_prev(arr: np.ndarray, w: int) -> np.ndarray:
    m = pd.DataFrame(arr).rolling(w, min_periods=w).min().to_numpy(dtype=np.float64)
    out = np.full_like(m, np.nan)
    out[1:] = m[:-1]
    return out


def _shift1_bool(arr: np.ndarray) -> np.ndarray:
    out = np.zeros_like(arr, dtype=bool)
    out[1:] = arr[:-1]
    return out


def _shift1(arr: np.ndarray, fill: float = np.nan) -> np.ndarray:
    out = np.full_like(arr, fill, dtype=np.float64)
    out[1:] = arr[:-1]
    return out


def run_fsm_and_signals(panel: MarketPanel, ind: dict[str, Any]) -> dict[str, Any]:
    O, H, L, C, V = panel.open, panel.high, panel.low, panel.close, panel.vol
    valid = panel.valid
    T, N = C.shape

    vr20 = ind["vr20"]
    vr5 = ind["vr5"]
    cp = ind["close_pos"]
    ret1 = ind["ret1"]
    rng = ind["rng"]
    body = ind["body"]
    ma20 = ind["ma20"]
    ma60 = ind["ma60"]
    ma200 = ind["ma200"]
    atr14_prev = ind["atr14_prev"]
    atr20 = ind["atr20"]
    avg_rng5 = ind["avg_rng5"]
    avg_rng20 = ind["avg_rng20"]
    is_3H = ind["is_3H"]
    is_3H_vol = ind["is_3H_vol"]
    is_3L_vol = ind["is_3L_vol"]
    is_OKR = ind["is_OKR"]
    is_VDB = ind["is_VDB"]
    is_VSB = ind["is_VSB"]
    is_dead_corner = ind["is_dead_corner"]
    pos_60 = ind["pos_60"]
    ground_vol_10d = ind["ground_vol_10d"]
    prev20_high = ind["prev20_high"]
    prev5_high = ind["prev5_high"]
    prev5_min_vol = ind["prev5_min_vol"]
    bbw_rank_120 = ind["bbw_rank_120"]
    choke_recent_5 = ind["choke_recent_5"]
    is_doji = ind["is_doji"]
    box_high = ind["box_high"]
    box_low = ind["box_low"]
    box_age = ind["box_age"]
    box_width = ind["box_width"]
    ph_conf = ind["ph_conf"]

    # ------------------------------------------------------------------
    # M0a: Fixed v5 (A起涨点 / B1三高确认)
    # ------------------------------------------------------------------
    with np.errstate(divide="ignore", invalid="ignore"):
        d20 = np.where(ma20 > 0, (C / ma20 - 1.0) * 100.0, np.nan)
    m0a_v5 = valid & (ret1 >= 0.03) & (vr20 >= 1.5) & (d20 < 3.0) & (cp >= 0.70)
    m0a_b1 = m0a_v5 & _shift1_bool(is_3H) & is_3H

    # ------------------------------------------------------------------
    # M0b: 4-Week Rule (crossover above 20d high, Dennis futures benchmark)
    # ------------------------------------------------------------------
    prev_c = _shift1(C)
    prev_p20h = _shift1(prev20_high)
    m0b_4w = valid & np.isfinite(prev20_high) & (C > prev20_high) & (prev_c <= prev_p20h)

    # ------------------------------------------------------------------
    # M2a: Book-7 BB(13,1.618) squeeze + Choking vol -> >=2x doubling vol breakout
    # ------------------------------------------------------------------
    prev_bbw_rank = _shift1(bbw_rank_120)
    m2a_bb_choke = (
        valid
        & (prev_bbw_rank <= 0.30)
        & choke_recent_5
        & (V >= 2.0 * prev5_min_vol)
        & (vr20 >= 1.5)
        & (C > O)
        & (body >= 1.0 * atr14_prev)
        & (C > prev5_high)
    )

    # ------------------------------------------------------------------
    # M2b: Book-7 3-bar Doji confirmation (t-1 Doji -> t big bar -> enter t+1 open)
    # ------------------------------------------------------------------
    prev_doji = _shift1_bool(is_doji)
    prev_h = _shift1(H)
    m2b_doji_3bar = (
        valid
        & prev_doji
        & (C > O)
        & (body >= 1.2 * atr14_prev)
        & (C > prev_h)
        & (vr20 >= 1.2)
    )

    # ------------------------------------------------------------------
    # M2c: Book-8 isolated-pivot box break (Single-day vs 2-day sustained vs Regime)
    # ------------------------------------------------------------------
    with np.errstate(divide="ignore", invalid="ignore"):
        eps_box = np.fmax(0.01, np.where(C > 0, 0.5 * atr14_prev / C, 0.01))
    box_ok = valid & (box_age >= 10) & np.isfinite(box_high) & np.isfinite(box_low) & (box_width <= 0.30) & (box_width >= 0.04)
    above_bh = box_ok & (C > box_high * (1.0 + eps_box))
    m2c_single = above_bh & (~_shift1_bool(above_bh)) & (vr20 >= 1.5) & (vr20 <= 4.0) & (cp >= 0.65)
    # 2-day sustained volume breakout (Book-8 7.5.3 body & 7.5.4 bear box)
    two_day_ok = above_bh & _shift1_bool(above_bh) & (vr20 >= 1.3) & (_shift1(vr20, 0.0) >= 1.3)
    m2c_sustain = two_day_ok & (~_shift1_bool(two_day_ok))
    in_bull_stk = np.isfinite(ma60) & (C > ma60)
    m2c_regime = np.where(in_bull_stk, m2c_single, m2c_sustain)

    # ------------------------------------------------------------------
    # M2d: Book-8 Golden Pit (bear box + ground volume + reclaim)
    # ------------------------------------------------------------------
    prev4_min_l = _roll_min_prev(L, 5)
    m2d_golden_pit = (
        valid
        & (~in_bull_stk)
        & ground_vol_10d
        & (box_age >= 15)
        & np.isfinite(box_low)
        & (box_width <= 0.35)
        & (prev4_min_l < box_low * (1.0 - eps_box))
        & (C > box_low)
        & (vr20 >= 1.2)
        & (cp >= 0.50)
    )
    # Deduplicate consecutive days
    m2d_golden_pit = m2d_golden_pit & (~_shift1_bool(m2d_golden_pit))

    # ------------------------------------------------------------------
    # M1: Event-driven Accumulation / Re-accumulation FSM & Distribution Veto FSM
    # ------------------------------------------------------------------
    hh40 = _roll_max_prev(H, 40)
    ll40 = _roll_min_prev(L, 40)
    with np.errstate(divide="ignore", invalid="ignore"):
        amp40 = np.where(ll40 > 0, (hh40 - ll40) / ll40, np.nan)
    vr20_m10 = pd.DataFrame(vr20).rolling(10, min_periods=5).mean().to_numpy(dtype=np.float64)

    m1a_spring = np.zeros((T, N), dtype=bool)
    m1b_sos_joc = np.zeros((T, N), dtype=bool)
    m1c_lps = np.zeros((T, N), dtype=bool)
    m1_reacc_flag = np.zeros((T, N), dtype=bool)
    fsm_stop = np.full((T, N), np.nan, dtype=np.float64)
    fsm_tr_low = np.full((T, N), np.nan, dtype=np.float64)
    fsm_tr_high = np.full((T, N), np.nan, dtype=np.float64)

    dist_veto = np.zeros((T, N), dtype=bool)
    dist_state_arr = np.zeros((T, N), dtype=np.int8)

    # Constants for ACC FSM
    IDLE, SC_FOUND, AR_DONE, TR_BUILD, WAIT_C_ST, C_TESTED, SOS_DONE = 0, 1, 2, 3, 4, 5, 6
    # Constants for DIST FSM
    D_IDLE, D_BC, D_AR, D_RHS = 0, 1, 2, 3

    for j in range(N):
        # Accumulation state
        st = IDLE
        sc_low = sc_vol = sc_rng = 0.0
        sc_t = ar_t = tr_start = c_t = sos_t = -9999
        tr_low = tr_high = creek = joc_low = c_low = c_vol = 0.0
        in_break = False
        break_start = -9999
        break_low = 0.0
        break_vol = 0.0
        break_narrow = False

        # Distribution state
        dst = D_IDLE
        bc_high = bc_vol = ice = 0.0
        bc_t = ar_dt = rhs_dt = -9999

        for t in range(40, T):
            if not valid[t, j]:
                continue
            o, h, l, c, v = O[t, j], H[t, j], L[t, j], C[t, j], V[t, j]
            vr = vr20[t, j]
            vr_s = vr5[t, j]
            cpos = cp[t, j]
            rn = rng[t, j]
            a5 = avg_rng5[t, j]
            a20 = avg_rng20[t, j]
            at20 = atr20[t, j]
            m60 = ma60[t, j]
            m200 = ma200[t, j]
            p60 = pos_60[t, j]
            if not (np.isfinite(vr) and np.isfinite(a20) and np.isfinite(at20) and a20 > 0):
                continue

            # ---------- 1) Distribution Veto FSM (dual) ----------
            if dst == D_IDLE:
                if p60 >= 0.80 and vr >= 2.0 and (is_OKR[t, j] or ret1[t, j] >= 0.05 or cpos <= 0.45):
                    dst = D_BC
                    bc_high = h
                    bc_vol = v
                    bc_t = t
                    ice = l
            elif dst == D_BC:
                if t - bc_t <= 3 and h > bc_high and vr >= 1.8:
                    bc_high = h
                    bc_vol = max(bc_vol, v)
                    bc_t = t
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
                if c > bc_high * 1.03 and is_VDB[t, j]:
                    dst = D_IDLE  # demand resumed, invalidate distribution
                elif t - ar_dt >= 2 and h >= bc_high * 0.94 and h <= bc_high * 1.02 and v < bc_vol:
                    # Meng correction: ST vol < vol_BC is enough (not ultra-low!)
                    dst = D_RHS
                    rhs_dt = t
                elif t - ar_dt > 30:
                    dst = D_IDLE
            elif dst == D_RHS:
                # Exit veto if strong JOC breaks out above BC high, or 45 bars elapsed
                if (c > bc_high * 1.03 and is_VDB[t, j]) or (t - rhs_dt > 45):
                    dst = D_IDLE
                elif c < ice * 0.92 and t - rhs_dt > 20:
                    dst = D_IDLE

            dist_veto[t, j] = (dst == D_RHS)
            dist_state_arr[t, j] = dst

            # ---------- 2) Accumulation / Re-accumulation FSM ----------
            if st == IDLE:
                in_down = (np.isfinite(m60) and c < m60) or p60 <= 0.35
                # Path A: SC panic bar
                if in_down and rn >= 1.5 * a20 and vr >= 1.8 and c < o and cpos <= 0.45:
                    st = SC_FOUND
                    sc_low, sc_vol, sc_rng, sc_t = l, v, rn, t
                # Path B: China A-share no-SC long tight accumulation (《2016》Ch2§7)
                elif (
                    np.isfinite(amp40[t, j])
                    and amp40[t, j] <= 0.30
                    and np.isfinite(ll40[t, j])
                    and ll40[t, j] > 0
                    and (ground_vol_10d[t, j] or (np.isfinite(vr20_m10[t, j]) and vr20_m10[t, j] <= 0.85))
                ):
                    st = TR_BUILD
                    tr_low = ll40[t, j]
                    tr_high = hh40[t, j]
                    tr_start = t - 40
                    creek = tr_high
                    in_break = False

            elif st == SC_FOUND:
                if t - sc_t <= 3 and l < sc_low and vr >= 1.8:
                    sc_low = l
                    sc_vol = max(sc_vol, v)
                    sc_rng = max(sc_rng, rn)
                    sc_t = t
                elif 3 <= t - sc_t <= 15 and ph_conf[t, j]:
                    st = AR_DONE
                    tr_low = sc_low
                    tr_high = H[t - 1, j]
                    creek = tr_high
                    ar_t = t
                elif t - sc_t > 15:
                    st = IDLE

            elif st == AR_DONE:
                if l < sc_low * 0.97 and vr >= 1.3:
                    st = IDLE
                elif t - ar_t >= 2 and l <= sc_low * 1.06:
                    if v < 0.75 * sc_vol and rn < 0.85 * sc_rng and l >= sc_low * 0.985:
                        st = TR_BUILD
                        tr_start = sc_t
                        in_break = False
                elif t - ar_t > 30:
                    st = IDLE

            elif st == TR_BUILD:
                tr_age = t - tr_start
                # Expand TR upper slightly if non-decisive poke
                if h > tr_high and c <= tr_high * 1.02:
                    tr_high = max(tr_high, h)
                # Breakdown invalidation (if not reclaiming)
                if c < tr_low * 0.93 and vr >= 1.4:
                    st = IDLE
                    in_break = False
                    continue
                if tr_age > 120:
                    st = IDLE
                    in_break = False
                    continue

                is_reacc = bool(np.isfinite(m60) and np.isfinite(m200) and m60 > m200 and c > m60)

                # Track potential Spring / TSO (1-3 bar reclaim below tr_low)
                if not in_break and tr_age >= 15 and l < tr_low:
                    in_break = True
                    break_start = t
                    break_low = l
                    break_vol = v
                    break_narrow = bool(np.isfinite(a5) and rn <= 1.05 * a5)
                if in_break:
                    if l < break_low:
                        break_low = l
                    if v > break_vol:
                        break_vol = v
                    if t - break_start <= 3 and c > tr_low:
                        depth = (tr_low - break_low) / max(tr_low, 1e-9)
                        in_break = False
                        if depth <= 0.04 and np.isfinite(vr_s) and vr_s <= 0.90 and break_narrow:
                            # Type 2 low-vol Spring
                            m1a_spring[t, j] = True
                            m1_reacc_flag[t, j] = is_reacc
                            fsm_stop[t, j] = break_low - 0.25 * at20
                            st = C_TESTED
                            c_low = break_low
                            c_t = t
                        elif depth <= 0.04 and vr >= 1.3 and cpos >= 0.50:
                            # Type 3 derivative high-vol Spring
                            m1a_spring[t, j] = True
                            m1_reacc_flag[t, j] = is_reacc
                            fsm_stop[t, j] = break_low - 0.25 * at20
                            st = C_TESTED
                            c_low = break_low
                            c_t = t
                        else:
                            # TSO / high-vol wide shakeout -> wait for ST
                            st = WAIT_C_ST
                            c_low = break_low
                            c_vol = break_vol
                            c_t = t
                        fsm_tr_low[t, j] = tr_low
                        fsm_tr_high[t, j] = tr_high
                        continue
                    elif t - break_start > 3:
                        in_break = False
                        if c < tr_low * 0.97:
                            st = IDLE
                            continue

                # Dead-corner breakout (《新威》p.65: 3H + rising vol is enough!)
                if tr_age >= 15 and is_dead_corner[t - 1, j] and is_3H_vol[t, j] and c > tr_low * 1.02:
                    m1b_sos_joc[t, j] = True
                    m1_reacc_flag[t, j] = is_reacc
                    joc_low = min(l, tr_low)
                    creek = tr_high
                    fsm_stop[t, j] = max(l - 0.25 * at20, tr_low - 0.25 * at20)
                    fsm_tr_low[t, j] = tr_low
                    fsm_tr_high[t, j] = tr_high
                    st = SOS_DONE
                    sos_t = t
                # JOC strong breakout above CREEK
                elif tr_age >= 15 and c > tr_high and (
                    is_VDB[t, j] or (ret1[t, j] >= 0.025 and vr >= 1.5 and cpos >= 0.65)
                ):
                    m1b_sos_joc[t, j] = True
                    m1_reacc_flag[t, j] = is_reacc
                    joc_low = l
                    creek = tr_high
                    fsm_stop[t, j] = l - 0.25 * at20
                    fsm_tr_low[t, j] = tr_low
                    fsm_tr_high[t, j] = tr_high
                    st = SOS_DONE
                    sos_t = t

            elif st == WAIT_C_ST:
                if l < c_low * 0.97 and vr >= 1.2:
                    st = IDLE
                elif t - c_t >= 2 and l <= c_low * 1.06 and v <= 0.65 * c_vol and np.isfinite(a5) and rn <= 0.9 * a5:
                    m1a_spring[t, j] = True
                    fsm_stop[t, j] = min(l, c_low) - 0.25 * at20
                    st = C_TESTED
                    c_t = t
                elif t - c_t > 20:
                    st = IDLE

            elif st == C_TESTED:
                if c < c_low * 0.98 and vr >= 1.2:
                    st = TR_BUILD
                elif (is_3H_vol[t, j] or is_VDB[t, j]) and c > tr_low * 1.02:
                    m1b_sos_joc[t, j] = True
                    joc_low = min(l, c_low)
                    creek = tr_high
                    fsm_stop[t, j] = min(l, c_low) - 0.25 * at20
                    st = SOS_DONE
                    sos_t = t
                elif t - c_t > 20:
                    st = TR_BUILD

            elif st == SOS_DONE:
                if c < joc_low or (is_VSB[t, j] and c < creek):
                    st = TR_BUILD
                elif t - sos_t >= 1 and t - sos_t <= 15:
                    if (
                        vr <= 0.75
                        and np.isfinite(a20)
                        and rn <= 0.90 * a20
                        and l >= creek * 0.96
                        and l <= creek * 1.06
                        and c >= joc_low
                    ):
                        m1c_lps[t, j] = True
                        fsm_stop[t, j] = joc_low - 0.25 * at20
                        st = IDLE  # signal emitted, reset cycle cleanly
                elif t - sos_t > 15:
                    st = IDLE

            if st in (TR_BUILD, WAIT_C_ST, C_TESTED, SOS_DONE):
                fsm_tr_low[t, j] = tr_low
                fsm_tr_high[t, j] = tr_high

    # ------------------------------------------------------------------
    # M3 Composite Filters (strictly causal)
    # ------------------------------------------------------------------
    b_above_ma60_2d = ind["b_above_ma60"][:, None]
    b_bull_2d = ind["b_bull"][:, None]
    breadth_ok_2d = ((ind["breadth_ratio"] >= 1.0) | (ind["delta_B5"] > 0.0))[:, None]
    rs_leader = (np.nan_to_num(ind["rs_down_60"], nan=-1.0) >= 0.0) | (
        np.nan_to_num(ind["rs_up_60"], nan=-1.0) >= 0.0
    )
    veto_clean = (~dist_veto) & (~ind["is_narrow_huge_vol"])
    # P&F 3R filter using default structural stop (3d low - 0.25*atr20)
    default_stop = np.fmin(ind["prev3_low"] - 0.25 * atr20, C * 0.98)
    est_stop = np.where(np.isfinite(fsm_stop), fsm_stop, default_stop)
    risk_1r = np.maximum(C - est_stop, C * 0.015)
    pf_3r_ok = ind["pf_target_move"] >= 2.5 * risk_1r

    # Combined v6 candidate entry masks (for M3/M4/M5 ablations)
    v6_all_fsm = m1a_spring | m1b_sos_joc | m1c_lps
    v6_struct_plus_vol = m1b_sos_joc | m1c_lps | m2a_bb_choke | m2c_regime
    # RS filter ONLY on breakouts/re-acc/LPS, NOT on bottom Springs!
    v6_m3_filtered = (
        (m1a_spring & veto_clean & b_above_ma60_2d)
        | ((m1b_sos_joc | m1c_lps | m2a_bb_choke | m2c_regime) & veto_clean & b_above_ma60_2d & breadth_ok_2d & rs_leader & pf_3r_ok)
    )
    # Also a less restrictive M3 variant (breadth + veto + HS300) to avoid over-filtering
    v6_m3_core = (
        (m1a_spring | m1b_sos_joc | m1c_lps | m2a_bb_choke | m2c_regime)
        & veto_clean
        & b_above_ma60_2d
    )
    # M3 on M0a_V5 baseline (to isolate whether filters alone improve v5!)
    v5_m3_core = m0a_v5 & veto_clean & b_above_ma60_2d & breadth_ok_2d
    v5_m3_rs = m0a_v5 & veto_clean & b_above_ma60_2d & rs_leader

    return {
        "M0a_V5": m0a_v5,
        "M0a_B1": m0a_b1,
        "M0b_4W": m0b_4w,
        "M1a_FSM_SPRING": m1a_spring,
        "M1b_FSM_SOS_JOC": m1b_sos_joc,
        "M1c_FSM_LPS": m1c_lps,
        "M1_ALL_FSM": v6_all_fsm,
        "M1_REACC_FLAG": m1_reacc_flag,
        "M2a_BB_CHOKE": m2a_bb_choke,
        "M2b_DOJI_3BAR": m2b_doji_3bar,
        "M2c_BOX_SINGLE": m2c_single,
        "M2c_BOX_SUSTAIN": m2c_sustain,
        "M2c_BOX_REGIME": m2c_regime,
        "M2d_GOLDEN_PIT": m2d_golden_pit,
        "M3_V5_CORE": v5_m3_core,
        "M3_V5_RS": v5_m3_rs,
        "M3_V6_UNFILTERED": v6_struct_plus_vol,
        "M3_V6_CORE": v6_m3_core,
        "M3_V6_STRICT": v6_m3_filtered,
        "fsm_stop": fsm_stop,
        "fsm_tr_low": fsm_tr_low,
        "fsm_tr_high": fsm_tr_high,
        "dist_veto": dist_veto,
        "veto_clean": veto_clean,
        "pf_3r_ok": pf_3r_ok,
        "rs_leader": rs_leader,
        "breadth_ok_2d": breadth_ok_2d,
    }

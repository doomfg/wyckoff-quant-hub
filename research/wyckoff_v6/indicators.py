#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strictly causal, vectorized Wyckoff v6 indicators on aligned (T, N) matrices.

Zero lookahead guarantee:
- Moving averages, ATR, volatility, volume ratios use bars <= t only.
- Volume ratios (vr20, vr5) exclude bar t from the denominator (shift(1)).
- Isolated pivots P_H(i)/P_L(i) are confirmed strictly at t = i+1 close.
- Percentile ranks (BBW_rank_120) and RV_med use causal rolling windows ending at t.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from research.wyckoff_v6.data_loader import MarketPanel


def _roll_mean(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(arr).rolling(w, min_periods=min_p or w).mean().to_numpy(dtype=np.float64)


def _roll_std(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(arr).rolling(w, min_periods=min_p or w).std(ddof=0).to_numpy(dtype=np.float64)


def _roll_max(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(arr).rolling(w, min_periods=min_p or w).max().to_numpy(dtype=np.float64)


def _roll_min(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(arr).rolling(w, min_periods=min_p or w).min().to_numpy(dtype=np.float64)


def _roll_dense_apply(arr: np.ndarray, fn) -> np.ndarray:
    """Strictly causal rolling over finite (non-suspended) bars per column (FIX-10)."""
    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    for j in range(N):
        col = arr[:, j]
        idx_v = np.where(np.isfinite(col))[0]
        if idx_v.size == 0:
            continue
        out[idx_v, j] = fn(pd.Series(col[idx_v])).to_numpy(dtype=np.float64)
    return out


def _roll_mean_dense(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    mp = min_p or w
    return _roll_dense_apply(arr, lambda s: s.rolling(w, min_periods=mp).mean())


def _roll_std_dense(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    mp = min_p or w
    return _roll_dense_apply(arr, lambda s: s.rolling(w, min_periods=mp).std(ddof=0))


def _roll_max_dense(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    mp = min_p or w
    return _roll_dense_apply(arr, lambda s: s.rolling(w, min_periods=mp).max())


def _roll_min_dense(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    mp = min_p or w
    return _roll_dense_apply(arr, lambda s: s.rolling(w, min_periods=mp).min())


def _roll_median_dense(arr: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    mp = min_p or w
    return _roll_dense_apply(arr, lambda s: s.rolling(w, min_periods=mp).median())


def _lag_dense(arr: np.ndarray, k: int = 1, fill: float = np.nan) -> np.ndarray:
    """Strictly causal lag over finite (non-suspended) bars per column (FIX-10)."""
    T, N = arr.shape
    out = np.full((T, N), fill, dtype=np.float64)
    for j in range(N):
        col = arr[:, j]
        idx_v = np.where(np.isfinite(col))[0]
        if idx_v.size > k:
            out[idx_v[k:], j] = col[idx_v[:-k]]
    return out


def _shift1_dense(arr: np.ndarray, fill: float = np.nan) -> np.ndarray:
    return _lag_dense(arr, 1, fill=fill)


def _shift1(arr: np.ndarray, fill: float = np.nan) -> np.ndarray:
    out = np.full_like(arr, fill, dtype=np.float64)
    out[1:] = arr[:-1]
    return out


def _shift1_bool(arr: np.ndarray) -> np.ndarray:
    out = np.zeros_like(arr, dtype=bool)
    out[1:] = arr[:-1]
    return out


def _rolling_pct_rank(arr: np.ndarray, w: int = 120, min_p: int = 40) -> np.ndarray:
    """Fast causal percentile rank of arr[t] within arr[t-w+1..t]."""
    T, N = arr.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    # Vectorized over columns per lag offset (fast: w=120 loops over numpy slices)
    cnt = np.zeros((T, N), dtype=np.float64)
    le_cnt = np.zeros((T, N), dtype=np.float64)
    for k in range(w):
        if k == 0:
            lag = arr
        else:
            lag = np.full((T, N), np.nan, dtype=np.float64)
            lag[k:] = arr[:-k]
        ok = np.isfinite(lag) & np.isfinite(arr)
        cnt += ok
        le_cnt += ok & (lag <= arr)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(cnt >= min_p, le_cnt / cnt, np.nan)
    return out


def _compute_isolated_pivots_and_boxes(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, valid: np.ndarray
) -> dict[str, np.ndarray]:
    """Isolated pivots (《中国实战》7.4.3): P_H(i) confirmed strictly at t = i+1!

    At bar t, we inspect bar i = t-1 against i-1 = t-2 and i+1 = t.
    This guarantees zero lookahead bias.
    """
    T, N = close.shape
    ph_conf = np.zeros((T, N), dtype=bool)
    pl_conf = np.zeros((T, N), dtype=bool)

    if T >= 3:
        h_m2, h_m1, h_0 = high[:-2], high[1:-1], high[2:]
        l_m2, l_m1, l_0 = low[:-2], low[1:-1], low[2:]
        v3 = valid[:-2] & valid[1:-1] & valid[2:]
        ph_conf[2:] = v3 & (h_m1 > h_m2) & (h_m1 > h_0) & (l_m1 > l_m2) & (l_m1 > l_0)
        pl_conf[2:] = v3 & (h_m1 < h_m2) & (h_m1 < h_0) & (l_m1 < l_m2) & (l_m1 < l_0)

    # Forward-fill last confirmed pivot high/low and box age causally
    box_high = np.full((T, N), np.nan, dtype=np.float64)
    box_low = np.full((T, N), np.nan, dtype=np.float64)
    prev_ph = np.full((T, N), np.nan, dtype=np.float64)
    prev_pl = np.full((T, N), np.nan, dtype=np.float64)
    box_age = np.zeros((T, N), dtype=np.float64)

    cur_ph = np.full(N, np.nan)
    cur_pl = np.full(N, np.nan)
    p_ph = np.full(N, np.nan)
    p_pl = np.full(N, np.nan)
    last_ph_t = np.full(N, -9999, dtype=np.int64)
    last_pl_t = np.full(N, -9999, dtype=np.int64)

    for t in range(1, T):
        hi_mask = ph_conf[t]
        lo_mask = pl_conf[t]
        if hi_mask.any():
            p_ph[hi_mask] = cur_ph[hi_mask]
            cur_ph[hi_mask] = high[t - 1, hi_mask]
            last_ph_t[hi_mask] = t - 1
        if lo_mask.any():
            p_pl[lo_mask] = cur_pl[lo_mask]
            cur_pl[lo_mask] = low[t - 1, lo_mask]
            last_pl_t[lo_mask] = t - 1
        box_high[t] = cur_ph
        box_low[t] = cur_pl
        prev_ph[t] = p_ph
        prev_pl[t] = p_pl
        first_t = np.minimum(last_ph_t, last_pl_t)
        box_age[t] = np.where((first_t >= 0) & np.isfinite(cur_ph) & np.isfinite(cur_pl), t - first_t, 0.0)

    return {
        "ph_conf": ph_conf,
        "pl_conf": pl_conf,
        "box_high": box_high,
        "box_low": box_low,
        "prev_ph": prev_ph,
        "prev_pl": prev_pl,
        "box_age": box_age,
    }


def _compute_position_sheet_4line(
    close: np.ndarray,
    ma10: np.ndarray,
    ma60: np.ndarray,
    ret10: np.ndarray,
    ret60: np.ndarray,
    valid: np.ndarray,
    hs300_mask: np.ndarray,
) -> dict[str, Any]:
    """Dynamic 4-line Position Sheet (《擒庄》Table 18.2 / ch18-19).

    Rules strictly enforced:
    - pos2/pos4 (long-term up/down, >15% move proxy) cannot downgrade to pos1/pos3.
    - (2,4) and (1,3) co-existence forbidden.
    - (1,2), (3,4), (2,3), (1,4) allowed.
    """
    T, N = close.shape
    pos1 = np.zeros((T, N), dtype=bool)
    pos2 = np.zeros((T, N), dtype=bool)
    pos3 = np.zeros((T, N), dtype=bool)
    pos4 = np.zeros((T, N), dtype=bool)

    lt_state = np.zeros(N, dtype=np.int8)  # 0 neutral, 2 long up, 4 long down
    st_state = np.zeros(N, dtype=np.int8)  # 0 neutral, 1 short up, 3 short down

    for t in range(60, T):
        v = valid[t] & np.isfinite(ma60[t]) & np.isfinite(ma10[t])
        r60 = np.nan_to_num(ret60[t], nan=0.0)
        r10 = np.nan_to_num(ret10[t], nan=0.0)
        c = close[t]
        m60 = ma60[t]
        m10 = ma10[t]

        # Long-term state update (can only stay, go neutral, or flip 2 <-> 4)
        to_2 = v & (c > m60) & (r60 >= 0.15)
        to_4 = v & (c < m60) & (r60 <= -0.15)
        # Exit 2 -> 0 only when clearly loses MA60 and momentum evaporates
        exit_2 = (lt_state == 2) & v & (c < m60 * 0.97) & (r60 < 0.05)
        exit_4 = (lt_state == 4) & v & (c > m60 * 1.03) & (r60 > -0.05)
        lt_state[exit_2 | exit_4] = 0
        lt_state[to_2] = 2
        lt_state[to_4] = 4

        # Short-term state update (pos1/pos3, proxy 4%..15% 10d swing)
        st_up = v & (c > m10) & (r10 >= 0.04)
        st_dn = v & (c < m10) & (r10 <= -0.04)
        st_state[:] = 0
        st_state[st_up] = 1
        st_state[st_dn] = 3

        # Forbidden combinations enforced: (2,4) impossible by single lt_state; (1,3) impossible by single st_state
        pos2[t] = lt_state == 2
        pos4[t] = lt_state == 4
        pos1[t] = st_state == 1
        pos3[t] = st_state == 3

    hs_2d = hs300_mask.astype(bool) if hs300_mask.ndim == 2 else np.broadcast_to(hs300_mask.astype(bool)[None, :], (T, N))
    seen = np.maximum.accumulate(valid, axis=0)
    active_cnt = (hs_2d & seen).sum(axis=1).astype(np.float64)
    denom = np.maximum(active_cnt, 1.0)
    cnt1 = (pos1 & hs_2d).sum(axis=1).astype(np.float64)
    cnt2 = (pos2 & hs_2d).sum(axis=1).astype(np.float64)
    cnt3 = (pos3 & hs_2d).sum(axis=1).astype(np.float64)
    cnt4 = (pos4 & hs_2d).sum(axis=1).astype(np.float64)
    breadth_ratio = cnt2 / (cnt4 + 1.0)
    delta_B5 = np.zeros(T, dtype=np.float64)
    delta_B10 = np.zeros(T, dtype=np.float64)
    if T > 5:
        delta_B5[5:] = (cnt2[5:] - cnt2[:-5]) - (cnt4[5:] - cnt4[:-5])
    if T > 10:
        delta_B10[10:] = (cnt2[10:] - cnt2[:-10]) - (cnt4[10:] - cnt4[:-10])
    # Also percentage of active HS300 constituents (FIX-08)
    pos5 = ~(pos1 | pos2 | pos3 | pos4)
    return {
        "pos1": pos1, "pos2": pos2, "pos3": pos3, "pos4": pos4, "pos5": pos5,
        "cnt1": cnt1, "cnt2": cnt2, "cnt3": cnt3, "cnt4": cnt4,
        "active_cnt": active_cnt,
        "pos1_pct": cnt1 / denom * 100.0,
        "pos2_pct": cnt2 / denom * 100.0,
        "pos3_pct": cnt3 / denom * 100.0,
        "pos4_pct": cnt4 / denom * 100.0,
        "breadth_ratio": breadth_ratio,
        "delta_B5": delta_B5,
        "delta_B10": delta_B10,
    }


def _compute_pf_columns(
    high: np.ndarray,
    low: np.ndarray,
    valid: np.ndarray,
    box_size: np.ndarray,
    reversal_boxes: int = 1,
    window: int = 40,
) -> np.ndarray:
    """Strictly causal Point & Figure X/O reversal-column count over a rolling window."""
    T, N = high.shape
    out = np.zeros((T, N), dtype=np.float64)
    rev_n = max(1, int(reversal_boxes))
    for j in range(N):
        col_id = 0
        direction = 0  # +1 = X (rising), -1 = O (falling)
        extreme = np.nan
        col_hist: list[int] = []
        for t in range(T):
            if not valid[t, j] or not np.isfinite(box_size[t, j]) or box_size[t, j] <= 0:
                col_hist.append(col_id if col_id > 0 else 0)
                if len(col_hist) > window:
                    col_hist.pop(0)
                out[t, j] = float(len({c for c in col_hist if c > 0}))
                continue
            bx = float(box_size[t, j])
            h = float(high[t, j])
            l = float(low[t, j])
            if direction == 0:
                col_id = 1
                direction = 1
                extreme = h
            elif direction == 1:
                if h > extreme:
                    extreme = h
                elif extreme - l >= rev_n * bx:
                    col_id += 1
                    direction = -1
                    extreme = l
            else:
                if l < extreme:
                    extreme = l
                elif h - extreme >= rev_n * bx:
                    col_id += 1
                    direction = 1
                    extreme = h
            col_hist.append(col_id)
            if len(col_hist) > window:
                col_hist.pop(0)
            out[t, j] = float(len({c for c in col_hist if c > 0}))
    return out


def compute_indicators(panel: MarketPanel) -> dict[str, Any]:
    O, H, L, C, V = panel.open, panel.high, panel.low, panel.close, panel.vol
    valid = panel.valid
    T, N = C.shape
    C_v = np.where(valid, C, np.nan)
    H_v = np.where(valid, H, np.nan)
    L_v = np.where(valid, L, np.nan)
    V_v = np.where(valid, V, np.nan)
    prev_c = _shift1_dense(C_v)
    prev_h = _shift1_dense(H_v)
    prev_l = _shift1_dense(L_v)
    prev_v = _shift1_dense(V_v)
    c_lag10 = _lag_dense(C_v, 10)
    c_lag60 = _lag_dense(C_v, 60)

    with np.errstate(divide="ignore", invalid="ignore"):
        ret1 = np.where(valid & np.isfinite(prev_c) & (prev_c > 0), C_v / prev_c - 1.0, np.nan)
        ret10 = np.where(valid & np.isfinite(c_lag10) & (c_lag10 > 0), C_v / c_lag10 - 1.0, np.nan)
        ret60 = np.where(valid & np.isfinite(c_lag60) & (c_lag60 > 0), C_v / c_lag60 - 1.0, np.nan)
        log_ret = np.where(valid & np.isfinite(prev_c) & (prev_c > 0), np.log(C_v / prev_c), np.nan)

    rng = H - L
    body = np.abs(C - O)
    with np.errstate(divide="ignore", invalid="ignore"):
        close_pos = np.where(rng > 1e-9, (C - L) / rng, 0.5)
        body_ratio = np.where(rng > 1e-9, body / rng, 0.0)
        range_pct = np.where(valid & np.isfinite(prev_c) & (prev_c > 0), rng / prev_c, np.nan)

    tr = np.fmax(rng, np.fmax(np.abs(H - prev_c), np.abs(L - prev_c)))
    tr = np.where(valid, tr, np.nan)
    atr14 = _roll_mean_dense(tr, 14)
    atr20 = _roll_mean_dense(tr, 20)
    atr14_prev = _shift1_dense(atr14)
    atr20_prev = _shift1_dense(atr20)
    with np.errstate(divide="ignore", invalid="ignore"):
        atr_pct = np.where(C > 0, atr20 / C, np.nan)
        rr20 = np.where(atr20_prev > 1e-9, rng / atr20_prev, np.nan)

    ma5 = _roll_mean_dense(C_v, 5)
    ma10 = _roll_mean_dense(C_v, 10)
    ma20 = _roll_mean_dense(C_v, 20)
    ma60 = _roll_mean_dense(C_v, 60)
    ma200 = _roll_mean_dense(C_v, 200)

    # Volume ratios strictly EXCLUDE bar t in denominator (dense over active bars, FIX-10)
    vol_ma5_prev = _shift1_dense(_roll_mean_dense(V_v, 5))
    vol_ma20_prev = _shift1_dense(_roll_mean_dense(V_v, 20))
    vol_ma20 = _roll_mean_dense(V_v, 20)
    with np.errstate(divide="ignore", invalid="ignore"):
        vr5 = np.where(vol_ma5_prev > 0, V_v / vol_ma5_prev, np.nan)
        vr20 = np.where(vol_ma20_prev > 0, V_v / vol_ma20_prev, np.nan)

    # Structural ground volume (《中国实战》p.189: 20% of bull-market peak volume)
    peak_vol_500 = _shift1_dense(_roll_max_dense(V_v, 500, min_p=120))
    with np.errstate(divide="ignore", invalid="ignore"):
        vol_to_peak500 = np.where(peak_vol_500 > 0, V_v / peak_vol_500, np.nan)
    is_ground_vol = valid & np.isfinite(vol_to_peak500) & (vol_to_peak500 <= 0.20)
    ground_vol_10d = _roll_mean(is_ground_vol.astype(np.float64), 10, min_p=5) >= 0.4

    # Turnover ground check (optional complementary feature)
    to_valid = np.where(valid & (panel.turnover > 0), panel.turnover, np.nan)
    to_peak500 = _shift1_dense(_roll_max_dense(to_valid, 500, min_p=120))
    with np.errstate(divide="ignore", invalid="ignore"):
        to_to_peak = np.where(to_peak500 > 0, to_valid / to_peak500, np.nan)

    # Price/volume primitives (Meng + China Practice)
    is_3H = valid & (H > prev_h) & (L > prev_l) & (C > prev_c)
    is_3H_vol = is_3H & (V >= prev_v)
    is_3L = valid & (H < prev_h) & (L < prev_l) & (C < prev_c)
    is_3L_vol = is_3L & (V >= prev_v)
    is_OKR = valid & (H > prev_h) & (L < prev_l) & (C <= 0.5 * (H + L))
    is_VDB = valid & (C > O) & ((C - O) >= 1.5 * atr14_prev) & (vr20 >= 1.5) & (close_pos >= 0.70)
    is_VSB = valid & (C < O) & ((O - C) >= 1.5 * atr14_prev) & (vr20 >= 1.5) & (close_pos <= 0.30)
    is_fake_bear_real_bull = valid & (C < prev_c) & (C > O)

    # One-price limit-up / limit-down lock detection (relative tol for hfq float precision)
    with np.errstate(divide="ignore", invalid="ignore"):
        is_one_price = valid & ((rng / C) <= 1e-4) & ((body / C) <= 1e-4)
        open_ret = np.where(np.isfinite(prev_c) & (prev_c > 0), O / prev_c - 1.0, np.nan)
    is_one_word_up = is_one_price & (ret1 >= panel.limit_pct * 0.90)
    is_one_word_down = is_one_price & (ret1 <= -panel.limit_pct * 0.90)
    # Causal opening limit checks (zero dependence on day t H/L/C/amount, FIX-11)
    is_open_limit_up = valid & (open_ret >= panel.limit_pct * 0.98)
    is_open_limit_down = valid & (open_ret <= -panel.limit_pct * 0.98)
    is_close_limit_down = valid & (ret1 <= -panel.limit_pct * 0.98)

    # Dead corner (《新威》p.65: >=3 consecutive narrowing inside-ish bars)
    narrow_step = valid & (H < prev_h) & (L > prev_l)
    narrow_prev1 = _shift1_bool(narrow_step)
    narrow_prev2 = _shift1_bool(narrow_prev1)
    is_dead_corner = narrow_step & narrow_prev1 & narrow_prev2

    # Book-7 Bollinger Bands (13, 1.0 / 1.382 / 1.618)
    ma13 = _roll_mean_dense(C_v, 13)
    sd13 = _roll_std_dense(C_v, 13)
    bb_lb_10 = ma13 - 1.0 * sd13
    bb_lb_1382 = ma13 - 1.382 * sd13
    bb_ub_1382 = ma13 + 1.382 * sd13
    bb_lb_1618 = ma13 - 1.618 * sd13
    bb_ub_1618 = ma13 + 1.618 * sd13
    with np.errstate(divide="ignore", invalid="ignore"):
        bbw_13 = np.where(ma13 > 0, (bb_ub_1618 - bb_lb_1618) / ma13, np.nan)
    bbw_rank_120 = _rolling_pct_rank(bbw_13, w=120, min_p=40)

    # Choking volume (窒息量) -> doubling volume (>=2x) breakout (《日内秘密》p.90)
    is_choke = valid & (vr20 <= 0.55) & (rr20 <= 0.65)
    prev_choke_max = _shift1(_roll_max(is_choke.astype(np.float64), 5, min_p=1), fill=0.0)
    choke_recent_5 = prev_choke_max >= 1.0
    prev5_max_vol = _shift1_dense(_roll_max_dense(V_v, 5, min_p=3))
    prev5_min_vol = _shift1_dense(_roll_min_dense(V_v, 5, min_p=3))
    prev5_high = _shift1_dense(_roll_max_dense(H_v, 5, min_p=3))
    prev20_high = _shift1_dense(_roll_max_dense(H_v, 20))
    prev20_low = _shift1_dense(_roll_min_dense(L_v, 20))
    prev40_high = _shift1_dense(_roll_max_dense(H_v, 40))
    prev60_high = _shift1_dense(_roll_max_dense(H_v, 60))

    # 3-bar Doji reminder (bar t)
    is_doji = valid & (body_ratio <= 0.15) & (rng > 1e-9)

    # Realized vol & adaptive horizon N_eff (causal dense rolling median, FIX-10)
    rv20 = _roll_std_dense(log_ret, 20) * np.sqrt(252.0)
    rv_med250 = _roll_median_dense(rv20, 250, min_p=60)
    with np.errstate(divide="ignore", invalid="ignore"):
        vol_ratio_rv = np.where((rv20 > 1e-6) & np.isfinite(rv_med250), rv_med250 / rv20, 1.0)
    n_eff_20 = np.clip(np.round(20.0 * vol_ratio_rv), 5.0, 60.0)
    n_eff_15 = np.clip(np.round(15.0 * vol_ratio_rv), 5.0, 45.0)

    # Benchmark regime (sh000300)
    b_s = pd.Series(panel.b_close)
    b_ma20 = b_s.rolling(20, min_periods=20).mean().to_numpy()
    b_ma60 = b_s.rolling(60, min_periods=60).mean().to_numpy()
    b_ma200 = b_s.rolling(200, min_periods=200).mean().to_numpy()
    b_bull = np.isfinite(b_ma200) & (panel.b_close > b_ma200) & (b_ma60 > b_ma200)
    b_above_ma60 = np.isfinite(b_ma60) & (panel.b_close >= b_ma60)
    b_above_ma200 = np.isfinite(b_ma200) & (panel.b_close > b_ma200)
    b_ret5 = np.zeros(T, dtype=np.float64)
    if T > 5:
        b_ret5[5:] = panel.b_close[5:] / panel.b_close[:-5] - 1.0

    # Isolated pivots & box
    piv = _compute_isolated_pivots_and_boxes(H, L, C, valid)
    with np.errstate(divide="ignore", invalid="ignore"):
        box_width = np.where(piv["box_low"] > 0, (piv["box_high"] - piv["box_low"]) / piv["box_low"], np.nan)

    # Dynamic 4-line Position Sheet (uses point-in-time HS300 mask when available, FIX-08)
    hs_mask_for_breadth = panel.in_hs300_pit if getattr(panel, "in_hs300_pit", None) is not None else panel.mask_hs300
    pos_sheet = _compute_position_sheet_4line(C, ma10, ma60, ret10, ret60, valid, hs_mask_for_breadth)

    # Relative Strength: RS_Down & RS_Up over 60d vs sh000300
    b_ret_2d = panel.b_ret[:, None]
    excess = ret1 - b_ret_2d
    dn_day = (panel.b_ret < -0.005)[:, None] & np.isfinite(excess)
    up_day = (panel.b_ret > 0.005)[:, None] & np.isfinite(excess)
    ex_dn = np.where(dn_day, excess, 0.0)
    ex_up = np.where(up_day, excess, 0.0)
    cnt_dn60 = pd.DataFrame(dn_day.astype(np.float64)).rolling(60, min_periods=10).sum().to_numpy()
    cnt_up60 = pd.DataFrame(up_day.astype(np.float64)).rolling(60, min_periods=10).sum().to_numpy()
    sum_dn60 = pd.DataFrame(ex_dn).rolling(60, min_periods=10).sum().to_numpy()
    sum_up60 = pd.DataFrame(ex_up).rolling(60, min_periods=10).sum().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        rs_down_60 = np.where(cnt_dn60 >= 5, sum_dn60 / cnt_dn60, np.nan)
        rs_up_60 = np.where(cnt_up60 >= 5, sum_up60 / cnt_up60, np.nan)

    # Narrow-range huge-vol absorption/distribution flag (Book-4 Q3)
    with np.errstate(divide="ignore", invalid="ignore"):
        amp20 = np.where(prev20_low > 0, prev20_high / prev20_low - 1.0, np.nan)
    is_narrow_huge_vol = valid & (amp20 <= 0.18) & (vr20 >= 2.5) & (rr20 <= 0.85)

    # Up-vol vs down-vol order ratio (last 10 bars)
    up_v = np.where(valid & (ret1 > 0), V, 0.0)
    dn_v = np.where(valid & (ret1 < 0), V, 0.0)
    up_c = (valid & (ret1 > 0)).astype(np.float64)
    dn_c = (valid & (ret1 < 0)).astype(np.float64)
    sum_upv = pd.DataFrame(up_v).rolling(10, min_periods=5).sum().to_numpy()
    sum_dnv = pd.DataFrame(dn_v).rolling(10, min_periods=5).sum().to_numpy()
    cnt_u = pd.DataFrame(up_c).rolling(10, min_periods=5).sum().to_numpy()
    cnt_d = pd.DataFrame(dn_c).rolling(10, min_periods=5).sum().to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        avg_upv = np.where(cnt_u > 0, sum_upv / cnt_u, np.nan)
        avg_dnv = np.where(cnt_d > 0, sum_dnv / cnt_d, np.nan)
        vol_order_ratio = np.where(avg_dnv > 0, avg_upv / avg_dnv, np.nan)

    # Strictly causal 1-box and 3-box P&F X/O reversal-column horizontal target (《擒庄》ch10-13)
    box_1 = np.maximum(0.01, 0.35 * atr20)
    box_3 = 3.0 * box_1
    n_cols_1 = _compute_pf_columns(H, L, valid, box_1, reversal_boxes=1, window=40)
    n_cols_3 = _compute_pf_columns(H, L, valid, box_1, reversal_boxes=3, window=40)
    move_1 = n_cols_1 * box_1
    move_3 = n_cols_3 * box_3
    with np.errstate(divide="ignore", invalid="ignore"):
        pf_agree = (
            (n_cols_1 >= 3.0)
            & (n_cols_3 >= 1.0)
            & (np.abs(move_1 - move_3) / np.maximum(np.maximum(move_1, move_3), 1e-9) <= 0.30)
        )
    pf_target_move = np.where(pf_agree, np.minimum(move_1, move_3), 0.7 * np.minimum(move_1, move_3))

    # 60d range position & 20d avg range (volatility filter, dense over active bars)
    prev3_low = _roll_min_dense(L_v, 3)
    prev60_low = _shift1_dense(_roll_min_dense(L_v, 60))
    with np.errstate(divide="ignore", invalid="ignore"):
        pos_60 = np.where(prev60_high > prev60_low, (C - prev60_low) / (prev60_high - prev60_low), 0.5)
    avg_rng_pct20 = _roll_mean_dense(range_pct, 20)
    avg_rng5 = _shift1_dense(_roll_mean_dense(np.where(valid, rng, np.nan), 5))
    avg_rng20 = _shift1_dense(_roll_mean_dense(np.where(valid, rng, np.nan), 20))

    # First/Second-tier leader divergence proxy (HS300 top-20 turnover vs rest)
    return {
        "ret1": ret1, "ret10": ret10, "ret60": ret60, "log_ret": log_ret,
        "rng": rng, "body": body, "close_pos": close_pos, "body_ratio": body_ratio,
        "range_pct": range_pct, "avg_rng5": avg_rng5, "avg_rng20": avg_rng20,
        "avg_rng_pct20": avg_rng_pct20,
        "atr14": atr14, "atr20": atr20, "atr14_prev": atr14_prev, "atr20_prev": atr20_prev,
        "atr_pct": atr_pct, "rr20": rr20,
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60, "ma200": ma200,
        "vr5": vr5, "vr20": vr20, "vol_ma20": vol_ma20,
        "vol_to_peak500": vol_to_peak500, "to_to_peak": to_to_peak,
        "is_ground_vol": is_ground_vol, "ground_vol_10d": ground_vol_10d,
        "is_3H": is_3H, "is_3H_vol": is_3H_vol, "is_3L": is_3L, "is_3L_vol": is_3L_vol,
        "is_OKR": is_OKR, "is_VDB": is_VDB, "is_VSB": is_VSB,
        "is_fake_bear_real_bull": is_fake_bear_real_bull,
        "is_one_word_up": is_one_word_up, "is_one_word_down": is_one_word_down,
        "is_open_limit_up": is_open_limit_up, "is_open_limit_down": is_open_limit_down,
        "is_close_limit_down": is_close_limit_down,
        "is_dead_corner": is_dead_corner,
        "bb_lb_10": bb_lb_10, "bb_lb_1382": bb_lb_1382, "bb_ub_1382": bb_ub_1382,
        "bb_lb_1618": bb_lb_1618, "bb_ub_1618": bb_ub_1618,
        "bbw_13": bbw_13, "bbw_rank_120": bbw_rank_120,
        "is_choke": is_choke, "choke_recent_5": choke_recent_5,
        "prev5_max_vol": prev5_max_vol, "prev5_min_vol": prev5_min_vol,
        "prev5_high": prev5_high,
        "prev3_low": prev3_low, "prev20_high": prev20_high, "prev20_low": prev20_low,
        "prev40_high": prev40_high, "prev60_high": prev60_high, "prev60_low": prev60_low,
        "pos_60": pos_60, "is_doji": is_doji,
        "rv20": rv20, "rv_med250": rv_med250, "n_eff_20": n_eff_20, "n_eff_15": n_eff_15,
        "b_ma20": b_ma20, "b_ma60": b_ma60, "b_ma200": b_ma200,
        "b_bull": b_bull, "b_above_ma60": b_above_ma60, "b_above_ma200": b_above_ma200,
        "b_ret5": b_ret5,
        **piv,
        "box_width": box_width,
        **pos_sheet,
        "rs_down_60": rs_down_60, "rs_up_60": rs_up_60,
        "is_narrow_huge_vol": is_narrow_huge_vol,
        "vol_order_ratio": vol_order_ratio,
        "pf_target_move": pf_target_move,
    }

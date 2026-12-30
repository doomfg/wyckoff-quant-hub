#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aligned 2D NumPy loader for clean hfq HS300 + Pool45 dataset."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "research" / "data_hs300"
UNI_HS300_PATH = REPO_ROOT / "config" / "universe_hs300.json"
UNI_45_PATH = REPO_ROOT / "config" / "universe_45.json"
# Excluded per research/hs300_data_audit.json: 5 extreme adjustment anomalies inflating CAGR +0.74%/yr
EXCLUDED_DIRTY_CODES = frozenset({"sh601377"})


@dataclass
class MarketPanel:
    dates: np.ndarray              # shape (T,) str 'YYYY-MM-DD'
    codes: list[str]               # len N
    meta: list[dict[str, Any]]     # len N
    open: np.ndarray               # (T, N) hfq
    high: np.ndarray               # (T, N) hfq
    low: np.ndarray                # (T, N) hfq
    close: np.ndarray              # (T, N) hfq
    vol: np.ndarray                # (T, N) shares
    turnover: np.ndarray           # (T, N) fraction (0..1)
    amount: np.ndarray             # (T, N) RMB
    raw_price: np.ndarray          # (T, N) approx unadjusted VWAP for lot sizing
    open_raw: np.ndarray           # (T, N) causal unadjusted open price (FIX-11)
    valid: np.ndarray              # (T, N) bool
    limit_pct: np.ndarray          # (T, N) float (date-aware: ChiNext 10% pre-2020-08-24)
    min_lot: np.ndarray            # (N,) int (200 STAR, 100 others)
    mask_hs300: np.ndarray         # (N,) bool
    mask_pool45: np.ndarray        # (N,) bool
    mask_hs300_excl45: np.ndarray  # (N,) bool
    b_open: np.ndarray             # (T,) sh000300
    b_high: np.ndarray             # (T,)
    b_low: np.ndarray              # (T,)
    b_close: np.ndarray            # (T,)
    b_vol: np.ndarray              # (T,)
    b_ret: np.ndarray              # (T,)
    ew_hs300_ret: np.ndarray       # (T,) equal-weight daily return (300)
    ew_excl45_ret: np.ndarray      # (T,) equal-weight daily return (291)
    ew_pool45_ret: np.ndarray      # (T,) equal-weight daily return (45)
    in_hs300_pit: np.ndarray | None = None  # (T, N) bool point-in-time HS300 mask (FIX-08)
    pit_mode: bool = False                  # True when loaded from hs300_pit_membership.csv


def load_pit_membership(
    dates: np.ndarray,
    codes: list[str],
    pit_path: Path | None = None,
) -> tuple[np.ndarray | None, bool]:
    """Load point-in-time HS300 membership intervals (code,in_date,out_date) if available."""
    path = pit_path if pit_path is not None else (DATA_DIR / "hs300_pit_membership.csv")
    if not path.exists():
        return None, False
    df = pd.read_csv(path)
    if df.empty or "code" not in df.columns or "in_date" not in df.columns:
        return None, False
    T = len(dates)
    N = len(codes)
    code_to_j = {c: j for j, c in enumerate(codes)}
    mat = np.zeros((T, N), dtype=bool)
    for row in df.itertuples(index=False):
        code = str(getattr(row, "code", "")).strip()
        j = code_to_j.get(code)
        if j is None:
            continue
        in_d = str(getattr(row, "in_date", "") or "").strip()[:10]
        raw_out = getattr(row, "out_date", None)
        out_d = "" if (raw_out is None or (isinstance(raw_out, float) and np.isnan(raw_out))) else str(raw_out).strip()[:10]
        if not in_d:
            continue
        m = dates >= in_d
        if out_d and out_d.lower() != "nan":
            m &= dates <= out_d
        mat[:, j] |= m
    return mat, True


def compute_ew_ret(close: np.ndarray, valid: np.ndarray, col_mask: np.ndarray) -> np.ndarray:
    """Compute equal-weight daily return across 1D (N,) or 2D (T, N) mask, carrying forward suspensions."""
    T, N = close.shape
    if T == 0 or N == 0:
        return np.zeros(T, dtype=np.float64)
    if col_mask.ndim == 2:
        m2 = col_mask.astype(bool)
        if not np.any(m2):
            return np.zeros(T, dtype=np.float64)
        c_sub = np.where(valid & (close > 0), close, np.nan)
        c_ff = pd.DataFrame(c_sub).ffill().to_numpy(dtype=np.float64)
        prev_c = np.vstack([np.full((1, N), np.nan), c_ff[:-1]])
        with np.errstate(divide="ignore", invalid="ignore"):
            stk_r = np.where(m2 & valid & np.isfinite(prev_c) & (prev_c > 0), c_ff / prev_c - 1.0, np.nan)
            r = np.nanmean(stk_r, axis=1)
        return np.where(np.isfinite(r), r, 0.0)
    if not np.any(col_mask):
        return np.zeros(T, dtype=np.float64)
    c_sub = np.where(valid[:, col_mask] & (close[:, col_mask] > 0), close[:, col_mask], np.nan)
    c_ff = pd.DataFrame(c_sub).ffill().to_numpy(dtype=np.float64)
    prev_c = np.vstack([np.full((1, c_ff.shape[1]), np.nan), c_ff[:-1]])
    v_sub = valid[:, col_mask]
    with np.errstate(divide="ignore", invalid="ignore"):
        stk_r = np.where(v_sub & np.isfinite(prev_c) & (prev_c > 0), c_ff / prev_c - 1.0, np.nan)
        r = np.nanmean(stk_r, axis=1)
    return np.where(np.isfinite(r), r, 0.0)


def load_panel(start_date: str = "2015-01-01", end_date: str | None = None, exclude_dirty: bool = True) -> MarketPanel:
    with open(UNI_HS300_PATH, encoding="utf-8") as fp:
        hs300 = json.load(fp)["stocks"]
    with open(UNI_45_PATH, encoding="utf-8") as fp:
        pool45 = json.load(fp)["stocks"]

    hs_set = {s["code"] for s in hs300}
    p45_set = {s["code"] for s in pool45}
    meta_by_code: dict[str, dict[str, Any]] = {}
    for s in hs300:
        meta_by_code[s["code"]] = dict(s)
    for s in pool45:
        if s["code"] not in meta_by_code:
            meta_by_code[s["code"]] = dict(s)
    if exclude_dirty:
        for dc in EXCLUDED_DIRTY_CODES:
            meta_by_code.pop(dc, None)
    codes = sorted(meta_by_code.keys())

    # Benchmark calendar
    bdf = pd.read_csv(DATA_DIR / "sh000300.csv")
    bdf["date"] = bdf["date"].astype(str).str[:10]
    bdf = bdf[bdf["date"] >= start_date]
    if end_date is not None:
        bdf = bdf[bdf["date"] <= end_date]
    bdf = bdf.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    dates = bdf["date"].to_numpy(dtype=str)
    T = len(dates)
    N = len(codes)
    d_index = pd.Index(dates)

    open_m = np.full((T, N), np.nan, dtype=np.float64)
    high_m = np.full((T, N), np.nan, dtype=np.float64)
    low_m = np.full((T, N), np.nan, dtype=np.float64)
    close_m = np.full((T, N), np.nan, dtype=np.float64)
    vol_m = np.full((T, N), np.nan, dtype=np.float64)
    to_m = np.full((T, N), np.nan, dtype=np.float64)
    amt_m = np.full((T, N), np.nan, dtype=np.float64)

    for j, code in enumerate(codes):
        p = DATA_DIR / f"{code}.csv"
        if not p.exists():
            continue
        df = pd.read_csv(p)
        df["date"] = df["date"].astype(str).str[:10]
        df = df.drop_duplicates("date").set_index("date").reindex(d_index)
        open_m[:, j] = df["open"].to_numpy(dtype=np.float64)
        high_m[:, j] = df["high"].to_numpy(dtype=np.float64)
        low_m[:, j] = df["low"].to_numpy(dtype=np.float64)
        close_m[:, j] = df["close"].to_numpy(dtype=np.float64)
        vol_m[:, j] = df["vol"].to_numpy(dtype=np.float64)
        if "turnover" in df.columns:
            to_m[:, j] = df["turnover"].to_numpy(dtype=np.float64)
        if "amount" in df.columns:
            amt_m[:, j] = df["amount"].to_numpy(dtype=np.float64)

    valid = (
        np.isfinite(close_m) & (close_m > 0)
        & np.isfinite(open_m) & (open_m > 0)
        & np.isfinite(high_m) & np.isfinite(low_m)
        & (high_m >= low_m) & (low_m > 0)
        & np.isfinite(vol_m) & (vol_m > 0)
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        vwap = np.where((amt_m > 0) & (vol_m > 0), amt_m / vol_m, close_m)
    raw_price = np.where(np.isfinite(vwap) & (vwap > 0), vwap, close_m)

    # Strictly causal unadjusted open proxy (uses only day t open & day t-1 raw_price/close)
    open_raw = np.copy(open_m)
    if T > 1:
        prev_raw = raw_price[:-1]
        prev_c = close_m[:-1]
        with np.errstate(divide="ignore", invalid="ignore"):
            est_o = np.where(
                np.isfinite(prev_raw) & (prev_raw > 0) & np.isfinite(prev_c) & (prev_c > 0) & np.isfinite(open_m[1:]) & (open_m[1:] > 0),
                prev_raw * (open_m[1:] / prev_c),
                open_m[1:],
            )
        open_raw[1:] = np.where(np.isfinite(est_o) & (est_o > 0), est_o, open_m[1:])

    # Date-aware limit_pct (with ST ±5% detection)
    lim = np.full((T, N), 0.10, dtype=np.float64)
    chinext_reform = dates >= "2020-08-24"
    for j, code in enumerate(codes):
        if "ST" in str(meta_by_code[code].get("name", "")).upper():
            lim[:, j] = 0.05
        elif code.startswith("bj"):
            lim[:, j] = 0.30
        elif code.startswith("sh688"):
            lim[:, j] = 0.20
        elif code.startswith(("sz300", "sz301", "sz302")):
            lim[:, j] = np.where(chinext_reform, 0.20, 0.10)

    min_lot = np.array([200 if c.startswith("sh688") else 100 for c in codes], dtype=np.int64)
    mask_hs300 = np.array([c in hs_set for c in codes], dtype=bool)
    mask_pool45 = np.array([c in p45_set for c in codes], dtype=bool)
    mask_hs300_excl45 = mask_hs300 & (~mask_pool45)

    meta = []
    for c in codes:
        m = dict(meta_by_code[c])
        m["in_hs300"] = c in hs_set
        m["in_pool45"] = c in p45_set
        meta.append(m)

    b_open = bdf["open"].to_numpy(dtype=np.float64)
    b_high = bdf["high"].to_numpy(dtype=np.float64)
    b_low = bdf["low"].to_numpy(dtype=np.float64)
    b_close = bdf["close"].to_numpy(dtype=np.float64)
    b_vol = bdf["vol"].to_numpy(dtype=np.float64)
    b_ret = np.zeros(T, dtype=np.float64)
    b_ret[1:] = b_close[1:] / b_close[:-1] - 1.0

    # Daily equal-weight close-to-close returns (uses point-in-time HS300 mask when available, FIX-08)
    def ew_ret(col_mask: np.ndarray) -> np.ndarray:
        return compute_ew_ret(close_m, valid, col_mask)

    pit_mat, pit_mode = load_pit_membership(dates, codes)
    if pit_mode and pit_mat is not None:
        in_hs300_pit = pit_mat
        ew_hs = ew_ret(in_hs300_pit)
        ew_ex = ew_ret(in_hs300_pit & (~mask_pool45[None, :]))
    else:
        in_hs300_pit = np.broadcast_to(mask_hs300[None, :], (T, N)).copy()
        ew_hs = ew_ret(mask_hs300)
        ew_ex = ew_ret(mask_hs300_excl45)

    return MarketPanel(
        dates=dates,
        codes=codes,
        meta=meta,
        open=open_m,
        high=high_m,
        low=low_m,
        close=close_m,
        vol=vol_m,
        turnover=to_m,
        amount=amt_m,
        raw_price=raw_price,
        open_raw=open_raw,
        valid=valid,
        limit_pct=lim,
        min_lot=min_lot,
        mask_hs300=mask_hs300,
        mask_pool45=mask_pool45,
        mask_hs300_excl45=mask_hs300_excl45,
        b_open=b_open,
        b_high=b_high,
        b_low=b_low,
        b_close=b_close,
        b_vol=b_vol,
        b_ret=b_ret,
        ew_hs300_ret=ew_hs,
        ew_excl45_ret=ew_ex,
        ew_pool45_ret=ew_ret(mask_pool45),
        in_hs300_pit=in_hs300_pit,
        pit_mode=pit_mode,
    )

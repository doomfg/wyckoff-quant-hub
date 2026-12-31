#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Signal-level evaluator & realistic A-share portfolio backtester for Wyckoff v6."""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

import numpy as np

from research.wyckoff_v6.data_loader import MarketPanel

INIT_CASH = 1_000_000.0
COMM_RATE = 0.0003
MIN_COMM = 5.0
STAMP_DUTY = 0.0005  # sell side only


def _transfer_rate(trade_date: str | None) -> float:
    return 0.00002 if (trade_date and trade_date < "2022-04-29") else 0.00001


def _stamp_rate(trade_date: str | None) -> float:
    return 0.001 if (trade_date and trade_date < "2023-08-28") else STAMP_DUTY


def calc_buy_fee(gross: float, trade_date: str | None = None) -> float:
    return max(MIN_COMM, gross * COMM_RATE) + gross * _transfer_rate(trade_date)


def calc_sell_fee(gross: float, trade_date: str | None = None) -> float:
    return max(MIN_COMM, gross * COMM_RATE) + gross * _stamp_rate(trade_date) + gross * _transfer_rate(trade_date)


def deflated_sharpe_ratio(
    daily_rets: np.ndarray,
    n_trials: int = 1,
    ann_factor: float = 243.0,
) -> dict[str, float]:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (stdlib-only, FIX-09)."""
    r = np.asarray(daily_rets, dtype=np.float64)
    r = r[np.isfinite(r)]
    n_obs = int(r.size)
    n_tr = max(1, int(n_trials))
    if n_obs < 5:
        return {
            "sr_ann": 0.0,
            "sr0_ann": 0.0,
            "skew": 0.0,
            "excess_kurt": 0.0,
            "dsr_prob": 0.0,
            "n_obs": float(n_obs),
            "n_trials": float(n_tr),
        }
    mu = float(np.mean(r))
    sd = float(np.std(r, ddof=1))
    if sd <= 1e-12:
        return {
            "sr_ann": 0.0,
            "sr0_ann": 0.0,
            "skew": 0.0,
            "excess_kurt": 0.0,
            "dsr_prob": 0.0,
            "n_obs": float(n_obs),
            "n_trials": float(n_tr),
        }
    z_r = (r - mu) / sd
    skew = float(np.mean(z_r ** 3))
    excess_kurt = float(np.mean(z_r ** 4) - 3.0)
    sr_obs = mu / sd
    sr_ann = sr_obs * math.sqrt(ann_factor)

    norm = NormalDist()
    if n_tr <= 1:
        sr0 = 0.0
    else:
        emc = 0.5772156649015329
        sr_std = 1.0 / math.sqrt(max(n_obs - 1, 1))
        p1 = min(1.0 - 1e-12, 1.0 - 1.0 / n_tr)
        p2 = min(1.0 - 1e-12, 1.0 - 1.0 / (n_tr * math.e))
        sr0 = sr_std * ((1.0 - emc) * norm.inv_cdf(p1) + emc * norm.inv_cdf(p2))
    sr0_ann = sr0 * math.sqrt(ann_factor)

    denom_sq = 1.0 - skew * sr_obs + ((excess_kurt + 2.0) / 4.0) * (sr_obs ** 2)
    z_stat = (sr_obs - sr0) * math.sqrt(max(n_obs - 1, 1)) / math.sqrt(max(denom_sq, 1e-6))
    dsr_prob = float(max(0.0, min(1.0, norm.cdf(z_stat))))
    return {
        "sr_ann": round(sr_ann, 4),
        "sr0_ann": round(sr0_ann, 4),
        "skew": round(skew, 4),
        "excess_kurt": round(excess_kurt, 4),
        "dsr_prob": round(dsr_prob, 4),
        "n_obs": float(n_obs),
        "n_trials": float(n_tr),
    }


def summarize_trades(rets: np.ndarray) -> dict[str, Any]:
    if len(rets) == 0:
        return {"n": 0, "wr": 0.0, "flat_n": 0, "mean": 0.0, "median": 0.0, "pf": 0.0}
    wins = rets[rets > 0]
    losses = rets[rets <= 0]
    flat_n = int((np.abs(rets) < 0.0025).sum())
    pf = float(wins.sum() / abs(losses.sum())) if losses.size > 0 and abs(losses.sum()) > 1e-12 else (99.0 if wins.size > 0 else 0.0)
    return {
        "n": int(len(rets)),
        "wr": round(float((rets > 0).mean() * 100.0), 1),
        "flat_n": flat_n,
        "mean": round(float(rets.mean() * 100.0), 2),
        "median": round(float(np.median(rets) * 100.0), 2),
        "pf": round(pf, 2),
    }


def eval_signal_returns(
    panel: MarketPanel,
    ind: dict[str, Any],
    signal_mask: np.ndarray,
    col_mask: np.ndarray,
    horizons: tuple[int, ...] = (5, 10, 20, 40),
    fee_rt: float = 0.0013,
    adaptive_h: np.ndarray | None = None,
) -> dict[str, Any]:
    """Vectorized signal-level forward return study (t+1 open entry, skip limit-up lock)."""
    T, N = panel.close.shape
    O = panel.open
    C = panel.close
    valid = panel.valid
    lock_up = ind["is_one_word_up"]
    lock_dn = ind["is_one_word_down"]
    dates = panel.dates

    # Only bars where signal_mask[t,j] and col_mask[j] and t+1 exists & tradable
    ts, js = np.where(signal_mask[:, col_mask])
    col_idx = np.where(col_mask)[0]
    js = col_idx[js]

    keep = ts + 1 < T
    ts, js = ts[keep], js[keep]
    # Filter tradable entry at t+1 using causal opening limit check (FIX-11)
    open_lock_up = ind.get("is_open_limit_up", lock_up)
    ent_ok = valid[ts + 1, js] & (~open_lock_up[ts + 1, js]) & (O[ts + 1, js] > 0)
    ts, js = ts[ent_ok], js[ent_ok]
    if len(ts) == 0:
        return {f"r{h}": {"ALL": summarize_trades(np.array([])), "15_22": summarize_trades(np.array([])), "23_26": summarize_trades(np.array([]))} for h in horizons}

    entry_px = O[ts + 1, js]
    d_sig = dates[ts]
    m_15_22 = (d_sig >= "2015-01-01") & (d_sig <= "2022-12-31")
    m_23_26 = d_sig >= "2023-01-01"

    def _exit_ret(h_arr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        ex_t = np.minimum(T - 1, ts + 1 + h_arr)
        # Defer if locked limit-down or suspended (up to 10 days)
        for _ in range(10):
            bad = (~valid[ex_t, js]) | lock_dn[ex_t, js]
            if not bad.any():
                break
            ex_t = np.where(bad & (ex_t < T - 1), ex_t + 1, ex_t)
        ok_exit = valid[ex_t, js] & (ex_t < T) & (ts + 1 + h_arr < T)
        r = C[ex_t, js] / entry_px - 1.0 - fee_rt
        return r, ok_exit

    out: dict[str, Any] = {}
    for h in horizons:
        r, ok = _exit_ret(np.full(len(ts), h, dtype=np.int64))
        out[f"r{h}"] = {
            "ALL": summarize_trades(r[ok]),
            "15_22": summarize_trades(r[ok & m_15_22]),
            "23_26": summarize_trades(r[ok & m_23_26]),
        }
    if adaptive_h is not None:
        ah = np.nan_to_num(adaptive_h[ts, js], nan=20.0).astype(np.int64)
        ah = np.clip(ah, 5, 60)
        r, ok = _exit_ret(ah)
        out["r_adapt"] = {
            "ALL": summarize_trades(r[ok]),
            "15_22": summarize_trades(r[ok & m_15_22]),
            "23_26": summarize_trades(r[ok & m_23_26]),
            "mean_h": round(float(ah[ok].mean()), 1) if ok.any() else 0.0,
        }
    return out


def random_baseline(
    panel: MarketPanel,
    ind: dict[str, Any],
    col_mask: np.ndarray,
    sample_n: int = 8000,
    seed: int = 42,
) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    valid_cols = np.where(col_mask)[0]
    T = len(panel.dates)
    mask = np.zeros((T, len(panel.codes)), dtype=bool)
    ts = rng.integers(60, T - 45, size=sample_n * 2)
    js = rng.choice(valid_cols, size=sample_n * 2)
    picked = 0
    for t, j in zip(ts, js):
        if panel.valid[t, j] and not ind["is_one_word_up"][t, j]:
            mask[t, j] = True
            picked += 1
            if picked >= sample_n:
                break
    return eval_signal_returns(panel, ind, mask, col_mask, horizons=(5, 10, 20, 40))


@dataclass
class Position:
    j: int
    entry_t: int
    entry_hfq: float
    entry_raw: float
    shares: int
    cost_cash: float          # notional + buy fee
    buy_fee: float
    init_stop_hfq: float
    stop_hfq: float
    risk_1r_hfq: float
    hold_limit: int
    entry_b_close: float
    protected_1r: bool = False
    halved: bool = False
    is_breakout: bool = False
    highest_hfq: float = 0.0
    pending_exit: str | None = None
    pending_half: bool = False
    realized_pnl_part: float = 0.0
    fee_part: float = 0.0
    last_valid_hfq: float = 0.0
    init_cost_cash: float = 0.0
    intraday_entry: bool = False
    # V62-EXIT-01 orthogonal profit-exit state (defaults keep legacy behaviour untouched)
    pending_profit_half: bool = False
    profit_halved: bool = False
    profit_event: dict[str, Any] | None = None


def profit_half_sell_shares(shares: int, min_lot: int) -> int:
    """V62-EXIT-01 Exp D: half-sell shares with min-lot / odd-lot protection (0 = skip)."""
    lot = int(min_lot)
    shares = int(shares)
    if lot <= 0 or shares <= 0:
        return 0
    sell_sh = (shares // 2 // lot) * lot
    if sell_sh < lot or (shares - sell_sh) < lot:
        return 0
    return sell_sh


def _compute_metrics(
    nav: np.ndarray,
    dates: np.ndarray,
    b_close: np.ndarray,
    ew_ret: np.ndarray,
    closed_pnls: list[float],
    closed_rets: list[float],
    hold_days: list[int],
    total_fees: float,
    exposures: np.ndarray,
    start_idx: int,
    end_idx: int,
    base_nav: float | None = None,
    base_b_close: float | None = None,
) -> dict[str, Any]:
    from datetime import date as _date

    nv = nav[start_idx : end_idx + 1]
    dt = dates[start_idx : end_idx + 1]
    bc = b_close[start_idx : end_idx + 1]
    ew = ew_ret[start_idx : end_idx + 1]
    exp_s = exposures[start_idx : end_idx + 1]
    nv0 = float(base_nav) if (base_nav is not None and base_nav > 0) else float(nv[0])
    bc0 = float(base_b_close) if (base_b_close is not None and base_b_close > 0) else float(bc[0])
    if len(nv) < 2 or nv0 <= 0:
        return {}

    cal_days = (_date.fromisoformat(str(dt[-1])) - _date.fromisoformat(str(dt[0]))).days
    n_years = max(cal_days / 365.25, 1e-6) if cal_days > 0 else max(len(nv) / 243.0, 1e-6)
    tot = float(nv[-1] / nv0 - 1.0)
    cagr = float((nv[-1] / nv0) ** (1.0 / n_years) - 1.0)

    b_tot = float(bc[-1] / bc0 - 1.0)
    b_cagr = float((bc[-1] / bc0) ** (1.0 / n_years) - 1.0)

    ew_steps = ew if base_nav is not None else np.where(np.arange(len(ew)) == 0, 0.0, ew)
    ew_nav = np.cumprod(1.0 + ew_steps)
    ew_tot = float(ew_nav[-1] - 1.0)
    ew_cagr = float(ew_nav[-1] ** (1.0 / n_years) - 1.0)

    nv_curve = np.concatenate([[nv0], nv]) if base_nav is not None else nv
    peaks = np.maximum.accumulate(nv_curve)
    dd = nv_curve / peaks - 1.0
    max_dd = float(dd.min())

    d_ret = nv_curve[1:] / nv_curve[:-1] - 1.0
    td_per_year = max(200.0, min(260.0, len(d_ret) / n_years))
    sharpe = float((d_ret.mean() / d_ret.std(ddof=1)) * np.sqrt(td_per_year)) if d_ret.std(ddof=1) > 1e-12 else 0.0
    calmar = float(cagr / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0

    # Annual returns
    ann: dict[str, float] = {}
    years = sorted({d[:4] for d in dt})
    for y in years:
        ym = np.array([d.startswith(y) for d in dt])
        idx = np.where(ym)[0]
        if len(idx) >= 2:
            i0 = max(0, idx[0] - 1)
            ann[y] = round(float((nv[idx[-1]] / nv[i0] - 1.0) * 100.0), 2)

    rets_arr = np.array(closed_rets, dtype=np.float64)
    st = summarize_trades(rets_arr)
    return {
        "start": str(dt[0]),
        "end": str(dt[-1]),
        "total_ret_pct": round(tot * 100.0, 2),
        "cagr_pct": round(cagr * 100.0, 2),
        "hs300_cagr_pct": round(b_cagr * 100.0, 2),
        "excess_hs300_pct": round((cagr - b_cagr) * 100.0, 2),
        "ew_cagr_pct": round(ew_cagr * 100.0, 2),
        "excess_ew_pct": round((cagr - ew_cagr) * 100.0, 2),
        "max_dd_pct": round(max_dd * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "trades": st["n"],
        "wr_pct": st["wr"],
        "avg_trade_pct": st["mean"],
        "pf": st["pf"],
        "avg_hold_d": round(float(np.mean(hold_days)), 1) if hold_days else 0.0,
        "exposure_pct": round(float(exp_s.mean() * 100.0), 1),
        "total_fees_rmb": round(float(total_fees), 0),
        "annual_pct": ann,
        "final_nav": round(float(nv[-1]), 0),
    }


def simulate_portfolio(
    panel: MarketPanel,
    ind: dict[str, Any],
    sig: dict[str, Any],
    signal_mask: np.ndarray,
    col_mask: np.ndarray,
    *,
    start_date: str = "2015-01-01",
    end_date: str | None = None,
    max_pos: int = 5,
    hold_mode: str = "fixed_20",       # fixed_5, fixed_10, fixed_20, fixed_40, adaptive
    exit_mode: str = "fixed_1r",       # fixed_1r, wyckoff_struct, wyckoff_half2r
    slippage_bps: float = 0.0,
    use_loss_scaling: bool = False,
    score_matrix: np.ndarray | None = None,
    is_breakout_mask: np.ndarray | None = None,
    stop_override: np.ndarray | None = None,
    dual_sleeve: bool = False,
    sleeve_short_mask: np.ndarray | None = None,
    regime_scale_below_ma60: float = 1.0,
    breakeven_buf: float = 1.004,
    fixed_1r_half2r: bool = False,
    hold_days_int: int | None = None,
    adaptive_base: float | None = None,
    entry_mode: str = "moo",           # "moo" or "limit_1005" (FIX-10)
    stop_slippage_bps: float | None = None,  # None = same as slippage_bps (legacy V6_PROD_EXACT bit-identical)
    # V62-EXIT-01: orthogonal profit-only distribution exits (all default OFF)
    enable_climax_exit: bool = False,
    enable_rhs_dist_exit: bool = False,
    profit_exit_r_gate: float = 1.5,
    climax_r_gate: float | None = None,
    rhs_r_gate: float | None = None,
    climax_atr_mult: float = 2.5,
    climax_vr_mult: float = 2.5,
    climax_cp_max: float = 0.35,
    rhs_pos_th: float = 0.70,
    profit_exit_half: bool = False,
    record_slot_competition: bool = False,
) -> dict[str, Any]:
    """Realistic A-share portfolio simulator (T+1, limit locks, lot sizing, exact fees)."""
    dates = panel.dates
    T, N = panel.close.shape
    start_idx = int(np.searchsorted(dates, start_date))
    end_idx = int(np.searchsorted(dates, end_date, side="right") - 1) if end_date else (T - 1)
    start_idx = max(1, min(start_idx, T - 2))
    end_idx = max(start_idx + 1, min(end_idx, T - 1))

    O, H, L, C = panel.open, panel.high, panel.low, panel.close
    raw_px = panel.raw_price
    open_raw = getattr(panel, "open_raw", raw_px)
    valid = panel.valid
    lock_up = ind["is_one_word_up"]
    lock_dn = ind["is_one_word_down"]
    open_lock_up = ind.get("is_open_limit_up", lock_up)
    open_lock_dn = ind.get("is_open_limit_down", lock_dn)
    close_lock_dn = ind.get("is_close_limit_down", lock_dn)
    atr20 = ind["atr20"]
    atr20_prev = ind["atr20_prev"]
    prev3_low = ind["prev3_low"]
    vr20 = ind["vr20"]
    cp = ind["close_pos"]
    rng = ind["rng"]
    is_VSB = ind["is_VSB"]
    is_3L_vol = ind["is_3L_vol"]
    dist_veto = sig["dist_veto"]
    pos_60 = ind["pos_60"]
    n_eff_20 = ind["n_eff_20"]
    bb_lb_1618 = ind["bb_lb_1618"]
    b_close = panel.b_close
    col_mask_2d = (
        col_mask.astype(bool)
        if col_mask.ndim == 2
        else np.broadcast_to(col_mask.astype(bool)[None, :], (T, N))
    )
    pit_mat = getattr(panel, "in_hs300_pit", None)
    if col_mask.ndim == 1 and np.array_equal(col_mask, panel.mask_hs300_excl45):
        ew_ret = panel.ew_excl45_ret
    elif col_mask.ndim == 1 and np.array_equal(col_mask, panel.mask_pool45):
        ew_ret = panel.ew_pool45_ret
    elif col_mask.ndim == 1 and np.array_equal(col_mask, panel.mask_hs300):
        ew_ret = panel.ew_hs300_ret
    elif col_mask.ndim == 2 and pit_mat is not None and np.array_equal(col_mask, pit_mat):
        ew_ret = panel.ew_hs300_ret
    elif col_mask.ndim == 2 and pit_mat is not None and np.array_equal(col_mask, pit_mat & (~panel.mask_pool45[None, :])):
        ew_ret = panel.ew_excl45_ret
    else:
        from research.wyckoff_v6.data_loader import compute_ew_ret
        ew_ret = compute_ew_ret(panel.close, panel.valid, col_mask)

    slip = slippage_bps / 10000.0
    stop_slip = slip if stop_slippage_bps is None else float(stop_slippage_bps) / 10000.0
    b_above_ma60 = ind["b_above_ma60"]
    rv20 = ind["rv20"]
    rv_med250 = ind["rv_med250"]
    if score_matrix is None:
        score_matrix = np.nan_to_num(vr20, nan=0.0) + 0.5 * np.nan_to_num(ind["rs_down_60"], nan=0.0) * 100.0

    cash = INIT_CASH
    positions: dict[int, Position] = {}
    nav = np.full(T, INIT_CASH, dtype=np.float64)
    exposures = np.zeros(T, dtype=np.float64)
    closed_pnls: list[float] = []
    closed_rets: list[float] = []
    hold_days_list: list[int] = []
    trade_dates: list[str] = []
    trade_codes: list[str] = []
    fees_by_t = np.zeros(T, dtype=np.float64)
    total_fees = 0.0
    trade_records: list[dict[str, Any]] = []
    profit_exit_events: list[dict[str, Any]] = []
    slot_competition: list[dict[str, Any]] = []
    climax_gate = float(profit_exit_r_gate if climax_r_gate is None else climax_r_gate)
    rhs_gate = float(profit_exit_r_gate if rhs_r_gate is None else rhs_r_gate)

    consec_losses = 0
    pause_until = -1

    # Queue from t-1 close to execute at t open
    queued_entries: list[tuple[int, float, float, int, bool]] = []  # (j, stop_hfq, score, hold_lim, is_short_sleeve)

    def _close_pos(pos: Position, t: int, exit_hfq: float, reason: str) -> None:
        nonlocal cash, total_fees, consec_losses, pause_until
        ratio = exit_hfq / pos.entry_hfq
        gross = pos.shares * pos.entry_raw * ratio
        fee = calc_sell_fee(gross, str(dates[t]))
        cash += gross - fee
        total_fees += fee
        fees_by_t[t] += fee
        pnl = (gross - fee) - pos.cost_cash + pos.realized_pnl_part
        # total return on immutable initial deployed capital (FIX-40: exact on odd-lot half-sell)
        init_cap = pos.init_cost_cash if pos.init_cost_cash > 0 else pos.cost_cash
        tot_ret = pnl / max(init_cap, 1e-9)
        closed_pnls.append(pnl)
        closed_rets.append(tot_ret)
        hold_days_list.append(t - pos.entry_t)
        trade_dates.append(str(dates[t]))
        trade_codes.append(panel.codes[pos.j])
        trade_records.append({
            "code": panel.codes[pos.j],
            "entry_t": int(pos.entry_t),
            "exit_t": int(t),
            "entry_date": str(dates[pos.entry_t]),
            "exit_date": str(dates[t]),
            "entry_hfq": float(pos.entry_hfq),
            "exit_hfq": float(exit_hfq),
            "shares": int(pos.shares),
            "pnl": float(pnl),
            "ret": float(tot_ret),
            "reason": str(reason),
            "hold_limit": int(pos.hold_limit),
            "protected_1r": bool(pos.protected_1r),
        })
        if pos.profit_event is not None:
            pos.profit_event["actual_exit_t"] = int(t)
            pos.profit_event["actual_exit_date"] = str(dates[t])
            pos.profit_event["actual_exit_hfq"] = float(exit_hfq)
            pos.profit_event["actual_net_pnl"] = float(pnl)
            pos.profit_event["actual_exit_reason"] = str(reason)
        if use_loss_scaling:
            if pnl < 0:
                consec_losses += 1
                if consec_losses >= 5:
                    pause_until = t + 10
                    consec_losses = 2  # resume at 0.5x cautious trial
            else:
                consec_losses = 0

    for t in range(start_idx, end_idx + 1):
        # ------------------------------------------------------------
        # Step 1: Execute pending exits at day t OPEN (causal open check, FIX-11)
        # ------------------------------------------------------------
        for j in list(positions.keys()):
            pos = positions[j]
            if not valid[t, j] or open_lock_dn[t, j] or (t - pos.entry_t < 1):
                continue
            if pos.pending_exit is not None:
                exit_slip = stop_slip if str(pos.pending_exit).startswith("STOP") else slip
                exit_hfq = O[t, j] * (1.0 - exit_slip)
                _close_pos(pos, t, exit_hfq, pos.pending_exit)
                del positions[j]
            elif pos.pending_half and not pos.halved:
                lot = int(panel.min_lot[j])
                sell_sh = (pos.shares // 2 // lot) * lot
                if sell_sh >= lot and (pos.shares - sell_sh) >= lot:
                    exit_hfq = O[t, j] * (1.0 - slip)
                    ratio = exit_hfq / pos.entry_hfq
                    gross = sell_sh * pos.entry_raw * ratio
                    fee = calc_sell_fee(gross, str(dates[t]))
                    frac = sell_sh / pos.shares
                    cost_part = pos.cost_cash * frac
                    cash += gross - fee
                    total_fees += fee
                    fees_by_t[t] += fee
                    pos.realized_pnl_part += (gross - fee) - cost_part
                    pos.fee_part += fee
                    pos.shares -= sell_sh
                    pos.cost_cash -= cost_part
                    pos.halved = True
                    # Arm breakeven runner stop for next day
                    pos.stop_hfq = max(pos.stop_hfq, pos.entry_hfq * breakeven_buf)
                    if not fixed_1r_half2r:
                        pos.hold_limit = max(pos.hold_limit, 60)
                pos.pending_half = False

            elif pos.pending_profit_half and not pos.profit_halved:
                # V62-EXIT-01 Exp D: sell half at t+1 open (min-lot/odd-lot protected), once only.
                lot = int(panel.min_lot[j])
                sell_sh = profit_half_sell_shares(pos.shares, lot)
                pos.pending_profit_half = False
                pos.profit_halved = True
                can_half = bool(sell_sh >= lot and (pos.shares - sell_sh) >= lot)
                if pos.profit_event is not None:
                    pos.profit_event["half_executed"] = can_half
                if can_half:
                    exit_hfq = O[t, j] * (1.0 - slip)
                    ratio = exit_hfq / pos.entry_hfq
                    gross = sell_sh * pos.entry_raw * ratio
                    fee = calc_sell_fee(gross, str(dates[t]))
                    frac = sell_sh / pos.shares
                    cost_part = pos.cost_cash * frac
                    cash += gross - fee
                    total_fees += fee
                    fees_by_t[t] += fee
                    pos.realized_pnl_part += (gross - fee) - cost_part
                    pos.fee_part += fee
                    pos.shares -= sell_sh
                    pos.cost_cash -= cost_part
                    # Remaining shares keep original 1R breakeven + expiry rules
                    # (no forced breakeven and no hold_limit extension here).

        # ------------------------------------------------------------
        # Step 2: Execute queued entries at day t OPEN (causal open_raw & open_lock_up, FIX-11)
        # ------------------------------------------------------------
        if queued_entries and len(positions) < max_pos and t >= pause_until:
            queued_entries.sort(key=lambda x: x[2], reverse=True)
            ordered_entries = list(queued_entries)
            slots_before = max(0, max_pos - len(positions))
            selected_js: list[int] = []
            slot_denied_js: list[int] = []
            risk_mult = 1.0
            if use_loss_scaling:
                if consec_losses >= 3:
                    risk_mult = 0.25
                elif consec_losses >= 2:
                    risk_mult = 0.50
            # Soft HS300 regime scaling decided strictly at t-1 close!
            if regime_scale_below_ma60 < 1.0 and not b_above_ma60[t - 1]:
                risk_mult *= regime_scale_below_ma60

            cur_eq = cash + sum(
                p.shares * p.entry_raw * ((O[t, p.j] if valid[t, p.j] else (p.last_valid_hfq or p.entry_hfq)) / p.entry_hfq)
                for p in positions.values()
            )
            slot_budget = min((cur_eq / max_pos) * risk_mult, cash)
            for idx, (j, stop_hfq, _sc, hold_lim, is_short_slv) in enumerate(ordered_entries):
                if len(positions) >= max_pos:
                    if record_slot_competition:
                        slot_denied_js = [int(x[0]) for x in ordered_entries[idx:]]
                    break
                if j in positions:
                    continue
                if not valid[t, j]:
                    continue
                if not np.isfinite(O[t, j]) or O[t, j] <= 0 or not np.isfinite(open_raw[t, j]) or open_raw[t, j] <= 0:
                    continue
                if entry_mode == "limit_1005":
                    limit_hfq = C[t - 1, j] * 1.005
                    if not np.isfinite(limit_hfq) or limit_hfq <= 0 or not np.isfinite(L[t, j]) or L[t, j] > limit_hfq:
                        continue
                    is_intraday = bool(O[t, j] > limit_hfq)
                    if (not is_intraday and open_lock_up[t, j]) or (is_intraday and lock_up[t, j]):
                        continue
                    entry_hfq = min(O[t, j], limit_hfq) * (1.0 + slip)
                    if not np.isfinite(stop_hfq) or stop_hfq >= limit_hfq * 0.99:
                        stop_hfq = limit_hfq * 0.94
                    stop_hfq = max(stop_hfq, limit_hfq * 0.90)
                    # FIX-04: skip gap/fill at or below stop
                    if O[t, j] <= stop_hfq or entry_hfq <= stop_hfq * 1.005:
                        continue
                    entry_raw = open_raw[t, j] * (entry_hfq / max(O[t, j], 1e-9))
                else:
                    if open_lock_up[t, j]:
                        continue
                    is_intraday = False
                    # Ensure stop is strictly below actual fill open
                    entry_hfq = O[t, j] * (1.0 + slip)
                    if not np.isfinite(stop_hfq) or stop_hfq >= entry_hfq * 0.99:
                        stop_hfq = entry_hfq * 0.94
                    # Cap max initial stop width at 10% for extreme volatility safety
                    stop_hfq = max(stop_hfq, entry_hfq * 0.90)
                    entry_raw = open_raw[t, j] * (1.0 + slip)
                lot = int(panel.min_lot[j])
                budget = min(slot_budget, cash * 0.995)
                if budget < entry_raw * lot + MIN_COMM:
                    continue
                shares = int(budget // (entry_raw * lot)) * lot
                while shares >= lot:
                    gross = shares * entry_raw
                    fee = calc_buy_fee(gross, str(dates[t]))
                    if gross + fee <= cash:
                        break
                    shares -= lot
                if shares < lot:
                    continue
                gross = shares * entry_raw
                fee = calc_buy_fee(gross, str(dates[t]))
                cash -= gross + fee
                total_fees += fee
                fees_by_t[t] += fee
                risk_1r = max(entry_hfq - stop_hfq, entry_hfq * 0.015)
                is_bo = bool(is_breakout_mask[t - 1, j]) if is_breakout_mask is not None else False
                positions[j] = Position(
                    j=j,
                    entry_t=t,
                    entry_hfq=entry_hfq,
                    entry_raw=entry_raw,
                    shares=shares,
                    cost_cash=gross + fee,
                    buy_fee=fee,
                    init_stop_hfq=stop_hfq,
                    stop_hfq=stop_hfq,
                    risk_1r_hfq=risk_1r,
                    hold_limit=hold_lim,
                    entry_b_close=float(b_close[t - 1]),
                    highest_hfq=entry_hfq,
                    is_breakout=is_bo,
                    last_valid_hfq=entry_hfq,
                    init_cost_cash=gross + fee,
                    intraday_entry=is_intraday,
                )
                if record_slot_competition:
                    selected_js.append(int(j))
            if record_slot_competition and slots_before > 0 and len(ordered_entries) > slots_before:
                slot_competition.append({
                    "signal_t": int(t - 1),
                    "entry_t": int(t),
                    "signal_date": str(dates[t - 1]),
                    "entry_date": str(dates[t]),
                    "n_candidates": len(ordered_entries),
                    "remaining_slots": slots_before,
                    "selected": selected_js,
                    "slot_denied": slot_denied_js,
                    "candidate_codes": [panel.codes[int(x[0])] for x in ordered_entries],
                    "candidate_scores": [float(x[2]) for x in ordered_entries],
                    "selected_codes": [panel.codes[j] for j in selected_js],
                    "slot_denied_codes": [panel.codes[j] for j in slot_denied_js],
                })
        queued_entries = []

        # ------------------------------------------------------------
        # Step 3: Manage open positions (zero-lookahead daily sequence!)
        # ------------------------------------------------------------
        use_close_stop = exit_mode in ("wyckoff_struct", "wyckoff_half2r")
        for j in list(positions.keys()):
            pos = positions[j]
            if not valid[t, j]:
                continue
            pos.last_valid_hfq = float(C[t, j])
            days_held = t - pos.entry_t
            if days_held < 1:
                # T+1: cannot sell on entry day; avoid pre-entry intraday high lookahead (FIX-10)
                hi_ref = C[t, j] if pos.intraday_entry else H[t, j]
                pos.highest_hfq = max(pos.highest_hfq, hi_ref)
                continue
            if pos.pending_exit is not None:
                continue  # already queued (was locked limit-down)

            # 3a. FIRST check yesterday's armed stop
            if not use_close_stop:
                if L[t, j] <= pos.stop_hfq:
                    if open_lock_dn[t, j] and close_lock_dn[t, j]:
                        pos.pending_exit = "STOP_LOCKED"
                        continue
                    if not lock_dn[t, j]:
                        fill_hfq = min(O[t, j], pos.stop_hfq) * (1.0 - stop_slip)
                        _close_pos(pos, t, fill_hfq, "STOP_INTRADAY")
                        del positions[j]
                        continue
            else:
                if C[t, j] <= pos.stop_hfq:
                    pos.pending_exit = "STOP_CLOSE_CONFIRMED"
                    continue

            # 3b. Not stopped: check EOD exits queued for t+1 open
            unreal_r = (C[t, j] - pos.entry_hfq) / max(pos.risk_1r_hfq, 1e-9)

            # Time limit exit
            if days_held >= pos.hold_limit:
                pos.pending_exit = "TIME_EXPIRY"
                continue

            if exit_mode in ("wyckoff_struct", "wyckoff_half2r"):
                # 1-5 bar early crisis exit (《2016》后记 L3342)
                if 1 <= days_held <= 5 and (is_VSB[t, j] or (is_3L_vol[t, j] and C[t, j] < O[t, j])):
                    pos.pending_exit = "EARLY_CRISIS"
                    continue
                # RHS 3L+vol exit
                if days_held >= 2 and (dist_veto[t, j] or pos_60[t, j] >= 0.70) and is_3L_vol[t, j]:
                    pos.pending_exit = "RHS_3L_VOL"
                    continue
                # Triangle expansion climax exit (《操盘术》p.114)
                if (
                    unreal_r >= 2.0
                    and np.isfinite(atr20_prev[t, j])
                    and rng[t, j] >= 2.5 * atr20_prev[t, j]
                    and np.isfinite(vr20[t, j])
                    and vr20[t, j] >= 2.5
                    and cp[t, j] <= 0.35
                ):
                    pos.pending_exit = "CLIMAX_EXIT"
                    continue
                # Repaired Livermore peer-relative time stop (ONLY breakout entries!)
                if (
                    pos.is_breakout
                    and 3 <= days_held <= 5
                    and (b_close[t] / max(pos.entry_b_close, 1e-9) - 1.0) > 0.01
                    and C[t, j] <= pos.entry_hfq
                ):
                    pos.pending_exit = "LIVERMORE_REL_LAG"
                    continue

            # ---------- V62-EXIT-01 orthogonal profit-only distribution exits ----------
            if (
                (enable_climax_exit or enable_rhs_dist_exit)
                and not pos.profit_halved
                and not pos.pending_profit_half
            ):
                climax_hit = bool(
                    enable_climax_exit
                    and unreal_r >= climax_gate
                    and np.isfinite(atr20_prev[t, j])
                    and rng[t, j] >= climax_atr_mult * atr20_prev[t, j]
                    and np.isfinite(vr20[t, j])
                    and vr20[t, j] >= climax_vr_mult
                    and cp[t, j] <= climax_cp_max
                )
                rhs_hit = bool(
                    enable_rhs_dist_exit
                    and days_held >= 2
                    and unreal_r >= rhs_gate
                    and (bool(dist_veto[t, j]) or float(pos_60[t, j]) >= rhs_pos_th)
                    and bool(is_3L_vol[t, j])
                )
                if climax_hit or rhs_hit:
                    rules: list[str] = []
                    if climax_hit:
                        rules.append("CLIMAX_EXIT")
                    if rhs_hit:
                        rules.append("RHS_3L_VOL")
                    rule = (
                        "CLIMAX_EXIT" if climax_hit and not rhs_hit
                        else ("RHS_3L_VOL" if rhs_hit and not climax_hit else "CLIMAX_OR_RHS")
                    )
                    event = {
                        "rule": rule,
                        "rules": rules,
                        "mode": "half" if profit_exit_half else "full",
                        "code": panel.codes[j],
                        "j": int(j),
                        "entry_t": int(pos.entry_t),
                        "trigger_t": int(t),
                        "trigger_date": str(dates[t]),
                        "hold_limit": int(pos.hold_limit),
                        "entry_hfq": float(pos.entry_hfq),
                        "entry_raw": float(pos.entry_raw),
                        "shares": int(pos.shares),
                        "cost_cash": float(pos.cost_cash),
                        "init_cost_cash": float(pos.init_cost_cash),
                        "risk_1r_hfq": float(pos.risk_1r_hfq),
                        "stop_hfq": float(pos.stop_hfq),
                        "highest_hfq": float(pos.highest_hfq),
                        "protected_1r": bool(pos.protected_1r),
                        "unreal_r": float(unreal_r),
                        "actual_exit_t": None,
                        "actual_exit_date": None,
                        "actual_exit_hfq": None,
                        "actual_net_pnl": None,
                        "actual_exit_reason": None,
                        "half_executed": None,
                    }
                    profit_exit_events.append(event)
                    pos.profit_event = event
                    if profit_exit_half:
                        pos.pending_profit_half = True
                        # Keep running baseline 3c for the remaining shares.
                    else:
                        pos.pending_exit = rule
                        continue

            # Sell-half at 2R runner
            if (exit_mode == "wyckoff_half2r" or fixed_1r_half2r) and not pos.halved and unreal_r >= 2.0:
                pos.pending_half = True

            # 3c. Arm 1R breakeven & structural trailing for TOMORROW (t+1)
            pos.highest_hfq = max(pos.highest_hfq, H[t, j])
            if not pos.protected_1r and pos.highest_hfq >= pos.entry_hfq + pos.risk_1r_hfq:
                pos.protected_1r = True
                pos.stop_hfq = max(pos.stop_hfq, pos.entry_hfq * breakeven_buf)
            if exit_mode in ("wyckoff_struct", "wyckoff_half2r") and unreal_r >= 1.5:
                trail_cand = prev3_low[t, j] - (0.25 * atr20[t, j] if np.isfinite(atr20[t, j]) else 0.0)
                if np.isfinite(trail_cand):
                    pos.stop_hfq = max(pos.stop_hfq, trail_cand)

        # ------------------------------------------------------------
        # Step 4: Mark-to-market NAV at day t close
        # ------------------------------------------------------------
        pos_val = 0.0
        for p in positions.values():
            mtm_hfq = C[t, p.j] if valid[t, p.j] else (p.last_valid_hfq or p.entry_hfq)
            pos_val += p.shares * p.entry_raw * (mtm_hfq / p.entry_hfq)
        nav[t] = cash + pos_val
        exposures[t] = pos_val / nav[t] if nav[t] > 0 else 0.0

        # ------------------------------------------------------------
        # Step 5: Queue new signals generated at day t close for t+1 open
        # ------------------------------------------------------------
        if t < end_idx:
            row_sig = signal_mask[t] & col_mask_2d[t] & valid[t]
            if dual_sleeve and sleeve_short_mask is not None:
                row_short = sleeve_short_mask[t] & col_mask_2d[t] & valid[t]
                row_sig = row_sig | row_short
            else:
                row_short = None
            cand_js = np.where(row_sig)[0]
            for j in cand_js:
                if j in positions:
                    continue
                is_sh = bool(row_short[j]) if row_short is not None else False
                if hold_days_int is not None:
                    hl = int(hold_days_int)
                elif adaptive_base is not None:
                    rv = rv20[t, j]
                    rvm = rv_med250[t, j]
                    ratio_rv = (rvm / rv) if (np.isfinite(rv) and rv > 1e-6 and np.isfinite(rvm)) else 1.0
                    hl = int(np.clip(round(adaptive_base * ratio_rv), 5, 25))
                elif hold_mode == "fixed_5":
                    hl = 5
                elif hold_mode == "fixed_10":
                    hl = 10
                elif hold_mode == "fixed_20":
                    hl = 20
                elif hold_mode == "fixed_40":
                    hl = 40
                elif hold_mode == "adaptive":
                    hl = int(np.clip(np.nan_to_num(n_eff_20[t, j], nan=20.0), 5, 60))
                else:
                    hl = 20
                if is_sh:
                    hl = min(hl, 10)
                at = atr20[t, j] if np.isfinite(atr20[t, j]) else C[t, j] * 0.03
                st_px = prev3_low[t, j] - 0.25 * at
                if stop_override is not None and np.isfinite(stop_override[t, j]):
                    st_px = stop_override[t, j]
                # Book-7 BB lower outer stop constraint (use tighter reasonable floor, avoid crazy far stop)
                if exit_mode in ("wyckoff_struct", "wyckoff_half2r") and np.isfinite(bb_lb_1618[t, j]):
                    st_px = max(st_px, bb_lb_1618[t, j] - 0.1 * at)
                sc = float(score_matrix[t, j]) if np.isfinite(score_matrix[t, j]) else 0.0
                queued_entries.append((int(j), float(st_px), sc, hl, is_sh))

    # Build period stats
    full_m = _compute_metrics(nav, dates, b_close, ew_ret, closed_pnls, closed_rets, hold_days_list, total_fees, exposures, start_idx, end_idx)

    # Also sub-period splits (2015-2022 vs 2023-2026) when covering both
    sub: dict[str, Any] = {}
    for label, s_d, e_d in [("2015_2022", "2015-01-01", "2022-12-31"), ("2023_2026", "2023-01-01", "2026-12-31")]:
        si = max(start_idx, int(np.searchsorted(dates, s_d)))
        ei = min(end_idx, int(np.searchsorted(dates, e_d, side="right") - 1))
        if ei - si >= 60:
            sub_rets = [r for r, td in zip(closed_rets, trade_dates) if s_d <= td <= e_d]
            sub_pnls = [p for p, td in zip(closed_pnls, trade_dates) if s_d <= td <= e_d]
            sub_hd = [h for h, td in zip(hold_days_list, trade_dates) if s_d <= td <= e_d]
            sub_fees = float(fees_by_t[si : ei + 1].sum())
            b_nav = float(nav[si - 1]) if si > start_idx else None
            b_bc = float(b_close[si - 1]) if si > start_idx else None
            sub[label] = _compute_metrics(
                nav, dates, b_close, ew_ret, sub_pnls, sub_rets, sub_hd, sub_fees, exposures, si, ei,
                base_nav=b_nav, base_b_close=b_bc,
            )

    return {
        "metrics": full_m,
        "sub": sub,
        "nav": nav,
        "closed_rets": closed_rets,
        "closed_pnls": closed_pnls,
        "trade_dates": trade_dates,
        "trade_codes": trade_codes,
        "trade_records": trade_records,
        "profit_exit_events": profit_exit_events,
        "slot_competition": slot_competition,
    }

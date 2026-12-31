#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared A-share matching & risk-control core for Wyckoff paper / shadow books.

This module is the single source of truth for:
- segmented fees (commission / stamp duty / transfer fee) and slippage constants;
- T+1 / limit-up / limit-down lock timing and bar tradability;
- limit-buy fill and gap-through-stop veto;
- theoretical limit-down floor on stop fills;
- zero-lookahead 1R breakeven arming and adaptive expiry queueing;
- Scheme B qfq seam adjustments;
- pending_exit open fill / intraday stop fallback / close-price fallback;
- buy/sell share sizing and settlement.

Both ``src/wyckoff/paper_trade.py`` (main 1,000,000 CNY book) and
``src/wyckoff/shadow_book.py`` (uncapped shadow signal book) must call these
helpers instead of duplicating the formulas.
"""
from __future__ import annotations

from typing import Any

BREAKEVEN_BUF = 1.004
SLIPPAGE_BPS = 10.0
STOP_SLIPPAGE_BPS = 15.0
MAX_VOL_PARTICIPATION = 0.05


# ---------------------------------------------------------------------------
# Fees, fees schedule and stop fills
# ---------------------------------------------------------------------------
def _transfer_rate(trade_date: str | None) -> float:
    return 0.00002 if (trade_date and trade_date < "2022-04-29") else 0.00001


def _stamp_rate(trade_date: str | None) -> float:
    return 0.001 if (trade_date and trade_date < "2023-08-28") else 0.0005


def calc_buy_fee(gross: float, trade_date: str | None = None) -> float:
    return max(5.0, gross * 0.0003) + gross * _transfer_rate(trade_date)


def calc_sell_fee(gross: float, trade_date: str | None = None) -> float:
    return max(5.0, gross * 0.0003) + gross * _stamp_rate(trade_date) + gross * _transfer_rate(trade_date)


def calc_buy_settlement(shares: int, fill: float, trade_date: str | None = None) -> dict[str, float]:
    gross = int(shares) * float(fill)
    fee = calc_buy_fee(gross, trade_date)
    return {"gross": gross, "fee": fee, "total_cost": gross + fee}


def calc_sell_settlement(
    pos: dict[str, Any],
    shares: int,
    fill: float,
    qf: float,
    trade_date: str | None = None,
) -> dict[str, float]:
    """Settle a full or partial sell exactly as the main paper book does."""
    shares = int(shares)
    qf = float(qf) or 1.0
    settle_px = float(fill) / qf
    gross = shares * settle_px
    fee = calc_sell_fee(gross, trade_date)
    net_proceeds = gross - fee
    total_shares = float(pos.get("shares", shares)) or float(shares)
    entry_fee_share = float(pos.get("entry_fee", 0.0)) * (shares / total_shares) if total_shares else 0.0
    cost_basis = (float(pos["cost"]) / qf) * shares
    pnl = net_proceeds - (cost_basis + entry_fee_share)
    return {
        "settle_px": settle_px,
        "gross": gross,
        "fee": fee,
        "net_proceeds": net_proceeds,
        "cost_basis": cost_basis,
        "entry_fee_share": entry_fee_share,
        "pnl": pnl,
    }


def limit_down_price(prev_close: float | None, limit_pct: float) -> float | None:
    """Theoretical limit-down price for the day (None when prev_close is unavailable)."""
    if prev_close is None or prev_close <= 0:
        return None
    return round(float(prev_close) * (1.0 - float(limit_pct) / 100.0), 2)


def calc_stop_fill(
    open_px: float,
    stop_px: float,
    stop_slip: float,
    prev_close: float | None = None,
    limit_pct: float = 10.0,
) -> float:
    """Stop-loss fill price with theoretical limit-down floor (V62-ENG-02 P0)."""
    fill = min(float(open_px), float(stop_px)) * (1.0 - stop_slip)
    floor_px = limit_down_price(prev_close, limit_pct)
    if floor_px is not None:
        fill = max(fill, floor_px)
    return round(fill, 3)


# ---------------------------------------------------------------------------
# Bar sanity and limit-lock timing (A-share)
# ---------------------------------------------------------------------------
def is_bar_tradable(r: dict[str, Any]) -> bool:
    """Validate OHLCV sanity and non-zero trading volume (FIX-12)."""
    try:
        o = float(r.get("o", 0))
        c = float(r.get("c", 0))
        h = float(r.get("h", 0))
        l = float(r.get("l", 0))
        v = float(r.get("v", 0))
    except (TypeError, ValueError):
        return False
    return o > 0 and c > 0 and l > 0 and h >= max(o, c) and l <= min(o, c) and v > 0


def is_limit_blocked(
    r: dict[str, Any],
    limit_pct: float,
    side: str,
    timing: str = "any",
    prev_close: float | None = None,
) -> bool:
    """Timing-aware limit-up/down lock check covering ST ±5%, T-bars, and closing locks (FIX-12)."""
    if not is_bar_tradable(r):
        return True
    c = float(r["c"])
    o = float(r["o"])
    h = float(r["h"])
    l = float(r["l"])
    pc = float(prev_close) if (prev_close is not None and prev_close > 0) else 0.0
    if pc <= 0 and r.get("chg") is not None:
        denom = 1.0 + float(r["chg"]) / 100.0
        if denom > 0:
            pc = c / denom

    one_price = (abs(h - l) / c <= 1e-4) and (abs(o - c) / c <= 1e-4)
    if one_price:
        chg_pct = ((c / pc - 1.0) * 100.0) if pc > 0 else float(r.get("chg", 0.0))
        thresh = limit_pct * 0.90
        if side == "buy" and chg_pct >= thresh:
            return True
        if side == "sell" and chg_pct <= -thresh:
            return True

    if pc <= 0:
        return False
    lim_frac = (limit_pct / 100.0) * 0.98
    open_ret = o / pc - 1.0
    close_ret = c / pc - 1.0
    if timing == "open":
        if side == "buy" and open_ret >= lim_frac:
            return True
        if side == "sell" and open_ret <= -lim_frac:
            return True
    elif timing == "close":
        if side == "sell" and close_ret <= -lim_frac:
            return True
    elif timing == "intraday" and side == "sell":
        if open_ret <= -lim_frac and close_ret <= -lim_frac:
            return True
    return False


def is_locked_limit(r: dict[str, Any], limit_pct: float, side: str) -> bool:
    """Backward-compatible wrapper for one-price limit lock check."""
    return is_limit_blocked(r, limit_pct, side, timing="any")


# ---------------------------------------------------------------------------
# Entry matching
# ---------------------------------------------------------------------------
def calc_limit_buy_fill(r: dict[str, Any], price: float | None, slip: float) -> float | None:
    """Fill of a next-day limit buy: low must touch the limit; fill gets adverse slippage."""
    if price is None:
        return None
    limit_px = float(price)
    if float(r["l"]) > limit_px:
        return None
    return min(float(r["o"]), limit_px) * (1.0 + slip)


def entry_gaps_through_stop(r: dict[str, Any], fill: float, stop: float | None) -> bool:
    """FIX-04: never catch a falling knife gapping through the structural stop."""
    if stop is None:
        return False
    stop_f = float(stop)
    return float(r["o"]) <= stop_f or float(fill) <= stop_f * 1.005


def size_buy_shares(
    amount_cap: float,
    fill: float,
    min_lot: int,
    bar_volume: float,
    *,
    cash_available: float | None = None,
    trade_date: str | None = None,
    participation: float = MAX_VOL_PARTICIPATION,
) -> int:
    """Lot-rounded buy sizing with 5% volume participation cap and optional cash step-down."""
    if fill <= 0 or min_lot <= 0 or amount_cap <= 0:
        return 0
    min_lot = int(min_lot)
    sh = int(amount_cap / fill / min_lot) * min_lot
    max_sh_vol = int((float(bar_volume) * participation) // min_lot) * min_lot
    sh = min(sh, max_sh_vol)
    if cash_available is not None:
        while sh >= min_lot and (sh * fill + calc_buy_fee(sh * fill, trade_date)) > cash_available:
            sh -= min_lot
    return max(0, sh)


# ---------------------------------------------------------------------------
# Position lifecycle decisions (zero-lookahead)
# ---------------------------------------------------------------------------
def risk_per_share(pos: dict[str, Any]) -> float:
    """Initial 1R risk per share, with 1.5% of cost as the minimum."""
    return max(float(pos["cost"]) - float(pos["init_stop"]), float(pos["cost"]) * 0.015)


def record_entry_day_high(pos: dict[str, Any], r: dict[str, Any]) -> None:
    """T+1 entry day: record highest without pre-entry lookahead (intraday entries use close)."""
    hi_ref = float(r["c"]) if pos.get("intraday_entry") else float(r["h"])
    pos["highest"] = round(max(float(pos.get("highest", pos["cost"])), hi_ref), 4)


def update_highest_and_arm_1r(
    pos: dict[str, Any],
    r: dict[str, Any],
    breakeven_buf: float = BREAKEVEN_BUF,
) -> None:
    """After exit checks, raise highest and arm 1R breakeven for the NEXT trading day."""
    if pos.get("init_stop") is None:
        return
    R = risk_per_share(pos)
    pos["highest"] = round(max(float(pos.get("highest", pos["cost"])), float(r["h"])), 4)
    if not pos.get("protected_1r") and pos["highest"] >= float(pos["cost"]) + R:
        ns = round(float(pos["cost"]) * breakeven_buf, 3)
        if ns > (pos.get("stop") or 0):
            pos["stop"] = ns
            pos["protected_1r"] = True


def expiry_due(pos: dict[str, Any]) -> bool:
    """Adaptive holding-period expiry: queue next-day open exit once days >= hold."""
    return int(pos.get("days", 0)) >= int(pos.get("hold", 12))


def update_position_days(pos: dict[str, Any], today: str, bench_idx_map: dict[str, int]) -> None:
    """Advance holding days on the benchmark trading calendar (FIX-10)."""
    ent_d = pos.get("entry_date")
    if ent_d in bench_idx_map and today in bench_idx_map:
        pos["days"] = max(0, bench_idx_map[today] - bench_idx_map[ent_d])
    elif ent_d != today:
        pos["days"] = int(pos.get("days", 0)) + 1
    else:
        pos["days"] = 0


def open_exit_fill(
    r: dict[str, Any],
    prev_close: float | None,
    limit_pct: float,
    slip: float,
) -> float | None:
    """Next-day open sell for a pending_exit; None when open is limit-locked or invalid."""
    if is_limit_blocked(r, limit_pct, "sell", timing="open", prev_close=prev_close):
        return None
    fill = float(r["o"]) * (1.0 - slip)
    return fill if fill > 0 else None


def daily_stop_fill(
    pos: dict[str, Any],
    r: dict[str, Any],
    prev_close: float | None,
    limit_pct: float,
    stop_slip: float,
) -> float | None:
    """Arm-at-prior-close stop-loss fill, or None when not triggered / limit-locked."""
    stop_active = pos.get("stop")
    if not stop_active or float(r["l"]) > float(stop_active):
        return None
    if is_limit_blocked(r, limit_pct, "sell", timing="intraday", prev_close=prev_close):
        return None
    return calc_stop_fill(float(r["o"]), float(stop_active), stop_slip, prev_close, limit_pct)


def pending_exit_fallback(
    pos: dict[str, Any],
    r: dict[str, Any],
    prev_close: float | None,
    limit_pct: float,
    slip: float,
    stop_slip: float,
) -> tuple[str | None, float | None, str]:
    """Fallback after a pending_exit could not sell at the open.

    Returns ``(action, fill, note_suffix)``:
    - ``("stop_loss", fill, ...)`` if the board reopens intraday and stop-loss is hit;
    - ``("close_sell", close*(1-slip), ...)`` if the close is not limit-down;
    - ``(None, None, "")`` if still locked and must be retried next day.
    """
    if not pos.get("pending_exit"):
        return None, None, ""
    stop_active = pos.get("stop")
    if (
        stop_active
        and float(r["l"]) <= float(stop_active)
        and not is_limit_blocked(r, limit_pct, "sell", timing="intraday", prev_close=prev_close)
    ):
        return "stop_loss", calc_stop_fill(float(r["o"]), float(stop_active), stop_slip, prev_close, limit_pct), "pending_exit跌停开板"
    if not is_limit_blocked(r, limit_pct, "sell", timing="close", prev_close=prev_close):
        return "close_sell", float(r["c"]) * (1.0 - slip), "开盘未成交收盘兜底"
    return None, None, ""


# ---------------------------------------------------------------------------
# Metadata and qfq seam adjustments (moved from paper_trade without change)
# ---------------------------------------------------------------------------
def get_stock_meta(code: str, uni: dict[str, Any], pos: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve stock metadata with fallback for positions rotated out of HS300 (FIX-15) & ST ±5% (FIX-12)."""
    if code in uni:
        meta = dict(uni[code])
        if "ST" in str(meta.get("name", "")).upper():
            meta["limit_pct"] = 5
        meta.setdefault("sector", (pos or {}).get("sector", ""))
        return meta
    name = (pos or {}).get("name") or code
    if "ST" in str(name).upper():
        default_limit = 5
    elif code.startswith(("sh688", "sz30")):
        default_limit = 20
    elif code.startswith("bj"):
        default_limit = 30
    else:
        default_limit = 10
    default_lot = 200 if code.startswith("sh688") else 100
    return {
        "code": code,
        "name": name,
        "limit_pct": int((pos or {}).get("limit_pct", default_limit)) if "ST" not in str(name).upper() else 5,
        "min_lot": int((pos or {}).get("min_lot", default_lot)),
        "pool_tag": (pos or {}).get("pool_tag", "LEGACY"),
        "sector": (pos or {}).get("sector", ""),
    }


def backfill_position_sectors(a: dict[str, Any], uni: dict[str, Any]) -> None:
    """Backfill legacy positions missing sector from the universe config (V62-ENG-02 P0)."""
    for code, pos in (a.get("positions") or {}).items():
        if not isinstance(pos, dict):
            continue
        if str(pos.get("sector") or "").strip():
            continue
        sector = str((uni.get(code) or {}).get("sector") or "").strip()
        if sector:
            pos["sector"] = sector


def apply_qfq_adjustments(
    a: dict[str, Any],
    plan: dict[str, Any] | None,
    today: str,
    adj_map: dict[str, list[dict[str, Any]]],
) -> None:
    """Apply Scheme B qfq seam ratios to open positions and pending plan orders (FIX-03)."""
    if not adj_map:
        return
    for code, pos in a.get("positions", {}).items():
        events = adj_map.get(code) or []
        if not events:
            continue
        applied = pos.setdefault("applied_adj", [])
        entry_dt = pos.get("entry_date") or ""
        for ev in events:
            ref_dt = str(ev.get("ref_date") or "")
            ex_dt = str(ev.get("ex_date") or today)
            ratio = float(ev.get("ratio") or 1.0)
            key = f"{ref_dt}:{ev.get('ratio')}"
            if not (0.05 < ratio < 20.0) or key in applied:
                continue
            if ref_dt >= entry_dt and ex_dt <= today:
                pos["qfq_factor"] = round(float(pos.get("qfq_factor", 1.0)) * ratio, 8)
                pos["cost"] = round(float(pos["cost"]) * ratio, 4)
                if pos.get("stop") is not None:
                    pos["stop"] = round(float(pos["stop"]) * ratio, 3)
                if pos.get("init_stop") is not None:
                    pos["init_stop"] = round(float(pos["init_stop"]) * ratio, 3)
                pos["highest"] = round(float(pos.get("highest", pos["cost"])) * ratio, 4)
                applied.append(key)

    if plan and plan.get("date"):
        plan_dt = str(plan["date"])
        for o in plan.get("orders") or []:
            events = adj_map.get(o.get("code", "")) or []
            for ev in events:
                ref_dt = str(ev.get("ref_date") or "")
                ex_dt = str(ev.get("ex_date") or today)
                ratio = float(ev.get("ratio") or 1.0)
                if 0.05 < ratio < 20.0 and ref_dt >= plan_dt and ex_dt <= today:
                    if o.get("price") is not None:
                        o["price"] = round(float(o["price"]) * ratio, 3)
                    if o.get("stop") is not None:
                        o["stop"] = round(float(o["stop"]) * ratio, 3)


def bar_at(rows: list[dict[str, Any]], dt: str) -> tuple[int | None, dict[str, Any] | None]:
    for i in range(len(rows) - 1, -1, -1):
        if rows[i]["date"] == dt:
            return i, rows[i]
    return None, None

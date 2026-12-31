#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""100万模拟盘 —— 威科夫 v6 条件单执行引擎（方案A，adaptive_12）。

特性：
1. 幂等性：同日重复执行（account.last_date == today 且非 --force）跳过重复记账。
2. 高性能：仅加载 持仓 ∪ 昨日计划挂单 ∪ sh000300，无需重算 336 只全池。
3. 零前视 1R 保护：
   - 先用上一日收盘生效的 stop 检查当日 low 是否触发止损；
   - 未触发止损的情况下，再用当日 high 更新 highest 并检查是否触发 1R 保护（抬高至 cost * 1.004，次日生效）。
4. A 股真实撮合约束：
   - 最多同时持仓 MAX_POSITIONS = 5 只，单只上限 = 当前净值 * 20%（配合 plan_gen 的 HS300<MA60 0.5x 软缩放）；
   - 科创板（sh688xxx）最小买入单位 200 股，其余 100 股；
   - 一字涨停无法买入 / 一字跌停无法卖出；
   - 统一佣金（万3，最低5元）+ 卖出印花税（万5）。
5. 使用每单独立的自适应持有期 hold_days（adaptive_12，范围 5–25 日，默认 12 日）。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import atomic_write_json, atomic_write_text, dump_json
from src.common.market_data import benchmark_code, load_qfq_adjustments, load_status, read_csv_bars, universe_map
from src.common.tz import sh_timestamp
from src.wyckoff.scan_v6 import build_benchmark_regime, prep_indicators

SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans"
SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
ACC_PATH = SIM_DIR / "account.json"
PLANS_DIR = SIM_DIR / "plans"
SNAP_DIR = SIM_DIR / "snapshots"
TRADES_PATH = SIM_DIR / "trades.jsonl"
NAV_PATH = SIM_DIR / "nav.csv"
SHADOWS_PATH = SIM_DIR / "shadows.jsonl"
STATE_PATH = SIM_DIR / "latest_state.json"
CHECKPOINTS_DIR = SIM_DIR / "checkpoints"

INIT_CASH = 1_000_000.0
MAX_POSITIONS = 5
MAX_SLOT_FRAC = 0.20
BREAKEVEN_BUF = 1.004
SLIPPAGE_BPS = 10.0
STOP_SLIPPAGE_BPS = 15.0
MAX_VOL_PARTICIPATION = 0.05
DD_HALF_THRESH = -12.0
DD_PAUSE_THRESH = -18.0
MAX_PER_SECTOR = 2


def _transfer_rate(trade_date: str | None) -> float:
    return 0.00002 if (trade_date and trade_date < "2022-04-29") else 0.00001


def _stamp_rate(trade_date: str | None) -> float:
    return 0.001 if (trade_date and trade_date < "2023-08-28") else 0.0005


def calc_buy_fee(gross: float, trade_date: str | None = None) -> float:
    return max(5.0, gross * 0.0003) + gross * _transfer_rate(trade_date)


def calc_sell_fee(gross: float, trade_date: str | None = None) -> float:
    return max(5.0, gross * 0.0003) + gross * _stamp_rate(trade_date) + gross * _transfer_rate(trade_date)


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


def compute_risk_scale(a: dict[str, Any], regime_slot_scale: float) -> float:
    """Compute effective position scale applying HS300 regime + drawdown circuit breaker (FIX-14)."""
    nav = float(a.get("nav", INIT_CASH))
    peak = max(float(a.get("peak_nav", INIT_CASH)), nav)
    dd_pct = (nav / peak - 1.0) * 100.0 if peak > 0 else 0.0
    if dd_pct <= DD_PAUSE_THRESH:
        return 0.0
    scale = 0.5 if regime_slot_scale < 0.75 else 1.0
    if dd_pct <= DD_HALF_THRESH:
        scale *= 0.5
    return scale


def save_account(a: dict[str, Any]) -> None:
    atomic_write_json(ACC_PATH, a, ensure_ascii=False, indent=2)


def load_account() -> dict[str, Any]:
    if not ACC_PATH.exists():
        return {"cash": INIT_CASH, "positions": {}, "init_date": None, "last_date": None, "nav": INIT_CASH}
    with open(ACC_PATH, encoding="utf-8") as fp:
        return json.load(fp)


def _get_meta(code: str, uni: dict[str, Any], pos: dict[str, Any] | None = None) -> dict[str, Any]:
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


def _apply_qfq_adjustments(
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


def _load_scan(dt: str) -> dict[str, Any]:
    p = SCANS_DIR / f"{dt}.json"
    if p.exists():
        try:
            with open(p, encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            pass
    lp = SCANS_DIR / "latest.json"
    if lp.exists():
        try:
            with open(lp, encoding="utf-8") as fp:
                obj = json.load(fp)
            if obj.get("date") == dt:
                return obj
        except Exception:
            pass
    return {}


def _find_prev_plan(today: str, bench_dates: list[str]) -> dict[str, Any] | None:
    """Strictly load only the plan from the immediately preceding trading day (FIX-06)."""
    if today not in bench_dates:
        return None
    prev_i = bench_dates.index(today) - 1
    if prev_i < 0:
        return None
    prev_d = bench_dates[prev_i]
    pf = PLANS_DIR / f"{prev_d}.json"
    if not pf.exists():
        return None
    with open(pf, encoding="utf-8") as fp:
        plan = json.load(fp)
    if plan.get("date") != prev_d:
        return None
    for_d = str(plan.get("for_date") or "")
    if len(for_d) == 10 and for_d[4] == "-" and for_d[7] == "-" and for_d != today:
        return None
    return plan


def _load_trades_for_date(dt: str) -> list[dict[str, Any]]:
    if not TRADES_PATH.exists():
        return []
    out: list[dict[str, Any]] = []
    with open(TRADES_PATH, encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("date") == dt:
                out.append(rec)
    return out


def _strip_trades_for_date(dt: str) -> None:
    if not TRADES_PATH.exists():
        return
    kept: list[str] = []
    with open(TRADES_PATH, encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("date") != dt:
                kept.append(line if line.endswith("\n") else line + "\n")
    atomic_write_text(TRADES_PATH, "".join(kept), encoding="utf-8")


def _run_one_day(
    today: str,
    uni: dict[str, Any],
    bench: str,
    bench_dates: list[str],
    force: bool = False,
    status: dict[str, Any] | None = None,
    adj_map: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    a = load_account()
    if a.get("init_date") is None:
        a["init_date"] = today
        save_account(a)

    plan = _find_prev_plan(today, bench_dates)
    need_codes = set(a.get("positions", {}).keys())
    if plan:
        for o in plan.get("orders", []):
            if o.get("code"):
                need_codes.add(o["code"])

    ckpt_path = CHECKPOINTS_DIR / f"{today}.pre.json"
    if force and a.get("last_date") == today:
        if not ckpt_path.exists():
            raise RuntimeError(f"Cannot --force rerun {today}: missing pre-day checkpoint {ckpt_path}")
        with open(ckpt_path, encoding="utf-8") as fp:
            a = json.load(fp)
        _strip_trades_for_date(today)

    backfill_position_sectors(a, uni)
    already_processed = (a.get("last_date") == today) and (not force)

    # FIX-05: abort without advancing last_date if any held/planned symbol failed today's update
    if not already_processed and status:
        st_dt = status.get("canonical_latest_date") or status.get("shanghai_today")
        if st_dt == today or status.get("shanghai_today") == today:
            failed_codes = status.get("failed_codes") or {}
            bad = sorted(c for c in need_codes if c in failed_codes)
            if bad:
                raise RuntimeError(f"Aborting paper_trade for {today}: failed market data for {bad}")

    data: dict[str, list[dict[str, Any]]] = {}
    held_codes = set(a.get("positions", {}).keys())
    for code in sorted(need_codes):
        rows = read_csv_bars(code, drop_intraday=True)
        if (code in held_codes and len(rows) >= 1) or len(rows) > 20:
            prep_indicators(rows)
            data[code] = rows

    executed: list[dict[str, Any]] = []

    if already_processed:
        executed = _load_trades_for_date(today)
        print(f"[paper_trade] {today} already processed (idempotent skip; use --force to rerun)")
    else:
        CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write_json(ckpt_path, a, ensure_ascii=False, indent=2)

        # FIX-03: apply Scheme B qfq seam ratios to open positions & pending plan orders
        _apply_qfq_adjustments(a, plan, today, adj_map or {})

        # FIX-14: independently enforce HS300 < MA60 regime scale & drawdown circuit breaker
        prev_bench_date = bench_dates[bench_dates.index(today) - 1] if (today in bench_dates and bench_dates.index(today) > 0) else today
        prev_regime = build_benchmark_regime(bench, prev_bench_date)[0]
        regime_scale = float(prev_regime.get("regime_slot_scale", 1.0))
        risk_scale = compute_risk_scale(a, regime_scale)
        cur_nav_cap = max(float(a.get("nav", INIT_CASH)), float(a.get("cash", INIT_CASH))) * MAX_SLOT_FRAC * risk_scale * 1.01
        slip = SLIPPAGE_BPS / 10000.0
        stop_slip = STOP_SLIPPAGE_BPS / 10000.0

        def _update_consec(pnl_val: float) -> None:
            if pnl_val < 0:
                a["consec_losses"] = int(a.get("consec_losses", 0)) + 1
            else:
                a["consec_losses"] = 0

        # ---------- 0. Execute pending exits queued at prior close (day t OPEN, FIX-10) ----------
        for code, pos in list(a["positions"].items()):
            pe = pos.get("pending_exit")
            if not pe or code not in data or pos.get("entry_date") == today:
                continue
            bar_idx, r = bar_at(data[code], today)
            if not r or not is_bar_tradable(r):
                continue
            prev_close = data[code][bar_idx - 1]["c"] if (bar_idx is not None and bar_idx > 0) else None
            meta = _get_meta(code, uni, pos)
            if is_limit_blocked(r, meta["limit_pct"], "sell", timing="open", prev_close=prev_close):
                continue
            sh = pos["shares"]
            fill = r["o"] * (1.0 - slip)
            if fill <= 0:
                continue
            qf = float(pos.get("qfq_factor", 1.0)) or 1.0
            settle_px = fill / qf
            gross = sh * settle_px
            fee = calc_sell_fee(gross, today)
            net_proceeds = gross - fee
            cost_basis = (pos["cost"] / qf) * sh
            pnl = net_proceeds - (cost_basis + pos.get("entry_fee", 0.0))
            a["cash"] += net_proceeds
            note_txt = f"自适应持有到期({pos.get('hold', 12)}日)" if pe == "TIME_EXPIRY" else str(pe)
            executed.append({
                "date": today, "code": code, "name": meta["name"], "side": "sell",
                "shares": sh, "price": round(settle_px, 3), "gross": round(gross, 2),
                "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                "pnl": round(pnl, 2), "note": note_txt,
                "type": "open_sell",
            })
            _update_consec(pnl)
            del a["positions"][code]

        # ---------- 1. Execute prior day's conditional plan orders ----------
        exec_plan_ids = a.setdefault("executed_plan_ids", [])
        if plan:
            pid = str(plan.get("plan_id") or plan.get("date") or "")
            if pid and pid in exec_plan_ids:
                plan = None
        if plan:
            raw_orders = list(plan.get("orders", []))
            buy_types = ("limit_buy", "open_buy")
            ordered_orders = [o for o in raw_orders if o.get("type") not in buy_types] + [
                o for o in raw_orders if o.get("type") in buy_types
            ]
            for o in ordered_orders:
                code = o.get("code")
                t = o.get("type")
                if not code or code not in data:
                    continue
                bar_idx, r = bar_at(data[code], today)
                if not r or not is_bar_tradable(r):
                    continue
                prev_close = data[code][bar_idx - 1]["c"] if (bar_idx is not None and bar_idx > 0) else None
                if t in buy_types and code not in uni:
                    continue
                meta = _get_meta(code, uni, a["positions"].get(code))
                fill = None
                if t == "open_buy" and r["o"] > 0:
                    fill = r["o"] * (1.0 + slip)
                elif t == "limit_buy" and r["l"] <= o["price"]:
                    fill = min(r["o"], o["price"]) * (1.0 + slip)
                elif t == "limit_sell" and r["h"] >= o["price"]:
                    fill = max(r["o"], o["price"]) * (1.0 - slip)
                elif t == "stop_loss" and r["l"] <= o["price"]:
                    fill = calc_stop_fill(r["o"], o["price"], stop_slip, prev_close, meta["limit_pct"])
                elif t == "close_sell":
                    fill = r["c"] * (1.0 - slip)
                if fill is None or fill <= 0:
                    continue

                if t in buy_types:
                    if risk_scale <= 0.0:
                        continue
                    if code in a["positions"]:
                        continue
                    if len(a["positions"]) >= MAX_POSITIONS:
                        continue
                    sector = str(meta.get("sector") or "")
                    if sector:
                        sec_cnt = sum(
                            1
                            for held_code, held_pos in a["positions"].items()
                            if str(_get_meta(held_code, uni, held_pos).get("sector") or "") == sector
                        )
                        if sec_cnt >= MAX_PER_SECTOR:
                            continue
                    buy_timing = "open" if (t == "open_buy" or r["o"] <= o["price"]) else "any"
                    if is_limit_blocked(r, meta["limit_pct"], "buy", timing=buy_timing, prev_close=prev_close):
                        continue
                    stop = o.get("stop")
                    if stop is not None:
                        stop_f = float(stop)
                        # FIX-04: never catch a falling knife gapping through stop
                        if r["o"] <= stop_f or fill <= stop_f * 1.005:
                            print(
                                f"PLAN_SKIP {code} gap/fill {fill:.3f} <= stop {stop_f:.3f} (o={r['o']:.3f})",
                                file=sys.stderr,
                            )
                            continue
                    min_lot = int(meta["min_lot"])
                    amt = min(float(o.get("amount") or 0), cur_nav_cap)
                    sh = int(amt / fill / min_lot) * min_lot
                    # FIX-12: volume participation cap (<= 5% of bar volume)
                    max_sh_vol = int((float(r["v"]) * MAX_VOL_PARTICIPATION) // min_lot) * min_lot
                    sh = min(sh, max_sh_vol)
                    # FIX-32: step down by min_lot when gross + fee slightly exceeds cash
                    while sh >= min_lot and (sh * fill + calc_buy_fee(sh * fill, today)) > a["cash"]:
                        sh -= min_lot
                    if sh < min_lot:
                        continue
                    gross = sh * fill
                    fee = calc_buy_fee(gross, today)
                    total_cost = gross + fee
                    if total_cost > a["cash"]:
                        continue
                    a["cash"] -= total_cost
                    hold_d = int(max(5, min(25, int(o.get("hold_days", 12)))))
                    intraday_entry = False if t == "open_buy" else bool(r["o"] > o["price"])
                    a["positions"][code] = {
                        "name": meta["name"],
                        "limit_pct": int(meta["limit_pct"]),
                        "min_lot": min_lot,
                        "sector": sector,
                        "shares": sh,
                        "cost": round(fill, 4),
                        "entry_fee": round(fee, 2),
                        "entry_date": today,
                        "days": 0,
                        "stop": round(float(stop), 3) if stop is not None else None,
                        "init_stop": round(float(stop), 3) if stop is not None else None,
                        "protected_1r": False,
                        "pending_exit": None,
                        "intraday_entry": intraday_entry,
                        "qfq_factor": 1.0,
                        "applied_adj": [],
                        "atr": round(float(r["atr"]), 4),
                        "highest": round(fill, 4),
                        "hold": hold_d,
                        "time_stop": o.get("time_stop"),
                        "pool_tag": meta.get("pool_tag", ""),
                        "note": o.get("note", ""),
                    }
                    executed.append({
                        "date": today, "code": code, "name": meta["name"], "side": "buy",
                        "shares": sh, "price": round(fill, 3), "gross": round(gross, 2),
                        "fee": round(fee, 2), "amount": round(total_cost, 2),
                        "pnl": 0.0, "note": o.get("note", ""), "type": t,
                    })
                else:
                    pos = a["positions"].get(code)
                    if not pos or pos.get("entry_date") == today:
                        continue
                    sell_timing = "close" if t == "close_sell" else "intraday"
                    if is_limit_blocked(r, meta["limit_pct"], "sell", timing=sell_timing, prev_close=prev_close):
                        continue
                    min_lot = int(meta["min_lot"])
                    if o.get("shares") in (None, "all"):
                        sh = int(pos["shares"])
                    else:
                        raw_sh = int(o["shares"])
                        if raw_sh <= 0:
                            print(f"PLAN_SKIP {code} invalid sell shares={raw_sh}", file=sys.stderr)
                            continue
                        sh = min(raw_sh, int(pos["shares"]))
                    if sh <= 0:
                        continue
                    rem_sh = int(pos["shares"]) - sh
                    if rem_sh > 0 and (rem_sh < min_lot or rem_sh % min_lot != 0):
                        print(
                            f"PLAN_SKIP {code} partial sell {sh} leaves odd-lot {rem_sh} (min_lot={min_lot})",
                            file=sys.stderr,
                        )
                        continue
                    qf = float(pos.get("qfq_factor", 1.0)) or 1.0
                    settle_px = fill / qf
                    gross = sh * settle_px
                    fee = calc_sell_fee(gross, today)
                    net_proceeds = gross - fee
                    entry_fee_share = pos.get("entry_fee", 0.0) * (sh / pos["shares"])
                    cost_basis = (pos["cost"] / qf) * sh
                    pnl = net_proceeds - (cost_basis + entry_fee_share)
                    a["cash"] += net_proceeds
                    executed.append({
                        "date": today, "code": code, "name": meta["name"], "side": "sell",
                        "shares": sh, "price": round(settle_px, 3), "gross": round(gross, 2),
                        "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                        "pnl": round(pnl, 2), "note": o.get("note", ""), "type": t,
                    })
                    pos["shares"] -= sh
                    pos["entry_fee"] = max(0.0, pos.get("entry_fee", 0.0) - entry_fee_share)
                    if pos["shares"] <= 0:
                        _update_consec(pnl)
                        del a["positions"][code]
            pid = str(plan.get("plan_id") or plan.get("date") or "")
            if pid and pid not in exec_plan_ids:
                exec_plan_ids.append(pid)

        # ---------- 2. Daily exit checks (NO lookahead on 1R; benchmark-day hold count, FIX-10) ----------
        bench_idx_map = {d: i for i, d in enumerate(bench_dates)}
        for code, pos in list(a["positions"].items()):
            ent_d = pos.get("entry_date")
            if ent_d in bench_idx_map and today in bench_idx_map:
                pos["days"] = max(0, bench_idx_map[today] - bench_idx_map[ent_d])
            elif ent_d != today:
                pos["days"] = int(pos.get("days", 0)) + 1
            else:
                pos["days"] = 0
            if code not in data:
                continue
            bar_idx, r = bar_at(data[code], today)
            if not r:
                continue
            prev_close = data[code][bar_idx - 1]["c"] if (bar_idx is not None and bar_idx > 0) else None
            meta = _get_meta(code, uni, pos)
            qf = float(pos.get("qfq_factor", 1.0)) or 1.0
            pos["last_close"] = round(r["c"], 3)
            if not is_bar_tradable(r):
                continue
            # T+1: cannot sell on entry day; record highest without pre-entry lookahead (FIX-10)
            if pos.get("entry_date") == today:
                hi_ref = r["c"] if pos.get("intraday_entry") else r["h"]
                pos["highest"] = round(max(float(pos.get("highest", pos["cost"])), hi_ref), 4)
                continue
            # pending_exit blocked at the open (e.g. limit-down): do not skip the rest of the day.
            # Allow an intraday stop-loss if the board reopens, and a close-price fallback when
            # the close is not limit-down. Never arm new 1R protection for a pending exit.
            if pos.get("pending_exit"):
                pe = str(pos.get("pending_exit"))
                stop_active = pos.get("stop")
                if (
                    stop_active
                    and r["l"] <= stop_active
                    and not is_limit_blocked(r, meta["limit_pct"], "sell", timing="intraday", prev_close=prev_close)
                ):
                    sh = pos["shares"]
                    fill = calc_stop_fill(r["o"], stop_active, stop_slip, prev_close, meta["limit_pct"])
                    settle_px = fill / qf
                    gross = sh * settle_px
                    fee = calc_sell_fee(gross, today)
                    net_proceeds = gross - fee
                    cost_basis = (pos["cost"] / qf) * sh
                    pnl = net_proceeds - (cost_basis + pos.get("entry_fee", 0.0))
                    a["cash"] += net_proceeds
                    executed.append({
                        "date": today, "code": code, "name": meta["name"], "side": "sell",
                        "shares": sh, "price": round(settle_px, 3), "gross": round(gross, 2),
                        "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                        "pnl": round(pnl, 2),
                        "note": ("止损单触发(1R保本)" if pos.get("protected_1r") else "止损单触发") + "·pending_exit跌停开板",
                        "type": "stop_loss",
                    })
                    _update_consec(pnl)
                    del a["positions"][code]
                    continue
                if not is_limit_blocked(r, meta["limit_pct"], "sell", timing="close", prev_close=prev_close):
                    sh = pos["shares"]
                    fill = r["c"] * (1.0 - slip)
                    settle_px = fill / qf
                    gross = sh * settle_px
                    fee = calc_sell_fee(gross, today)
                    net_proceeds = gross - fee
                    cost_basis = (pos["cost"] / qf) * sh
                    pnl = net_proceeds - (cost_basis + pos.get("entry_fee", 0.0))
                    a["cash"] += net_proceeds
                    note_txt = (
                        f"自适应持有到期({pos.get('hold', 12)}日)·开盘跌停收盘兜底"
                        if pe == "TIME_EXPIRY"
                        else f"{pe}·开盘未成交收盘兜底"
                    )
                    executed.append({
                        "date": today, "code": code, "name": meta["name"], "side": "sell",
                        "shares": sh, "price": round(settle_px, 3), "gross": round(gross, 2),
                        "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                        "pnl": round(pnl, 2), "note": note_txt,
                        "type": "close_sell",
                    })
                    _update_consec(pnl)
                    del a["positions"][code]
                    continue
                continue

            # (a) First check stop-loss active at start of day (from prior close)
            stop_active = pos.get("stop")
            if stop_active and r["l"] <= stop_active and not is_limit_blocked(r, meta["limit_pct"], "sell", timing="intraday", prev_close=prev_close):
                sh = pos["shares"]
                fill = calc_stop_fill(r["o"], stop_active, stop_slip, prev_close, meta["limit_pct"])
                settle_px = fill / qf
                gross = sh * settle_px
                fee = calc_sell_fee(gross, today)
                net_proceeds = gross - fee
                cost_basis = (pos["cost"] / qf) * sh
                pnl = net_proceeds - (cost_basis + pos.get("entry_fee", 0.0))
                a["cash"] += net_proceeds
                executed.append({
                    "date": today, "code": code, "name": meta["name"], "side": "sell",
                    "shares": sh, "price": round(settle_px, 3), "gross": round(gross, 2),
                    "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                    "pnl": round(pnl, 2), "note": "止损单触发(1R保本)" if pos.get("protected_1r") else "止损单触发",
                    "type": "stop_loss",
                })
                _update_consec(pnl)
                del a["positions"][code]
                continue

            # (b) Adaptive holding period expiration -> queue for next trading day OPEN (aligned with backtest.py, FIX-10)
            if pos["days"] >= int(pos.get("hold", 12)):
                pos["pending_exit"] = "TIME_EXPIRY"
                continue

            # (c) Time stop (if configured)
            ts = pos.get("time_stop")
            if ts and pos["days"] >= ts.get("day", 99) and r["c"] < ts.get("price", 0) and not is_limit_blocked(r, meta["limit_pct"], "sell", timing="close", prev_close=prev_close):
                sh = pos["shares"]
                fill = r["c"] * (1.0 - slip)
                settle_px = fill / qf
                gross = sh * settle_px
                fee = calc_sell_fee(gross, today)
                net_proceeds = gross - fee
                cost_basis = (pos["cost"] / qf) * sh
                pnl = net_proceeds - (cost_basis + pos.get("entry_fee", 0.0))
                a["cash"] += net_proceeds
                executed.append({
                    "date": today, "code": code, "name": meta["name"], "side": "sell",
                    "shares": sh, "price": round(settle_px, 3), "gross": round(gross, 2),
                    "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                    "pnl": round(pnl, 2), "note": "时间止损", "type": "close_sell",
                })
                _update_consec(pnl)
                del a["positions"][code]
                continue

            # (d) AFTER exit checks, update highest & arm 1R breakeven (cost * 1.004) for NEXT trading day
            if pos.get("init_stop") is not None:
                R = max(pos["cost"] - pos["init_stop"], pos["cost"] * 0.015)
                pos["highest"] = round(max(float(pos.get("highest", pos["cost"])), r["h"]), 4)
                if not pos.get("protected_1r") and pos["highest"] >= pos["cost"] + R:
                    ns = round(pos["cost"] * BREAKEVEN_BUF, 3)
                    if ns > (pos.get("stop") or 0):
                        pos["stop"] = ns
                        pos["protected_1r"] = True

    # ---------- 3. Valuation & NAV ----------
    mv = 0.0
    pos_rows: list[dict[str, Any]] = []
    for code, pos in a["positions"].items():
        meta = _get_meta(code, uni, pos)
        qf = float(pos.get("qfq_factor", 1.0)) or 1.0
        _, r = bar_at(data[code], today) if code in data else (None, None)
        c = r["c"] if r else float(pos.get("last_close", pos["cost"]))
        eff_c = c / qf
        val = pos["shares"] * eff_c
        mv += val
        pos_rows.append({
            "code": code, "name": meta["name"], "shares": pos["shares"],
            "cost": round(pos["cost"], 3), "close": round(c, 3),
            "pnl_pct": round((c / pos["cost"] - 1) * 100, 2) if pos["cost"] > 0 else 0.0,
            "mv": round(val, 2), "days": pos.get("days", 0), "hold": pos.get("hold", 12),
            "stop": pos.get("stop"), "init_stop": pos.get("init_stop"),
            "protected_1r": bool(pos.get("protected_1r", False)),
            "pool_tag": pos.get("pool_tag") or meta.get("pool_tag", ""),
            "note": pos.get("note", ""),
        })

    nav = round(a["cash"] + mv, 2)
    a["cash"] = round(a["cash"], 2)
    a["nav"] = nav
    peak_nav = round(max(float(a.get("peak_nav", INIT_CASH)), nav), 2)
    a["peak_nav"] = peak_nav
    a["drawdown_pct"] = round((nav / peak_nav - 1.0) * 100.0, 2) if peak_nav > 0 else 0.0
    a["consec_losses"] = int(a.get("consec_losses", 0))
    a["last_date"] = today
    save_account(a)

    # Update nav.csv idempotently
    hist: dict[str, dict[str, Any]] = {}
    if NAV_PATH.exists():
        with open(NAV_PATH, encoding="utf-8") as fp:
            for row in csv.DictReader(fp):
                hist[row["date"]] = row
    hist[today] = {"date": today, "nav": nav, "cash": a["cash"], "mv": round(mv, 2)}
    import io as _io
    buf = _io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["date", "nav", "cash", "mv"])
    for k in sorted(hist):
        w.writerow([hist[k]["date"], hist[k]["nav"], hist[k]["cash"], hist[k]["mv"]])
    atomic_write_text(NAV_PATH, buf.getvalue(), encoding="utf-8", newline="")

    if executed and not already_processed:
        with open(TRADES_PATH, "a", encoding="utf-8") as fp:
            for e in executed:
                fp.write(json.dumps(e, ensure_ascii=False, allow_nan=False) + "\n")

    # ---------- 4. Snapshot + Shadows (reuse scan_v6 output) ----------
    scan = _load_scan(today)
    regime = scan.get("benchmark") or build_benchmark_regime(bench, today)[0]
    breadth = scan.get("breadth_4line") or {}
    sigs = scan.get("signals") or []
    shadows = scan.get("shadows") or []
    gps = scan.get("golden_pits") or []

    S = [f"# 威科夫 v6 盘面快照 {today}", "", "## 指数与择时", ""]
    if regime.get("available"):
        S.append(
            f"- {regime['code']} 收 {regime['close']} ({regime['chg_pct']:+.2f}%) "
            f"MA20 {regime['ma20']} MA60 {regime['ma60']} MA200 {regime['ma200']}"
        )
        S.append(f"- 大盘背景：{regime['regime_label']}（仓位系数 {regime.get('regime_slot_scale', 1.0)}x）")
    if breadth:
        db5 = breadth.get("delta_b5")
        db5_txt = f"{db5:+d}" if isinstance(db5, (int, float)) else "-"
        S.append(
            f"- 四线宽度（HS300）：Pos1={breadth.get('pos1')} Pos2={breadth.get('pos2')} "
            f"Pos3={breadth.get('pos3')} Pos4={breadth.get('pos4')} | 比值={breadth.get('breadth_ratio')} "
            f"5日Δ={db5_txt} | {breadth.get('label')}"
        )

    S += ["", "## 今日 v6 通过信号（DistVeto + RS）", ""]
    if sigs:
        S += [f"- {x['name']}（{x['code']} · {x['pool_tag']}）{x['signal']} 持有{x['hold_days']}日 量比{x['vr']}" for x in sigs]
    else:
        S.append(f"无通过信号（拦截 {scan.get('vetoed_count', 0)} 只）")

    if gps:
        S += ["", "## 地量黄金坑影子（M2d，不交易仅观察）", ""]
        S += [f"- {x['name']}（{x['code']}）收{x['close']} 量比{x['vr']}" for x in gps[:10]]

    S += ["", "## 账户", "", f"- 净值 {nav:,.2f}（{nav/INIT_CASH*100-100:+.2f}%）现金 {a['cash']:,.2f} 持仓 {len(a['positions'])}/{MAX_POSITIONS} 只"]
    atomic_write_text(SNAP_DIR / f"{today}.md", "\n".join(S) + "\n", encoding="utf-8")

    if shadows:
        seen = set()
        if SHADOWS_PATH.exists():
            with open(SHADOWS_PATH, encoding="utf-8") as fp:
                for line in fp:
                    if line.strip():
                        d = json.loads(line)
                        seen.add((d["date"], d["code"]))
        with open(SHADOWS_PATH, "a", encoding="utf-8") as fp:
            for x in shadows:
                if (x["date"], x["code"]) not in seen:
                    fp.write(json.dumps(x, ensure_ascii=False, allow_nan=False) + "\n")

    state = {
        "version": "v6",
        "date": today,
        "updated_at": sh_timestamp(),
        "idempotent_skip": already_processed,
        "init_cash": INIT_CASH,
        "max_positions": MAX_POSITIONS,
        "regime_slot_scale": regime.get("regime_slot_scale", 1.0),
        "nav": nav,
        "return_pct": round(nav / INIT_CASH * 100 - 100, 2),
        "cash": a["cash"],
        "market_value": round(mv, 2),
        "position_count": len(pos_rows),
        "positions": pos_rows,
        "executed_today": executed,
        "benchmark": regime,
        "breadth_4line": breadth,
    }
    atomic_write_json(STATE_PATH, state, ensure_ascii=False, indent=2)

    print(
        f"【模拟盘 v6 {today}】净值 {nav:,.2f}（{state['return_pct']:+.2f}%） "
        f"现金 {a['cash']:,.2f} 持仓 {len(pos_rows)}/{MAX_POSITIONS} 只 "
        f"今日成交 {len(executed)} 笔"
    )
    return state


def run(target_date: str | None = None, force: bool = False, init_only: bool = False) -> dict[str, Any]:
    SIM_DIR.mkdir(parents=True, exist_ok=True)
    PLANS_DIR.mkdir(parents=True, exist_ok=True)
    SNAP_DIR.mkdir(parents=True, exist_ok=True)

    if init_only:
        a = {"cash": INIT_CASH, "positions": {}, "init_date": None, "last_date": None, "nav": INIT_CASH}
        save_account(a)
        print("init ok")
        return a

    uni = universe_map()
    bench = benchmark_code()
    bench_rows = read_csv_bars(bench, drop_intraday=True)
    if not bench_rows:
        raise RuntimeError(f"Benchmark {bench} missing in data/market/")
    bench_dates = [r["date"] for r in bench_rows]
    today = target_date or bench_dates[-1]
    if today not in bench_dates:
        raise RuntimeError(f"Target date {today} not found in {bench} data (latest={bench_dates[-1]})")

    a = load_account()
    last_dt = a.get("last_date")
    # FIX-26: forbid silently rewinding account.last_date into the past
    if last_dt and today < last_dt and not force:
        raise ValueError(f"Refusing backward date {today} < account.last_date {last_dt}")

    status = load_status()
    adj_map = load_qfq_adjustments()

    # FIX-06: sequentially catch up missed trading days when last_date < today
    if last_dt and today > last_dt and not force:
        missed = [d for d in bench_dates if last_dt < d <= today]
        state: dict[str, Any] = {}
        for d in missed:
            state = _run_one_day(d, uni, bench, bench_dates, force=False, status=status, adj_map=adj_map)
        return state

    return _run_one_day(today, uni, bench, bench_dates, force=force, status=status, adj_map=adj_map)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Wyckoff v6 daily paper trading engine")
    ap.add_argument("--date", default=None, help="Target trading date YYYY-MM-DD")
    ap.add_argument("--force", action="store_true", help="Force rerun from pre-day checkpoint")
    ap.add_argument("--init", dest="init_only", action="store_true", help="Initialize empty account")
    args = ap.parse_args()
    run(target_date=args.date, force=args.force, init_only=args.init_only)

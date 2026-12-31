#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""威科夫 v6.2 次级全信号模拟盘（Uncapped Shadow Signal Book）。

与 100 万主模拟盘物理隔离，产出仅写入 data/wyckoff/paper_shadow/：
- open_positions.json：未平仓单与 last_date 幂等状态；
- closed_trades.jsonl：已平仓闭环样本（含主盘对照、排序、regime、5m 体检等归因标签）；
- summary.json：前瞻诊断聚合；
- checkpoints/{date}.pre.json：--force 回滚重跑与断更顺序补跑。

口径：
- passed / vetoed 双轨道独立，每笔固定名义本金 NOMINAL_PER_TRADE = 100,000 元；
- 不限总现金、不限持仓数、不做行业/回撤/大盘缩放（仍保留一字涨停/跌停拦截与 5% 成交量参与率上限）；
- 同一 track 内同 code 未平仓时不重复开仓；trade_id = "{track}:{signal_date}:{code}"；
- 所有撮合与风控纯函数统一调用 src/wyckoff/sim_core.py，不复制粘贴公式。
"""
from __future__ import annotations

import argparse
import copy
import json
import statistics
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common.json_utils import atomic_write_json, atomic_write_text
from src.common.market_data import benchmark_code, load_qfq_adjustments, read_csv_bars, universe_map
from src.common.tz import sh_timestamp
from src.wyckoff.paper_trade import (
    MAX_PER_SECTOR as MAIN_MAX_PER_SECTOR,
    MAX_POSITIONS as MAIN_MAX_POSITIONS,
    compute_risk_scale,
)
from src.wyckoff.sim_core import (
    BREAKEVEN_BUF,
    MAX_VOL_PARTICIPATION,
    SLIPPAGE_BPS,
    STOP_SLIPPAGE_BPS,
    apply_qfq_adjustments,
    bar_at,
    calc_buy_settlement,
    calc_limit_buy_fill,
    calc_sell_settlement,
    daily_stop_fill,
    entry_gaps_through_stop,
    expiry_due,
    get_stock_meta,
    is_bar_tradable,
    is_limit_blocked,
    open_exit_fill,
    pending_exit_fallback,
    record_entry_day_high,
    size_buy_shares,
    update_highest_and_arm_1r,
    update_position_days,
)

VERSION = "v6.2-shadow"
NOMINAL_PER_TRADE = 100_000.0
TRACKS = ("passed", "vetoed")
VETO_REASON_PRIORITY = ["DistVeto", "60日RS弱势", "其他"]
INTRADAY_BUCKETS = ["健康推升", "中性震荡", "冲高分歧", "尾盘突袭", "未命中", "其他"]

SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper_shadow"
OPEN_PATH = SIM_DIR / "open_positions.json"
CLOSED_PATH = SIM_DIR / "closed_trades.jsonl"
SUMMARY_PATH = SIM_DIR / "summary.json"
CHECKPOINTS_DIR = SIM_DIR / "checkpoints"
SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans"
INTRADAY_DIR = REPO_ROOT / "data" / "wyckoff" / "intraday_audit"
MAIN_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
MAIN_PLANS_DIR = MAIN_DIR / "plans"
MAIN_CKPT_DIR = MAIN_DIR / "checkpoints"
MAIN_TRADES_PATH = MAIN_DIR / "trades.jsonl"


# ---------------------------------------------------------------------------
# Basic IO
# ---------------------------------------------------------------------------
def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return default


def _new_state() -> dict[str, Any]:
    return {"version": VERSION, "last_date": None, "updated_at": None, "positions": {}}


def _load_state() -> dict[str, Any]:
    state = _read_json(OPEN_PATH, None)
    if not isinstance(state, dict):
        return _new_state()
    state.setdefault("version", VERSION)
    state.setdefault("last_date", None)
    state.setdefault("updated_at", None)
    if not isinstance(state.get("positions"), dict):
        state["positions"] = {}
    return state


def _save_state(state: dict[str, Any]) -> None:
    atomic_write_json(OPEN_PATH, state, ensure_ascii=False, indent=2)


def _load_closed() -> list[dict[str, Any]]:
    if not CLOSED_PATH.exists():
        return []
    out: list[dict[str, Any]] = []
    with open(CLOSED_PATH, encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _write_closed(records: list[dict[str, Any]]) -> None:
    text = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False) + "\n" for r in records)
    atomic_write_text(CLOSED_PATH, text, encoding="utf-8")


def _append_closed(records: list[dict[str, Any]]) -> None:
    if not records:
        return
    CLOSED_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(CLOSED_PATH, "a", encoding="utf-8") as fp:
        for rec in records:
            fp.write(json.dumps(rec, ensure_ascii=False, allow_nan=False) + "\n")


def _load_scan(signal_date: str | None) -> dict[str, Any]:
    if not signal_date:
        return {}
    p = SCANS_DIR / f"{signal_date}.json"
    if p.exists():
        return _read_json(p, {}) or {}
    latest = SCANS_DIR / "latest.json"
    obj = _read_json(latest, {}) or {}
    return obj if obj.get("date") == signal_date else {}


def _load_intraday_buckets(signal_date: str | None) -> dict[str, str]:
    if not signal_date:
        return {}
    p = INTRADAY_DIR / f"{signal_date}.json"
    obj = _read_json(p, None)
    if not isinstance(obj, dict):
        return {}
    items = obj.get("items") or {}
    pairs = items.items() if isinstance(items, dict) else ((x.get("code"), x) for x in items if isinstance(x, dict))
    out: dict[str, str] = {}
    for key, item in pairs:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or key or "")
        badge = item.get("badge") or item.get("bucket")
        if code and badge:
            out[code] = str(badge)
    return out


def _load_main_trades() -> list[dict[str, Any]]:
    if not MAIN_TRADES_PATH.exists():
        return []
    out: list[dict[str, Any]] = []
    with open(MAIN_TRADES_PATH, encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def _load_main_account_before(entry_date: str) -> dict[str, Any] | None:
    obj = _read_json(MAIN_CKPT_DIR / f"{entry_date}.pre.json", None)
    return obj if isinstance(obj, dict) else None


# ---------------------------------------------------------------------------
# Entry order / main-book attribution
# ---------------------------------------------------------------------------
def calc_entry_order(signal: dict[str, Any]) -> dict[str, Any]:
    """Same limit price / structural stop / hold_days formula as plan_gen.py."""
    price = round(float(signal["close"]) * 1.005, 2)
    low_3d = float(signal.get("low_3d") or float(signal["close"]) * 0.95)
    atr = float(signal.get("atr") or float(signal["close"]) * 0.03)
    struct_stop = float(signal.get("struct_stop") or (low_3d - 0.25 * atr))
    if struct_stop >= price * 0.99:
        stop = round(price * 0.94, 2)
    else:
        stop = round(max(price * 0.90, struct_stop), 2)
    if stop >= price:
        stop = round(price * 0.94, 2)
    hold_days = int(max(5, min(25, int(signal.get("hold_days", 12)))))
    return {"price": price, "stop": stop, "hold_days": hold_days}


def _sector_for(code: str, pos: dict[str, Any] | None, uni: dict[str, Any], signal: dict[str, Any] | None = None) -> str:
    return str(
        (pos or {}).get("sector")
        or (uni.get(code) or {}).get("sector")
        or (signal or {}).get("sector")
        or ""
    ).strip()


def classify_main_action(
    track: str,
    signal: dict[str, Any],
    signal_date: str,
    entry_date: str,
    main_plan: dict[str, Any] | None,
    main_account_before: dict[str, Any] | None,
    main_trades_on_entry: list[dict[str, Any]],
    uni: dict[str, Any],
) -> tuple[bool, str]:
    """Classify whether/how the main book took the signal.

    Order: vetoed -> taken -> planned-but-unfilled -> already held -> full slots ->
    drawdown pause -> sector cap -> cash short / other.
    """
    code = str(signal.get("code") or "")
    if track == "vetoed":
        return False, "vetoed"
    if any(t.get("code") == code and t.get("side") == "buy" for t in main_trades_on_entry):
        return True, "taken"
    orders = list((main_plan or {}).get("orders") or [])
    if any(o.get("code") == code for o in orders):
        return False, "unfilled"
    if not isinstance(main_account_before, dict):
        gate = str((main_plan or {}).get("gate") or "")
        if "熔断" in gate:
            return False, "dd_pause"
        if "仓位上限" in gate:
            return False, "full_slots"
        return False, "unfilled"
    positions = main_account_before.get("positions") or {}
    if code in positions:
        return False, "already_held"
    if len(positions) >= MAIN_MAX_POSITIONS:
        return False, "full_slots"
    regime_scale = float((main_plan or {}).get("regime_slot_scale", 1.0))
    risk_scale = compute_risk_scale(main_account_before, regime_scale)
    if risk_scale <= 0.0:
        return False, "dd_pause"
    sector = _sector_for(code, None, uni, signal)
    if sector:
        sec_cnt = sum(
            1
            for held_code, held_pos in positions.items()
            if _sector_for(str(held_code), held_pos if isinstance(held_pos, dict) else {}, uni) == sector
        )
        if sec_cnt >= MAIN_MAX_PER_SECTOR:
            return False, "sector_cap"
    slots = max(0, MAIN_MAX_POSITIONS - len(positions))
    if slots <= 0:
        return False, "full_slots"
    if len(orders) >= slots:
        return False, "full_slots"
    order = calc_entry_order(signal)
    min_lot = int((uni.get(code) or {}).get("min_lot") or (200 if code.startswith("sh688") else 100))
    cash = float(main_account_before.get("cash", 0.0))
    nav = float(main_account_before.get("nav", cash))
    base_slot = nav * 0.20 * risk_scale
    spent = sum(float(o.get("amount") or 0.0) for o in orders)
    remaining_cash = cash * 0.995 - spent
    if remaining_cash < order["price"] * min_lot or min(base_slot, remaining_cash) < order["price"] * min_lot:
        return False, "cash_short"
    return False, "unfilled"


def _rank_map(scan: dict[str, Any]) -> dict[str, int]:
    passed = sorted(
        list(scan.get("signals") or []),
        key=lambda x: (-float(x.get("score") or 0.0), str(x.get("code") or "")),
    )
    return {str(s.get("code")): i + 1 for i, s in enumerate(passed)}


def _primary_veto_reason(reasons: list[Any]) -> str:
    texts = [str(x) for x in (reasons or [])]
    if any("派发" in r or "DistVeto" in r for r in texts):
        return "DistVeto"
    if any("RS" in r or "弱势" in r for r in texts):
        return "60日RS弱势"
    return "其他"


# ---------------------------------------------------------------------------
# Position closing
# ---------------------------------------------------------------------------
def _close_position(
    state: dict[str, Any],
    trade_id: str,
    today: str,
    fill: float,
    exit_reason: str,
    exit_note: str = "",
) -> dict[str, Any]:
    pos = state["positions"].pop(trade_id)
    qf = float(pos.get("qfq_factor", 1.0)) or 1.0
    sh = int(pos.get("shares", 0))
    st = calc_sell_settlement(pos, sh, fill, qf, today)
    net_pnl = round(float(st["pnl"]), 2)
    gross_pnl = round(float(st["gross"] - st["cost_basis"]), 2)
    entry_price = float(pos.get("entry_price", pos.get("cost", 0.0)))
    entry_notional = entry_price * sh
    pnl_pct = round(net_pnl / entry_notional * 100.0, 4) if entry_notional > 0 else 0.0
    risk_amount = float(pos.get("initial_risk_amount") or 0.0)
    r_multiple = round(net_pnl / risk_amount, 4) if risk_amount > 0 else None
    rec = {
        "trade_id": pos.get("trade_id", trade_id),
        "track": pos.get("track", ""),
        "signal_date": pos.get("signal_date", ""),
        "entry_date": pos.get("entry_date", ""),
        "exit_date": today,
        "code": pos.get("code", ""),
        "name": pos.get("name", ""),
        "pool_tag": pos.get("pool_tag", ""),
        "sector": pos.get("sector", ""),
        "signal_type": pos.get("signal_type", ""),
        "shares": sh,
        "entry_price": round(entry_price, 3),
        "init_stop": round(float(pos.get("entry_init_stop", pos.get("init_stop", 0.0))), 3),
        "exit_price": round(float(st["settle_px"]), 3),
        "exit_reason": exit_reason,
        "exit_note": exit_note,
        "days_held": int(pos.get("days", 0)),
        "hold_days": int(pos.get("hold", 12)),
        "protected_1r": bool(pos.get("protected_1r", False)),
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "pnl_pct": pnl_pct,
        "r_multiple": r_multiple,
        "was_taken_by_main": bool(pos.get("was_taken_by_main", False)),
        "main_block_reason": pos.get("main_block_reason", ""),
        "score": pos.get("score"),
        "slot_rank": pos.get("slot_rank"),
        "veto_reasons": list(pos.get("veto_reasons") or []),
        "regime_label": pos.get("regime_label", ""),
        "hs300_above_ma60": bool(pos.get("hs300_above_ma60", False)),
        "above_ma60": bool(pos.get("above_ma60", False)),
        "dist_to_ma60_pct": pos.get("dist_to_ma60_pct"),
        "rs_down_60_pct": pos.get("rs_down_60_pct"),
        "rv20_pct": pos.get("rv20_pct"),
        "intraday_bucket": pos.get("intraday_bucket"),
    }
    return rec


# ---------------------------------------------------------------------------
# One trading day
# ---------------------------------------------------------------------------
def _process_day(
    state: dict[str, Any],
    today: str,
    prev_date: str | None,
    bench_dates: list[str],
    uni: dict[str, Any],
    all_main_trades: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    state.setdefault("positions", {})
    slip = SLIPPAGE_BPS / 10000.0
    stop_slip = STOP_SLIPPAGE_BPS / 10000.0
    closed_new: list[dict[str, Any]] = []

    # Delayed intraday-bucket backfill for existing open positions.
    bucket_cache: dict[str, dict[str, str]] = {}
    for pos in state["positions"].values():
        if pos.get("intraday_bucket") is not None:
            continue
        sd = str(pos.get("signal_date") or "")
        buckets = bucket_cache.setdefault(sd, _load_intraday_buckets(sd))
        badge = buckets.get(str(pos.get("code") or ""))
        if badge:
            pos["intraday_bucket"] = badge

    scan = _load_scan(prev_date)
    passed = list(scan.get("signals") or [])
    vetoed = list(scan.get("vetoed_signals") or [])
    rank = _rank_map(scan)
    passed_buckets = bucket_cache.setdefault(str(prev_date or ""), _load_intraday_buckets(prev_date))
    benchmark = scan.get("benchmark") or {}
    regime_label = str(benchmark.get("regime_label") or "")
    hs300_above_ma60 = bool(benchmark.get("above_ma60", False))

    orders: list[dict[str, Any]] = []
    for track, sigs in (("passed", passed), ("vetoed", vetoed)):
        for sig in sigs:
            code = str(sig.get("code") or "")
            if not code:
                continue
            calc = calc_entry_order(sig)
            orders.append({
                "track": track,
                "signal": sig,
                "code": code,
                "price": calc["price"],
                "stop": calc["stop"],
                "hold_days": calc["hold_days"],
            })

    adj_map = load_qfq_adjustments()
    if adj_map:
        apply_qfq_adjustments(state, {"date": prev_date, "orders": orders}, today, adj_map)

    code_set = {str(p.get("code")) for p in state["positions"].values() if p.get("code")}
    code_set.update(o["code"] for o in orders)
    data: dict[str, list[dict[str, Any]]] = {}
    for code in sorted(code_set):
        rows = read_csv_bars(code, drop_intraday=True)
        if rows:
            data[code] = rows

    # ---------- 0. Pending exits at today's open ----------
    for trade_id, pos in list(state["positions"].items()):
        if not pos.get("pending_exit") or pos.get("entry_date") == today:
            continue
        code = str(pos.get("code") or "")
        rows = data.get(code)
        if not rows:
            continue
        bar_idx, r = bar_at(rows, today)
        if not r or not is_bar_tradable(r):
            continue
        prev_close = rows[bar_idx - 1]["c"] if (bar_idx is not None and bar_idx > 0) else None
        meta = get_stock_meta(code, uni, pos)
        fill = open_exit_fill(r, prev_close, meta["limit_pct"], slip)
        if fill is None:
            continue
        pe = str(pos.get("pending_exit"))
        closed_new.append(_close_position(state, trade_id, today, fill, pe, "open_sell"))

    # ---------- 1. Open new signals from yesterday's scan ----------
    main_plan = _read_json(MAIN_PLANS_DIR / f"{prev_date}.json", {}) or {} if prev_date else {}
    main_account_before = _load_main_account_before(today)
    main_trades_today = [t for t in all_main_trades if t.get("date") == today and t.get("side") == "buy"]
    for order in orders:
        track = order["track"]
        code = order["code"]
        sig = order["signal"]
        if any(
            p.get("track") == track and p.get("code") == code
            for p in state["positions"].values()
        ):
            continue
        rows = data.get(code)
        if not rows:
            continue
        bar_idx, r = bar_at(rows, today)
        if not r or not is_bar_tradable(r):
            continue
        prev_close = rows[bar_idx - 1]["c"] if (bar_idx is not None and bar_idx > 0) else None
        meta = get_stock_meta(code, uni, None)
        fill = calc_limit_buy_fill(r, order["price"], slip)
        if fill is None or fill <= 0:
            continue
        buy_timing = "open" if float(r["o"]) <= float(order["price"]) else "any"
        if is_limit_blocked(r, meta["limit_pct"], "buy", timing=buy_timing, prev_close=prev_close):
            continue
        if entry_gaps_through_stop(r, fill, order["stop"]):
            continue
        min_lot = int(meta.get("min_lot") or (200 if code.startswith("sh688") else 100))
        sh = size_buy_shares(
            NOMINAL_PER_TRADE, fill, min_lot, float(r["v"]),
            cash_available=None, trade_date=today,
            participation=MAX_VOL_PARTICIPATION,
        )
        if sh < min_lot:
            continue
        buy = calc_buy_settlement(sh, fill, today)
        was_taken, main_reason = classify_main_action(
            track, sig, str(prev_date or ""), today, main_plan, main_account_before, main_trades_today, uni
        )
        entry_price = round(fill, 3)
        entry_init_stop = round(float(order["stop"]), 3)
        initial_risk_amount = round(sh * max(entry_price - entry_init_stop, entry_price * 0.015), 4)
        ma60 = sig.get("ma60")
        above_ma60 = bool(ma60 and float(sig["close"]) >= float(ma60))
        dist_to_ma60 = round((float(sig["close"]) / float(ma60) - 1.0) * 100.0, 2) if ma60 else None
        trade_id = f"{track}:{prev_date}:{code}"
        state["positions"][trade_id] = {
            "trade_id": trade_id,
            "track": track,
            "signal_date": str(prev_date or ""),
            "entry_date": today,
            "code": code,
            "name": str(sig.get("name") or meta.get("name") or code),
            "pool_tag": str(sig.get("pool_tag") or meta.get("pool_tag") or ""),
            "sector": str(meta.get("sector") or ""),
            "signal_type": str(sig.get("signal") or ""),
            "shares": int(sh),
            "entry_price": entry_price,
            "entry_init_stop": entry_init_stop,
            "initial_risk_amount": initial_risk_amount,
            "cost": round(fill, 4),
            "entry_fee": round(float(buy["fee"]), 2),
            "init_stop": entry_init_stop,
            "stop": entry_init_stop,
            "limit_pct": int(meta["limit_pct"]),
            "min_lot": min_lot,
            "intraday_entry": bool(float(r["o"]) > float(order["price"])),
            "days": 0,
            "hold": int(order["hold_days"]),
            "protected_1r": False,
            "highest": round(fill, 4),
            "pending_exit": None,
            "qfq_factor": 1.0,
            "applied_adj": [],
            "atr": round(float(sig.get("atr") or 0.0), 4),
            "time_stop": None,
            "note": str(sig.get("signal") or ""),
            "was_taken_by_main": bool(was_taken),
            "main_block_reason": main_reason,
            "score": sig.get("score"),
            "slot_rank": rank.get(code) if track == "passed" else None,
            "veto_reasons": list(sig.get("veto_reasons") or []) if track == "vetoed" else [],
            "regime_label": regime_label,
            "hs300_above_ma60": hs300_above_ma60,
            "above_ma60": above_ma60,
            "dist_to_ma60_pct": dist_to_ma60,
            "rs_down_60_pct": sig.get("rs_down_60_pct"),
            "rv20_pct": sig.get("rv20_pct"),
            "intraday_bucket": passed_buckets.get(code),
        }

    # ---------- 2. Daily exit checks (zero lookahead) ----------
    bench_idx_map = {d: i for i, d in enumerate(bench_dates)}
    for trade_id, pos in list(state["positions"].items()):
        update_position_days(pos, today, bench_idx_map)
        code = str(pos.get("code") or "")
        rows = data.get(code)
        if not rows:
            continue
        bar_idx, r = bar_at(rows, today)
        if not r:
            continue
        prev_close = rows[bar_idx - 1]["c"] if (bar_idx is not None and bar_idx > 0) else None
        meta = get_stock_meta(code, uni, pos)
        qf = float(pos.get("qfq_factor", 1.0)) or 1.0
        pos["last_close"] = round(float(r["c"]), 3)
        if not is_bar_tradable(r):
            continue
        if pos.get("entry_date") == today:
            record_entry_day_high(pos, r)
            continue
        if pos.get("pending_exit"):
            pe = str(pos.get("pending_exit"))
            action, fill, suffix = pending_exit_fallback(
                pos, r, prev_close, meta["limit_pct"], slip, stop_slip
            )
            if action is None or fill is None:
                continue
            if action == "stop_loss":
                reason = "STOP_LOSS"
                note_txt = ("止损单触发(1R保本)" if pos.get("protected_1r") else "止损单触发") + "·" + suffix
            else:
                reason = "TIME_EXPIRY_CLOSE_FALLBACK" if pe == "TIME_EXPIRY" else f"{pe}_CLOSE_FALLBACK"
                note_txt = suffix
            closed_new.append(_close_position(state, trade_id, today, fill, reason, note_txt))
            continue
        stop_fill = daily_stop_fill(pos, r, prev_close, meta["limit_pct"], stop_slip)
        if stop_fill is not None:
            note_txt = "止损单触发(1R保本)" if pos.get("protected_1r") else "止损单触发"
            closed_new.append(_close_position(state, trade_id, today, stop_fill, "STOP_LOSS", note_txt))
            continue
        if expiry_due(pos):
            pos["pending_exit"] = "TIME_EXPIRY"
            continue
        update_highest_and_arm_1r(pos, r, breakeven_buf=BREAKEVEN_BUF)

    return closed_new


# ---------------------------------------------------------------------------
# Summary aggregation
# ---------------------------------------------------------------------------
def _metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    if n == 0:
        return {
            "n": 0, "win_rate": None, "avg_pnl_pct": None, "avg_r": None,
            "profit_factor": None, "median_pnl_pct": None,
        }
    pnls = [float(r.get("net_pnl") or 0.0) for r in records]
    pcts = [float(r.get("pnl_pct") or 0.0) for r in records]
    r_vals = [float(r["r_multiple"]) for r in records if r.get("r_multiple") is not None]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    if losses:
        pf = round(sum(wins) / abs(sum(losses)), 4) if sum(wins) > 0 else 0.0
    else:
        pf = None
    return {
        "n": n,
        "win_rate": round(len(wins) / n * 100.0, 2),
        "avg_pnl_pct": round(statistics.mean(pcts), 4),
        "avg_r": round(statistics.mean(r_vals), 4) if r_vals else None,
        "profit_factor": pf,
        "median_pnl_pct": round(statistics.median(pcts), 4),
    }


def _build_summary(state: dict[str, Any], closed: list[dict[str, Any]], last_date: str | None) -> dict[str, Any]:
    passed = [r for r in closed if r.get("track") == "passed"]
    vetoed = [r for r in closed if r.get("track") == "vetoed"]
    veto_by_reason: dict[str, Any] = {}
    for reason in VETO_REASON_PRIORITY:
        veto_by_reason[reason] = _metrics([r for r in vetoed if _primary_veto_reason(r.get("veto_reasons") or []) == reason])

    taken = [r for r in passed if r.get("was_taken_by_main")]
    not_taken = [r for r in passed if not r.get("was_taken_by_main")]

    bucket_groups: dict[str, Any] = {}
    for key in INTRADAY_BUCKETS:
        if key == "未命中":
            bucket_groups[key] = _metrics([r for r in closed if r.get("intraday_bucket") is None])
        elif key == "其他":
            bucket_groups[key] = _metrics([
                r for r in closed
                if r.get("intraday_bucket") not in (None, "健康推升", "中性震荡", "冲高分歧", "尾盘突袭")
            ])
        else:
            bucket_groups[key] = _metrics([r for r in closed if r.get("intraday_bucket") == key])

    return {
        "version": VERSION,
        "generated_at": sh_timestamp(),
        "last_date": last_date,
        "open_positions_count": len(state.get("positions") or {}),
        "closed_trades_count": len(closed),
        "metric_definitions": {
            "win_rate": "已平仓样本中 net_pnl > 0 的百分比（0–100）",
            "avg_pnl_pct": "pnl_pct 均值；pnl_pct = net_pnl / (entry_price * shares) * 100",
            "avg_r": "r_multiple 均值；r_multiple = net_pnl / 初始风险额（初始风险额在开仓时冻结）",
            "profit_factor": "盈利样本净收益之和 / 亏损样本净亏损绝对值之和；无亏损样本时为 null",
            "median_pnl_pct": "pnl_pct 中位数",
        },
        "veto_reason_priority": VETO_REASON_PRIORITY,
        "veto_reason_mapping": {
            "DistVeto": "含“派发状态机RHS”或 DistVeto",
            "60日RS弱势": "含“60日RS弱势”",
            "其他": "其余 veto_reasons（含“窄幅巨量滞涨”等）",
        },
        "groups": {
            "by_track": {
                "passed": _metrics(passed),
                "vetoed": _metrics(vetoed),
                "vetoed_by_primary_reason": veto_by_reason,
            },
            "by_main_sort": {
                "passed_taken_by_main": _metrics(taken),
                "passed_not_taken_by_main": _metrics(not_taken),
            },
            "by_intraday_bucket": bucket_groups,
            "by_market_regime": {
                "hs300_above_ma60": _metrics([r for r in closed if r.get("hs300_above_ma60")]),
                "hs300_below_ma60": _metrics([r for r in closed if not r.get("hs300_above_ma60")]),
            },
            "by_stock_ma60": {
                "above_ma60": _metrics([r for r in closed if r.get("above_ma60")]),
                "below_ma60": _metrics([r for r in closed if not r.get("above_ma60")]),
            },
        },
    }


def _write_summary(state: dict[str, Any], closed: list[dict[str, Any]], last_date: str | None) -> dict[str, Any]:
    summary = _build_summary(state, closed, last_date)
    atomic_write_json(SUMMARY_PATH, summary, ensure_ascii=False, indent=2)
    return summary


def _backfill_closed_buckets(closed: list[dict[str, Any]]) -> bool:
    cache: dict[str, dict[str, str]] = {}
    changed = False
    for rec in closed:
        if rec.get("intraday_bucket") is not None:
            continue
        sd = str(rec.get("signal_date") or "")
        buckets = cache.setdefault(sd, _load_intraday_buckets(sd))
        badge = buckets.get(str(rec.get("code") or ""))
        if badge:
            rec["intraday_bucket"] = badge
            changed = True
    return changed


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def run(target_date: str | None = None, force: bool = False, backfill: bool = False) -> dict[str, Any]:
    SIM_DIR.mkdir(parents=True, exist_ok=True)
    CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)
    if not CLOSED_PATH.exists():
        atomic_write_text(CLOSED_PATH, "", encoding="utf-8")
    bench = benchmark_code()
    bench_rows = read_csv_bars(bench, drop_intraday=True)
    if not bench_rows:
        raise RuntimeError(f"Benchmark {bench} missing in data/market/")
    bench_dates = [str(r["date"]) for r in bench_rows]
    target = target_date or bench_dates[-1]
    if target not in bench_dates:
        raise RuntimeError(f"Target date {target} not found in benchmark data (latest={bench_dates[-1]})")

    state = _load_state()
    closed = _load_closed()
    all_main_trades = _load_main_trades()
    last_date = state.get("last_date")

    if force:
        if last_date is None:
            raise RuntimeError("--force requires an existing processed state")
        if target != last_date:
            raise ValueError(f"--force only supports the last processed date ({last_date})")
        ckpt = _read_json(CHECKPOINTS_DIR / f"{target}.pre.json", None)
        if not isinstance(ckpt, dict) or not isinstance(ckpt.get("state"), dict):
            raise RuntimeError(f"Cannot --force rerun {target}: missing pre-day checkpoint")
        state = copy.deepcopy(ckpt["state"])
        closed = closed[: int(ckpt.get("closed_trades_count", 0))]
        _write_closed(closed)
    else:
        if last_date and target < last_date:
            raise ValueError(f"Refusing backward date {target} < last_date {last_date}")
        if last_date == target:
            print(f"[shadow_book] {target} already processed (idempotent skip; use --force to rerun)")
            return {
                "date": target, "processed_days": [], "idempotent_skip": True,
                "open_positions": len(state.get("positions") or {}), "closed_trades": len(closed),
            }

    if _backfill_closed_buckets(closed):
        _write_closed(closed)

    if state.get("last_date") is None:
        if backfill:
            scan_dates = sorted(p.stem for p in SCANS_DIR.glob("2*.json"))
            scan_dates = [d for d in scan_dates if d in bench_dates]
            if scan_dates:
                first_idx = bench_dates.index(scan_dates[0])
                days = bench_dates[first_idx + 1: bench_dates.index(target) + 1]
            else:
                days = [target]
        else:
            days = [target]
    else:
        start_idx = bench_dates.index(str(state["last_date"])) + 1 if state["last_date"] in bench_dates else 0
        days = bench_dates[start_idx: bench_dates.index(target) + 1]

    if not days:
        # target == last_date handled above; reachable only for unusual state
        days = [target]

    uni = universe_map()
    processed: list[str] = []
    for day in days:
        i = bench_dates.index(day)
        prev_date = bench_dates[i - 1] if i > 0 else None
        ckpt = {
            "date": day,
            "created_at": sh_timestamp(),
            "closed_trades_count": len(closed),
            "state": copy.deepcopy(state),
        }
        atomic_write_json(CHECKPOINTS_DIR / f"{day}.pre.json", ckpt, ensure_ascii=False, indent=2)
        new_closed = _process_day(state, day, prev_date, bench_dates, uni, all_main_trades)
        _append_closed(new_closed)
        closed.extend(new_closed)
        state["last_date"] = day
        state["updated_at"] = sh_timestamp()
        _save_state(state)
        _write_summary(state, closed, day)
        processed.append(day)
        print(
            f"[shadow_book] {day}: new_closed={len(new_closed)} "
            f"open={len(state['positions'])} closed_total={len(closed)}"
        )

    return {
        "date": processed[-1] if processed else target,
        "processed_days": processed,
        "open_positions": len(state.get("positions") or {}),
        "closed_trades": len(closed),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Wyckoff v6.2 uncapped shadow signal book")
    ap.add_argument("--date", default=None, help="Target trading date YYYY-MM-DD (default: latest benchmark date)")
    ap.add_argument("--force", action="store_true", help="Rollback the last processed day from its pre-day checkpoint and rerun")
    ap.add_argument("--backfill", action="store_true", help="With empty state, replay from the earliest available scan date")
    args = ap.parse_args()
    run(target_date=args.date, force=args.force, backfill=args.backfill)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""100万模拟盘 —— 威科夫 v6 条件单执行引擎（方案A，adaptive_12）。

特性：
1. 幂等性：同日重复执行（account.last_date == today 且非 --force）跳过重复记账。
2. 高性能：仅加载 持仓 ∪ 昨日计划挂单 ∪ sh000300，无需重算 336 只全池。
3. 零前视 1R 保护：
   - 先用上一日收盘生效的 stop 检查当日 low 是否触发止损；
   - 未触发止损的情况下，再用当日 high 更新 highest 并检查是否触发 1R 保护（抬高至 cost * 1.003，次日生效）。
4. A 股真实撮合约束：
   - 最多同时持仓 MAX_POSITIONS = 5 只，单只上限 = 当前净值 * 20%（配合 plan_gen 的 HS300<MA60 0.5x 软缩放）；
   - 科创板（sh688xxx）最小买入单位 200 股，其余 100 股；
   - 一字涨停无法买入 / 一字跌停无法卖出；
   - 统一佣金（万3，最低5元）+ 卖出印花税（万5）。
5. 使用每单独立的自适应持有期 hold_days（adaptive_12，范围 5–25 日，默认 12 日）。
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.market_data import benchmark_code, read_csv_bars, universe_map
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
BREAKEVEN_BUF = 1.003


def calc_buy_fee(gross: float) -> float:
    return max(5.0, gross * 0.0003)


def calc_sell_fee(gross: float) -> float:
    return max(5.0, gross * 0.0003) + gross * 0.0005


def is_locked_limit(r: dict[str, Any], limit_pct: float, side: str) -> bool:
    """Detect one-price limit-up (cannot buy) or limit-down (cannot sell)."""
    c = r["c"]
    if c <= 0:
        return False
    one_price = (abs(r["h"] - r["l"]) / c <= 1e-4) and (abs(r["o"] - c) / c <= 1e-4)
    if not one_price:
        return False
    thresh = limit_pct * 0.90
    if side == "buy" and r["chg"] >= thresh:
        return True
    if side == "sell" and r["chg"] <= -thresh:
        return True
    return False


def save_account(a: dict[str, Any]) -> None:
    with open(ACC_PATH, "w", encoding="utf-8") as fp:
        json.dump(a, fp, ensure_ascii=False, indent=2)


def load_account() -> dict[str, Any]:
    if not ACC_PATH.exists():
        return {"cash": INIT_CASH, "positions": {}, "init_date": None, "last_date": None, "nav": INIT_CASH}
    return json.load(open(ACC_PATH, encoding="utf-8"))


def bar_at(rows: list[dict[str, Any]], dt: str) -> tuple[int | None, dict[str, Any] | None]:
    for i in range(len(rows) - 1, -1, -1):
        if rows[i]["date"] == dt:
            return i, rows[i]
    return None, None


def _load_scan(dt: str) -> dict[str, Any]:
    p = SCANS_DIR / f"{dt}.json"
    if p.exists():
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    lp = SCANS_DIR / "latest.json"
    if lp.exists():
        try:
            obj = json.load(open(lp, encoding="utf-8"))
            if obj.get("date") == dt:
                return obj
        except Exception:
            pass
    return {}


def _find_prev_plan(today: str, bench_dates: list[str]) -> dict[str, Any] | None:
    if today in bench_dates:
        prev_i = bench_dates.index(today) - 1
        if prev_i >= 0:
            pf = PLANS_DIR / f"{bench_dates[prev_i]}.json"
            if pf.exists():
                return json.load(open(pf, encoding="utf-8"))
    # Fallback: most recent plan strictly before today
    candidates = sorted(p for p in PLANS_DIR.glob("20??-??-??.json") if p.stem < today)
    if candidates:
        return json.load(open(candidates[-1], encoding="utf-8"))
    return None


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
    with open(TRADES_PATH, "w", encoding="utf-8") as fp:
        fp.writelines(kept)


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
    if a.get("init_date") is None:
        a["init_date"] = today
        save_account(a)

    plan = _find_prev_plan(today, bench_dates)
    need_codes = set(a.get("positions", {}).keys())
    if plan:
        for o in plan.get("orders", []):
            if o.get("code") in uni:
                need_codes.add(o["code"])

    data: dict[str, list[dict[str, Any]]] = {}
    for code in sorted(need_codes):
        rows = read_csv_bars(code, drop_intraday=True)
        if len(rows) > 20:
            prep_indicators(rows)
            data[code] = rows

    ckpt_path = CHECKPOINTS_DIR / f"{today}.pre.json"
    if force and a.get("last_date") == today:
        if not ckpt_path.exists():
            raise RuntimeError(f"Cannot --force rerun {today}: missing pre-day checkpoint {ckpt_path}")
        with open(ckpt_path, encoding="utf-8") as fp:
            a = json.load(fp)
        _strip_trades_for_date(today)

    already_processed = (a.get("last_date") == today) and (not force)
    executed: list[dict[str, Any]] = []

    if already_processed:
        executed = _load_trades_for_date(today)
        print(f"[paper_trade] {today} already processed (idempotent skip; use --force to rerun)")
    else:
        CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)
        with open(ckpt_path, "w", encoding="utf-8") as fp:
            json.dump(a, fp, ensure_ascii=False, indent=2)
        # Estimate opening equity cap for single-stock limit
        cur_nav_cap = max(float(a.get("nav", INIT_CASH)), float(a.get("cash", INIT_CASH))) * MAX_SLOT_FRAC * 1.01

        # ---------- 1. Execute prior day's conditional plan orders ----------
        if plan:
            for o in plan.get("orders", []):
                code = o.get("code")
                t = o.get("type")
                if code not in data or code not in uni:
                    continue
                _, r = bar_at(data[code], today)
                if not r:
                    continue
                meta = uni[code]
                fill = None
                if t == "limit_buy" and r["l"] <= o["price"]:
                    fill = min(r["o"], o["price"])
                elif t == "limit_sell" and r["h"] >= o["price"]:
                    fill = max(r["o"], o["price"])
                elif t == "stop_loss" and r["l"] <= o["price"]:
                    fill = min(r["o"], o["price"])
                elif t == "close_sell":
                    fill = r["c"]
                if fill is None:
                    continue

                if t == "limit_buy":
                    if code in a["positions"]:
                        continue
                    if len(a["positions"]) >= MAX_POSITIONS:
                        continue
                    if is_locked_limit(r, meta["limit_pct"], "buy"):
                        continue
                    stop = o.get("stop")
                    if stop is not None and stop >= o["price"]:
                        print(f"PLAN_ERR {code} stop {stop} >= price {o['price']}, skip", file=sys.stderr)
                        continue
                    min_lot = int(meta["min_lot"])
                    amt = min(float(o.get("amount") or 0), cur_nav_cap)
                    sh = int(amt / fill / min_lot) * min_lot
                    if sh < min_lot:
                        continue
                    gross = sh * fill
                    fee = calc_buy_fee(gross)
                    total_cost = gross + fee
                    if total_cost > a["cash"]:
                        continue
                    a["cash"] -= total_cost
                    hold_d = int(max(5, min(25, int(o.get("hold_days", 12)))))
                    a["positions"][code] = {
                        "shares": sh,
                        "cost": round(fill, 4),
                        "entry_fee": round(fee, 2),
                        "entry_date": today,
                        "days": 0,
                        "stop": round(float(stop), 3) if stop is not None else None,
                        "init_stop": round(float(stop), 3) if stop is not None else None,
                        "protected_1r": False,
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
                    if is_locked_limit(r, meta["limit_pct"], "sell"):
                        continue
                    sh = pos["shares"] if o.get("shares") in (None, "all") else min(int(o["shares"]), pos["shares"])
                    gross = sh * fill
                    fee = calc_sell_fee(gross)
                    net_proceeds = gross - fee
                    entry_fee_share = pos.get("entry_fee", 0.0) * (sh / pos["shares"])
                    pnl = net_proceeds - (pos["cost"] * sh + entry_fee_share)
                    a["cash"] += net_proceeds
                    executed.append({
                        "date": today, "code": code, "name": meta["name"], "side": "sell",
                        "shares": sh, "price": round(fill, 3), "gross": round(gross, 2),
                        "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                        "pnl": round(pnl, 2), "note": o.get("note", ""), "type": t,
                    })
                    pos["shares"] -= sh
                    pos["entry_fee"] = max(0.0, pos.get("entry_fee", 0.0) - entry_fee_share)
                    if pos["shares"] <= 0:
                        del a["positions"][code]

        # ---------- 2. Daily exit checks (NO lookahead on 1R) ----------
        for code, pos in list(a["positions"].items()):
            if code not in data:
                continue
            _, r = bar_at(data[code], today)
            if not r:
                continue
            meta = uni[code]
            pos["days"] = int(pos.get("days", 0)) + 1
            pos["last_close"] = round(r["c"], 3)
            # T+1: cannot sell on entry day; record highest only
            if pos.get("entry_date") == today:
                pos["highest"] = round(max(float(pos.get("highest", pos["cost"])), r["h"]), 4)
                continue

            # (a) First check stop-loss active at start of day (from prior close)
            stop_active = pos.get("stop")
            if stop_active and r["l"] <= stop_active and not is_locked_limit(r, meta["limit_pct"], "sell"):
                sh = pos["shares"]
                fill = min(r["o"], stop_active)
                gross = sh * fill
                fee = calc_sell_fee(gross)
                net_proceeds = gross - fee
                pnl = net_proceeds - (pos["cost"] * sh + pos.get("entry_fee", 0.0))
                a["cash"] += net_proceeds
                executed.append({
                    "date": today, "code": code, "name": meta["name"], "side": "sell",
                    "shares": sh, "price": round(fill, 3), "gross": round(gross, 2),
                    "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                    "pnl": round(pnl, 2), "note": "止损单触发(1R保本)" if pos.get("protected_1r") else "止损单触发",
                    "type": "stop_loss",
                })
                del a["positions"][code]
                continue

            # (b) Adaptive holding period expiration -> close sell
            if pos["days"] >= int(pos.get("hold", 12)) and not is_locked_limit(r, meta["limit_pct"], "sell"):
                sh = pos["shares"]
                fill = r["c"]
                gross = sh * fill
                fee = calc_sell_fee(gross)
                net_proceeds = gross - fee
                pnl = net_proceeds - (pos["cost"] * sh + pos.get("entry_fee", 0.0))
                a["cash"] += net_proceeds
                executed.append({
                    "date": today, "code": code, "name": meta["name"], "side": "sell",
                    "shares": sh, "price": round(fill, 3), "gross": round(gross, 2),
                    "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                    "pnl": round(pnl, 2), "note": f"自适应持有到期({pos.get('hold', 12)}日)", "type": "close_sell",
                })
                del a["positions"][code]
                continue

            # (c) Time stop (if configured)
            ts = pos.get("time_stop")
            if ts and pos["days"] >= ts.get("day", 99) and r["c"] < ts.get("price", 0) and not is_locked_limit(r, meta["limit_pct"], "sell"):
                sh = pos["shares"]
                fill = r["c"]
                gross = sh * fill
                fee = calc_sell_fee(gross)
                net_proceeds = gross - fee
                pnl = net_proceeds - (pos["cost"] * sh + pos.get("entry_fee", 0.0))
                a["cash"] += net_proceeds
                executed.append({
                    "date": today, "code": code, "name": meta["name"], "side": "sell",
                    "shares": sh, "price": round(fill, 3), "gross": round(gross, 2),
                    "fee": round(fee, 2), "amount": round(net_proceeds, 2),
                    "pnl": round(pnl, 2), "note": "时间止损", "type": "close_sell",
                })
                del a["positions"][code]
                continue

            # (d) AFTER exit checks, update highest & arm 1R breakeven (cost * 1.003) for NEXT trading day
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
        _, r = bar_at(data[code], today) if code in data else (None, None)
        c = r["c"] if r else float(pos.get("last_close", pos["cost"]))
        val = pos["shares"] * c
        mv += val
        pos_rows.append({
            "code": code, "name": uni[code]["name"], "shares": pos["shares"],
            "cost": round(pos["cost"], 3), "close": round(c, 3),
            "pnl_pct": round((c / pos["cost"] - 1) * 100, 2),
            "mv": round(val, 2), "days": pos.get("days", 0), "hold": pos.get("hold", 12),
            "stop": pos.get("stop"), "init_stop": pos.get("init_stop"),
            "protected_1r": bool(pos.get("protected_1r", False)),
            "pool_tag": pos.get("pool_tag") or uni[code].get("pool_tag", ""),
            "note": pos.get("note", ""),
        })

    nav = round(a["cash"] + mv, 2)
    a["cash"] = round(a["cash"], 2)
    a["nav"] = nav
    a["last_date"] = today
    save_account(a)

    # Update nav.csv idempotently
    hist: dict[str, dict[str, Any]] = {}
    if NAV_PATH.exists():
        for row in csv.DictReader(open(NAV_PATH, encoding="utf-8")):
            hist[row["date"]] = row
    hist[today] = {"date": today, "nav": nav, "cash": a["cash"], "mv": round(mv, 2)}
    with open(NAV_PATH, "w", newline="", encoding="utf-8") as fp:
        w = csv.writer(fp, lineterminator="\n")
        w.writerow(["date", "nav", "cash", "mv"])
        for k in sorted(hist):
            w.writerow([hist[k]["date"], hist[k]["nav"], hist[k]["cash"], hist[k]["mv"]])

    if executed and not already_processed:
        with open(TRADES_PATH, "a", encoding="utf-8") as fp:
            for e in executed:
                fp.write(json.dumps(e, ensure_ascii=False) + "\n")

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
        S.append(
            f"- 四线宽度（HS300）：Pos1={breadth.get('pos1')} Pos2={breadth.get('pos2')} "
            f"Pos3={breadth.get('pos3')} Pos4={breadth.get('pos4')} | 比值={breadth.get('breadth_ratio')} "
            f"5日Δ={breadth.get('delta_b5'):+d} | {breadth.get('label')}"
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
    with open(SNAP_DIR / f"{today}.md", "w", encoding="utf-8") as fp:
        fp.write("\n".join(S) + "\n")

    if shadows:
        seen = set()
        if SHADOWS_PATH.exists():
            for line in open(SHADOWS_PATH, encoding="utf-8"):
                if line.strip():
                    d = json.loads(line)
                    seen.add((d["date"], d["code"]))
        with open(SHADOWS_PATH, "a", encoding="utf-8") as fp:
            for x in shadows:
                if (x["date"], x["code"]) not in seen:
                    fp.write(json.dumps(x, ensure_ascii=False) + "\n")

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
    with open(STATE_PATH, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False, indent=2)

    print(
        f"【模拟盘 v6 {today}】净值 {nav:,.2f}（{state['return_pct']:+.2f}%） "
        f"现金 {a['cash']:,.2f} 持仓 {len(pos_rows)}/{MAX_POSITIONS} 只 "
        f"今日成交 {len(executed)} 笔"
    )
    return state


if __name__ == "__main__":
    args = sys.argv[1:]
    dt_arg = args[args.index("--date") + 1] if "--date" in args else None
    run(target_date=dt_arg, force="--force" in args, init_only="--init" in args)

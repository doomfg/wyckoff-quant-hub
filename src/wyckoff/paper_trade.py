#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""100万模拟盘 —— 条件单执行引擎（v3 修复版）

修复点：
1. 幂等性：同日重复执行（account.last_date == today 且非 --force）不重复扣款、不重复累加 days、不重复写 trades.jsonl。
2. 单独加载 sh000300 基准，快照中永远包含大盘背景。
3. 修复 1R 保护同日顺序前瞻偏差：
   - 先用上一日收盘生效的 stop 检查当日 low 是否触发止损；
   - 未触发止损的情况下，再用当日 high 更新 highest 并检查是否触发 1R 保护（抬高 stop 并标记 protected_1r=True，次日生效）。
4. A 股真实撮合约束：
   - E4 同时持仓上限 <= 2 只（代码层强制执行）；
   - 科创板（sh688xxx）最小买入单位 200 股，其余 100 股；
   - 一字涨停无法买入 / 一字跌停无法卖出；
   - 统一佣金（万3，最低5元）+ 卖出印花税（万5），cash 与 pnl 口径完全一致。
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.market_data import benchmark_code, read_csv_bars, universe_map
from src.common.tz import sh_timestamp
from src.wyckoff.scan_v5 import build_benchmark_regime, detect_shadow_signal, detect_v5_signal, prep_indicators

SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
ACC_PATH = SIM_DIR / "account.json"
PLANS_DIR = SIM_DIR / "plans"
SNAP_DIR = SIM_DIR / "snapshots"
TRADES_PATH = SIM_DIR / "trades.jsonl"
NAV_PATH = SIM_DIR / "nav.csv"
SHADOWS_PATH = SIM_DIR / "shadows.jsonl"
STATE_PATH = SIM_DIR / "latest_state.json"

INIT_CASH = 1_000_000.0
MAX_POSITIONS = 2
MAX_PER_STOCK = 200_000.0


def calc_buy_fee(gross: float) -> float:
    return max(5.0, gross * 0.0003)


def calc_sell_fee(gross: float) -> float:
    return max(5.0, gross * 0.0003) + gross * 0.0005


def is_locked_limit(r: dict[str, Any], limit_pct: float, side: str) -> bool:
    """Detect one-price limit-up (cannot buy) or limit-down (cannot sell)."""
    one_price = abs(r["h"] - r["l"]) <= 1e-6 and abs(r["o"] - r["c"]) <= 1e-6
    if not one_price:
        return False
    thresh = limit_pct * 0.95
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
    for i, r in enumerate(rows):
        if r["date"] == dt:
            return i, r
    return None, None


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
    data: dict[str, list[dict[str, Any]]] = {}
    for code in uni:
        rows = read_csv_bars(code, drop_intraday=True)
        if len(rows) > 25:
            prep_indicators(rows)
            data[code] = rows

    dates = sorted({r["date"] for rows in data.values() for r in rows})
    if not dates:
        raise RuntimeError("No market data available in data/market/")
    today = target_date or dates[-1]
    if today not in dates:
        raise RuntimeError(f"Target date {today} not found in market data (latest={dates[-1]})")

    a = load_account()
    if a.get("init_date") is None:
        a["init_date"] = today
        a["last_date"] = today
        save_account(a)

    already_processed = (a.get("last_date") == today) and (not force)
    executed: list[dict[str, Any]] = []

    if already_processed:
        print(f"[paper_trade] {today} already processed (idempotent skip; use --force to rerun)")
    else:
        prev_i = dates.index(today) - 1
        prev = dates[prev_i] if prev_i >= 0 else None

        # ---------- 1. Execute prior day's conditional plan orders ----------
        pf = PLANS_DIR / f"{prev}.json" if prev else None
        plan = json.load(open(pf, encoding="utf-8")) if (pf and pf.exists()) else None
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
                        continue  # E4 enforced in engine
                    if is_locked_limit(r, meta["limit_pct"], "buy"):
                        continue
                    stop = o.get("stop")
                    if stop is not None and stop >= o["price"]:
                        print(f"PLAN_ERR {code} stop {stop} >= price {o['price']}, skip", file=sys.stderr)
                        continue
                    min_lot = meta["min_lot"]
                    amt = min(float(o.get("amount") or 0), MAX_PER_STOCK)
                    sh = int(amt / fill / 100) * 100
                    if sh < min_lot:
                        continue
                    gross = sh * fill
                    fee = calc_buy_fee(gross)
                    total_cost = gross + fee
                    if total_cost > a["cash"]:
                        continue
                    a["cash"] -= total_cost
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
                        "hold": int(o.get("hold_days", 20)),
                        "time_stop": o.get("time_stop"),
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
                        continue  # T+1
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
            # T+1: cannot sell on entry day
            if pos.get("entry_date") == today:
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
                    "pnl": round(pnl, 2), "note": "止损单触发(1R保护)" if pos.get("protected_1r") else "止损单触发",
                    "type": "stop_loss",
                })
                del a["positions"][code]
                continue

            # (b) Holding period expiration -> close sell
            if pos["days"] >= int(pos.get("hold", 20)) and not is_locked_limit(r, meta["limit_pct"], "sell"):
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
                    "pnl": round(pnl, 2), "note": "持有到期", "type": "close_sell",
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

            # (d) AFTER exit checks, update highest & activate 1R trailing protection for NEXT trading day
            if pos.get("init_stop") is not None and pos.get("atr"):
                R = pos["cost"] - pos["init_stop"]
                if R > 0:
                    pos["highest"] = round(max(float(pos.get("highest", pos["cost"])), r["h"]), 4)
                    if pos["highest"] >= pos["cost"] + R:
                        ns = round(pos["cost"] + 0.2 * pos["atr"], 3)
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
            "mv": round(val, 2), "days": pos.get("days", 0), "hold": pos.get("hold", 20),
            "stop": pos.get("stop"), "init_stop": pos.get("init_stop"),
            "protected_1r": bool(pos.get("protected_1r", False)),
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
        w = csv.writer(fp)
        w.writerow(["date", "nav", "cash", "mv"])
        for k in sorted(hist):
            w.writerow([hist[k]["date"], hist[k]["nav"], hist[k]["cash"], hist[k]["mv"]])

    if executed:
        with open(TRADES_PATH, "a", encoding="utf-8") as fp:
            for e in executed:
                fp.write(json.dumps(e, ensure_ascii=False) + "\n")

    # ---------- 4. Snapshot + Shadows ----------
    regime = build_benchmark_regime(bench, today)
    S = [f"# 盘面快照 {today}", "", "## 指数", ""]
    if regime.get("available"):
        S.append(
            f"- {regime['code']} 收 {regime['close']} ({regime['chg_pct']:+.2f}%) "
            f"MA20 {regime['ma20']} MA60 {regime['ma60']} MA200 {regime['ma200']}"
        )
        S.append(f"- G2/G3 大盘背景：{regime['regime_label']}")
    else:
        S.append("- sh000300 数据缺失")

    S += [
        "", "## 标的", "",
        "| code | 名称 | 收 | 涨跌% | 量比 | MA5 | MA20 | MA60 | MA200 | 20日高 | 20日低 | 60日高 | 60日低 | 收盘位 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    sigs: list[str] = []
    shadows: list[dict[str, Any]] = []
    for code, meta in uni.items():
        if code not in data:
            continue
        rows = data[code]
        i, r = bar_at(rows, today)
        if i is None or r is None:
            continue
        h20 = max(x["h"] for x in rows[max(0, i - 19) : i + 1])
        l20 = min(x["l"] for x in rows[max(0, i - 19) : i + 1])
        h60 = max(x["h"] for x in rows[max(0, i - 59) : i + 1])
        l60 = min(x["l"] for x in rows[max(0, i - 59) : i + 1])
        fmt = lambda v: round(v, 2) if v is not None else ""
        S.append(
            f"| {code} | {meta['name']} | {r['c']:.2f} | {r['chg']:+.2f} | {fmt(r['vr'])} | "
            f"{fmt(r['ma5'])} | {fmt(r['ma20'])} | {fmt(r['ma60'])} | {fmt(r['ma200'])} | "
            f"{h20:.2f} | {l20:.2f} | {h60:.2f} | {l60:.2f} | {r['cp']:.2f} |"
        )
        sg = detect_v5_signal(rows, i)
        if sg:
            sigs.append(f"- {meta['name']}（{code}）{sg}")
        else:
            sh_txt, _ = detect_shadow_signal(rows, i)
            if sh_txt:
                shadows.append({"date": today, "code": code, "name": meta["name"], "sig": sh_txt, "close": round(r["c"], 2)})

    S += ["", "## 今日 v5 信号", ""] + (sigs if sigs else ["无信号（A/B1 未触发）→ 下一交易日 orders 必须为空"])
    S += ["", "## 影子信号（不交易，只记录）", ""] + (
        [f"- {x['name']}（{x['code']}）{x['sig']} 收{x['close']}" for x in shadows] if shadows else ["无"]
    )
    S += ["", "## 账户", "", f"- 净值 {nav:,.2f}（{nav/INIT_CASH*100-100:+.2f}%）现金 {a['cash']:,.2f} 持仓 {len(a['positions'])} 只"]

    with open(SNAP_DIR / f"{today}.md", "w", encoding="utf-8") as fp:
        fp.write("\n".join(S) + "\n")

    # Append shadow signals idempotently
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
        "date": today,
        "updated_at": sh_timestamp(),
        "idempotent_skip": already_processed,
        "init_cash": INIT_CASH,
        "nav": nav,
        "return_pct": round(nav / INIT_CASH * 100 - 100, 2),
        "cash": a["cash"],
        "market_value": round(mv, 2),
        "position_count": len(pos_rows),
        "positions": pos_rows,
        "executed_today": executed,
        "benchmark": regime,
    }
    with open(STATE_PATH, "w", encoding="utf-8") as fp:
        json.dump(state, fp, ensure_ascii=False, indent=2)

    print(
        f"【模拟盘 {today}】净值 {nav:,.2f}（{state['return_pct']:+.2f}%） "
        f"现金 {a['cash']:,.2f} 持仓 {len(pos_rows)}/{MAX_POSITIONS} 只 "
        f"今日成交 {len(executed)} 笔"
    )
    return state


if __name__ == "__main__":
    args = sys.argv[1:]
    dt_arg = args[args.index("--date") + 1] if "--date" in args else None
    run(target_date=dt_arg, force="--force" in args, init_only="--init" in args)

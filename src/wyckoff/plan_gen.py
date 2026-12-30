#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""威科夫 v6 确定性次日交易计划生成器（方案A，adaptive_12）。

硬规则：
1. 仅使用 scan_v6.py 通过 DistVeto + 60日RS 过滤后的 signals；无信号则 orders 为空数组。
2. 最多同时持仓 MAX_POSITIONS = 5 只；单槽基准预算 = 当前总净值 * 20%。
3. 软大盘仓位缩放：HS300 >= MA60 时 1.0x；HS300 < MA60 时自动降半仓 0.5x。
4. 每单使用波动率自适应持有期 hold_days (5..25, 默认12) 与结构止损 (low_3d - 0.25*ATR20)。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import atomic_write_json, dump_json
from src.common.market_data import universe_map
from src.common.tz import sh_timestamp
from src.wyckoff.paper_trade import MAX_PER_SECTOR, compute_risk_scale

SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans"
SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
ACC_PATH = SIM_DIR / "account.json"
PLANS_DIR = SIM_DIR / "plans"
MAX_POSITIONS = 5
MAX_SLOT_FRAC = 0.20


def run(target_date: str | None = None) -> dict[str, Any]:
    PLANS_DIR.mkdir(parents=True, exist_ok=True)
    scan_path = (SCANS_DIR / f"{target_date}.json") if target_date else (SCANS_DIR / "latest.json")
    with open(scan_path, encoding="utf-8") as fp:
        scan = json.load(fp)
    dt = scan["date"]
    with open(ACC_PATH, encoding="utf-8") as fp:
        acc = json.load(fp)
    uni = universe_map()
    cur_positions = acc.get("positions", {})
    cash = float(acc.get("cash", 0.0))
    nav = float(acc.get("nav", cash))

    bm = scan.get("benchmark") or {}
    slot_scale = float(scan.get("regime_slot_scale", bm.get("regime_slot_scale", 1.0)))
    slot_scale = 0.5 if slot_scale < 0.75 else 1.0
    eff_scale = compute_risk_scale(acc, slot_scale)

    slots = max(0, MAX_POSITIONS - len(cur_positions))
    candidates = [s for s in scan.get("signals", []) if s["code"] not in cur_positions]
    # Pure score ranking aligned with scan_v6.py and research backtest.py (FIX-10)
    candidates.sort(key=lambda s: (-float(s.get("score", s.get("vr") or 0.0)), str(s.get("code", ""))))

    sector_counts: dict[str, int] = {}
    for c_code, p in cur_positions.items():
        sec = str((p or {}).get("sector") or uni.get(c_code, {}).get("sector") or "")
        if sec:
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

    orders: list[dict[str, Any]] = []
    if eff_scale > 0.0 and slots > 0 and candidates:
        base_slot = nav * MAX_SLOT_FRAC * eff_scale
        avail_cash = cash * 0.995
        for s in candidates:
            if len(orders) >= slots:
                break
            code = s["code"]
            sec = str(s.get("sector") or uni.get(code, {}).get("sector") or "")
            if sec and sector_counts.get(sec, 0) >= MAX_PER_SECTOR:
                continue
            price = round(float(s["close"]) * 1.005, 2)
            low_3d = float(s.get("low_3d") or s["close"] * 0.95)
            atr = float(s.get("atr") or s["close"] * 0.03)
            struct_stop = float(s.get("struct_stop") or (low_3d - 0.25 * atr))
            if struct_stop >= price * 0.99:
                stop = round(price * 0.94, 2)
            else:
                stop = round(max(price * 0.90, struct_stop), 2)
            if stop >= price:
                stop = round(price * 0.94, 2)
            min_lot = int(uni.get(code, {}).get("min_lot", 200 if code.startswith("sh688") else 100))
            amt = min(base_slot, avail_cash)
            if amt < price * min_lot:
                continue
            avail_cash -= amt
            if sec:
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
            hold_days = int(max(5, min(25, int(s.get("hold_days", 12)))))
            orders.append({
                "code": code,
                "name": s["name"],
                "pool_tag": s.get("pool_tag", "HS300"),
                "sector": sec,
                "type": "limit_buy",
                "price": price,
                "amount": round(amt, 2),
                "stop": stop,
                "hold_days": hold_days,
                "rs_down_60_pct": s.get("rs_down_60_pct"),
                "rv20_pct": s.get("rv20_pct"),
                "regime_slot_scale": eff_scale,
                "note": f"{s['signal']}·{s.get('pool_tag', '')}·{hold_days}日",
            })

    vetoed_n = int(scan.get("vetoed_count", 0))
    scale_txt = "0.0x回撤熔断" if eff_scale <= 0.0 else ("1.0x满配" if eff_scale >= 1.0 else (
        "0.5x降半仓(HS300<MA60)" if eff_scale == 0.5 and slot_scale < 1.0 else f"{eff_scale:g}x风控缩放"
    ))
    if orders:
        gate = f"v6 命中 {len(scan['signals'])} 信号（拦截 {vetoed_n}），拟挂单 {len(orders)} 笔（余槽 {slots}/{MAX_POSITIONS} · {scale_txt}）"
        text = "次日计划挂单：" + "；".join(
            f"{o['name']}({o['code']}) 限价{o['price']} 止损{o['stop']} 持有{o['hold_days']}日 金额{o['amount']:.0f}"
            for o in orders
        )
    elif eff_scale <= 0.0:
        gate = f"回撤触发熔断（{acc.get('drawdown_pct', 0)}%），暂停新开仓"
        text = f"账户净值回撤触发熔断线（当前 {acc.get('drawdown_pct', 0)}%），orders 为空，仅保留持仓止损与平仓。"
    else:
        if not scan.get("signals"):
            gate = f"全池无通过 v6 的信号（原命中被拦截 {vetoed_n} 只 · {scale_txt}），空仓等待"
            text = (
                f"当日 {scan['scanned_count']}/{scan['universe_size']} 只标的均未触发通过 DistVeto+RS 的 v6 信号，"
                f"另记录地量黄金坑影子 {scan.get('golden_pits_count', 0)} 只，orders 为空。"
            )
        else:
            gate = f"有 {len(scan['signals'])} 个信号但受仓位上限({MAX_POSITIONS})或资金/行业约束，暂不新开仓"
            text = f"当前持仓 {len(cur_positions)}/{MAX_POSITIONS} 只，现金 {cash:,.0f}，跳过新开仓。"

    plan = {
        "version": "v6",
        "plan_id": f"plan-{dt}",
        "date": dt,
        "for_date": "next_trading_day",
        "generated_at": sh_timestamp(),
        "regime_slot_scale": slot_scale,
        "max_positions": MAX_POSITIONS,
        "gate": gate,
        "orders": orders,
        "text": text,
    }
    out_path = PLANS_DIR / f"{dt}.json"
    atomic_write_json(out_path, plan, ensure_ascii=False, indent=2)
    print(f"[plan_gen] {dt} | orders={len(orders)} | {gate}")
    return plan


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Generate next-day Wyckoff v6 trade plan")
    ap.add_argument("--date", default=None, help="Scan date YYYY-MM-DD")
    args = ap.parse_args()
    run(target_date=args.date)

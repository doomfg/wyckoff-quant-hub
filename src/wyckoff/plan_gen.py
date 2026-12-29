#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确定性次日交易计划生成器（供无人值守 GitHub Actions 使用）。

硬规则：
1. 仅当今日扫描存在 v5 信号（A起涨点 / B1三高确认）时生成 limit_buy；无信号则 orders 为空数组。
2. 遵循 E4（同时持仓 <= 2 只）、E23（单只 <= 20万）、E24（等额）。
3. 每单必须含 code, type, price, amount, stop (< price), hold_days=20, note。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.tz import sh_timestamp

SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans"
SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
ACC_PATH = SIM_DIR / "account.json"
PLANS_DIR = SIM_DIR / "plans"
MAX_POSITIONS = 2
MAX_PER_STOCK = 200_000.0


def run(target_date: str | None = None) -> dict[str, Any]:
    PLANS_DIR.mkdir(parents=True, exist_ok=True)
    scan_path = (SCANS_DIR / f"{target_date}.json") if target_date else (SCANS_DIR / "latest.json")
    scan = json.load(open(scan_path, encoding="utf-8"))
    dt = scan["date"]
    acc = json.load(open(ACC_PATH, encoding="utf-8"))
    cur_positions = acc.get("positions", {})
    cash = float(acc.get("cash", 0.0))

    slots = max(0, MAX_POSITIONS - len(cur_positions))
    candidates = [s for s in scan.get("signals", []) if s["code"] not in cur_positions]
    # Prefer B1三高确认 over A起涨点, then higher volume ratio
    candidates.sort(key=lambda s: (0 if "B1" in s["signal"] else 1, -(s.get("vr") or 0.0)))

    orders: list[dict[str, Any]] = []
    if slots > 0 and candidates:
        per_slot_cash = min(MAX_PER_STOCK, cash / slots * 0.995)
        for s in candidates[:slots]:
            price = round(float(s["close"]) * 1.005, 2)
            low_3d = float(s.get("low_3d") or s["close"] * 0.95)
            atr = float(s.get("atr") or s["close"] * 0.03)
            struct_stop = low_3d - 0.2 * atr
            ma20 = float(s["ma20"]) if s.get("ma20") else struct_stop
            stop = round(min(struct_stop, ma20), 2)
            if stop >= price:
                stop = round(price * 0.94, 2)
            if per_slot_cash < price * (200 if s["code"].startswith("sh688") else 100):
                continue
            orders.append({
                "code": s["code"],
                "name": s["name"],
                "type": "limit_buy",
                "price": price,
                "amount": round(per_slot_cash, 2),
                "stop": stop,
                "hold_days": 20,
                "note": s["signal"],
            })

    if orders:
        gate = f"触发 {len(scan['signals'])} 个 v5 信号，拟挂单 {len(orders)} 笔（剩余仓位 {slots}）"
        text = "次日计划挂单：" + "；".join(
            f"{o['name']}({o['code']}) 限价{o['price']} 止损{o['stop']} 金额{o['amount']:.0f} [{o['note']}]"
            for o in orders
        )
    else:
        if not scan.get("signals"):
            gate = "全池无 v5 信号（A起涨点/B1三高确认均未触发），空仓等待"
            text = f"当日 {scan['scanned_count']}/{scan['universe_size']} 只标的均未触发 v5 信号，orders 为空，维持观察。"
        else:
            gate = f"有 {len(scan['signals'])} 个信号但受仓位上限(E4={MAX_POSITIONS})或资金约束，暂不新开仓"
            text = f"当前持仓 {len(cur_positions)}/{MAX_POSITIONS} 只，现金 {cash:,.0f}，跳过新开仓。"

    plan = {
        "date": dt,
        "for_date": "下一交易日",
        "generated_at": sh_timestamp(),
        "gate": gate,
        "orders": orders,
        "text": text,
    }
    out_path = PLANS_DIR / f"{dt}.json"
    with open(out_path, "w", encoding="utf-8") as fp:
        json.dump(plan, fp, ensure_ascii=False, indent=2)
    print(f"[plan_gen] {dt} | orders={len(orders)} | {gate}")
    return plan


if __name__ == "__main__":
    dt_arg = sys.argv[sys.argv.index("--date") + 1] if "--date" in sys.argv else None
    run(target_date=dt_arg)

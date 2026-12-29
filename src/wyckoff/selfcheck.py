#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟盘每日自检（修复版）

修复点：
1. 修复 1R 保护冲突：当 protected_1r=True 且 init_stop < cost 时，允许 stop >= cost。
2. 修复流程死锁：支持 --stage pre-plan / post-plan（默认 post-plan）。
3. 校验科创板 200 股起买、E4 最多 2 仓、cash >= 0、nav 一致性、plans schema。
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.market_data import universe_map

SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
ACC_PATH = SIM_DIR / "account.json"
NAV_PATH = SIM_DIR / "nav.csv"
PLANS_DIR = SIM_DIR / "plans"


def main() -> int:
    stage = "post-plan"
    if "--stage" in sys.argv:
        stage = sys.argv[sys.argv.index("--stage") + 1]

    errs: list[str] = []
    uni = universe_map()
    if len(uni) != 45:
        errs.append(f"universe_45 数量 {len(uni)} != 45")

    a = json.load(open(ACC_PATH, encoding="utf-8"))
    today = a.get("last_date")

    if a["cash"] < -1e-2:
        errs.append(f"现金为负 {a['cash']}")

    if len(a["positions"]) > 2:
        errs.append(f"持仓数 {len(a['positions'])} 超过 E4 上限 2")

    for c, p in a["positions"].items():
        if c not in uni:
            errs.append(f"持仓 {c} 不在 universe_45")
            continue
        sh = int(p["shares"])
        if sh % 100 != 0:
            errs.append(f"{c} 股数 {sh} 非100整数倍")
        if sh < uni[c]["min_lot"]:
            errs.append(f"{c} 股数 {sh} 低于最小买入单位 {uni[c]['min_lot']}")
        init_stop = p.get("init_stop")
        stop = p.get("stop")
        cost = p.get("cost", 0)
        if init_stop is not None and init_stop >= cost:
            errs.append(f"{c} 初始止损 {init_stop} >= 成本 {cost}")
        if stop is not None and stop >= cost and not p.get("protected_1r", False):
            errs.append(f"{c} 非1R保护止损 {stop} >= 成本 {cost}")
        if p.get("entry_date") == today and p.get("days", 0) > 1:
            errs.append(f"{c} 当日买入 days={p.get('days')}")

    rows = list(csv.DictReader(open(NAV_PATH, encoding="utf-8"))) if NAV_PATH.exists() else []
    nav_map = {r["date"]: r for r in rows}
    if today not in nav_map:
        errs.append(f"nav.csv 缺 {today}")
    elif abs(float(nav_map[today]["nav"]) - a.get("nav", 0)) > 1.0:
        errs.append(f"nav.csv ({nav_map[today]['nav']}) 与 account.nav ({a.get('nav')}) 不一致")

    if stage == "post-plan":
        pf = PLANS_DIR / f"{today}.json"
        if not pf.exists():
            errs.append(f"缺 plans/{today}.json")
        else:
            plan = json.load(open(pf, encoding="utf-8"))
            if not isinstance(plan.get("orders"), list):
                errs.append(f"plans/{today}.json orders 不是数组")
            for o in plan.get("orders", []):
                if o.get("type") == "limit_buy" and o.get("stop", 0) >= o.get("price", 0):
                    errs.append(f"plan 订单 {o.get('code')} 止损 >= 买价")

    if errs:
        print("自检失败：")
        for e in errs:
            print("  -", e)
        return 1
    print(f"自检通过 {today}（{stage}）：净值 {a.get('nav', 0):,.2f} 现金 {a['cash']:,.2f} 持仓 {len(a['positions'])} 只")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""威科夫 v6 模拟盘每日自检。

校验项：
1. 股票池为 336 只（HS300 ∪ Pool45）。
2. 同时持仓 <= 5 只、cash >= 0、科创板 200 股起买。
3. 持有期 hold 位于 [5, 25]（adaptive_12）。
4. 1R 保本保护（protected_1r=True）允许 stop >= cost。
5. nav.csv 与 account.json 一致性、plans/{today}.json schema 校验。
6. universe 行业字段覆盖率 >= 95%，且当前持仓同行业数量 <= MAX_PER_SECTOR。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.market_data import load_status, load_universe, universe_map

SIM_DIR = REPO_ROOT / "data" / "wyckoff" / "paper"
ACC_PATH = SIM_DIR / "account.json"
NAV_PATH = SIM_DIR / "nav.csv"
TRADES_PATH = SIM_DIR / "trades.jsonl"
PLANS_DIR = SIM_DIR / "plans"
INIT_CASH = 1_000_000.0
MAX_POSITIONS = 5
MAX_PER_SECTOR = 2
SECTOR_COVERAGE_MIN = 0.95


def main() -> int:
    ap = argparse.ArgumentParser(description="Wyckoff v6 paper trading daily self-check")
    ap.add_argument("--stage", default="post-plan", help="Check stage (e.g. post-plan)")
    args = ap.parse_args()
    stage = args.stage

    errs: list[str] = []
    u_meta = load_universe()
    uni = universe_map()
    if u_meta.get("hs300_count") != 300:
        errs.append(f"HS300 成分股数量 {u_meta.get('hs300_count')} != 300")
    if u_meta.get("pool45_count") != 45:
        errs.append(f"Pool45 数量 {u_meta.get('pool45_count')} != 45")
    if not (300 <= len(uni) <= 345):
        errs.append(f"universe 数量 {len(uni)} 超出预期范围 [300,345]")
    sector_covered = sum(1 for s in uni.values() if str(s.get("sector") or "").strip())
    sector_coverage = (sector_covered / len(uni)) if uni else 0.0
    if sector_coverage < SECTOR_COVERAGE_MIN:
        errs.append(
            f"universe sector 覆盖率 {sector_coverage:.1%} ({sector_covered}/{len(uni)}) "
            f"低于 {SECTOR_COVERAGE_MIN:.0%}"
        )

    with open(ACC_PATH, encoding="utf-8") as fp:
        a = json.load(fp)
    today = a.get("last_date")

    if a["cash"] < -1e-2:
        errs.append(f"现金为负 {a['cash']}")

    if len(a["positions"]) > MAX_POSITIONS:
        errs.append(f"持仓数 {len(a['positions'])} 超过 v6 上限 {MAX_POSITIONS}")

    sector_counts: dict[str, int] = {}
    for c, p in a["positions"].items():
        sector = str(p.get("sector") or (uni.get(c) or {}).get("sector") or "").strip()
        if sector:
            sector_counts[sector] = sector_counts.get(sector, 0) + 1
    for sector, cnt in sorted(sector_counts.items()):
        if cnt > MAX_PER_SECTOR:
            errs.append(f"持仓行业 {sector} 数量 {cnt} 超过 MAX_PER_SECTOR={MAX_PER_SECTOR}")

    for c, p in a["positions"].items():
        sh = int(p["shares"])
        if sh % 100 != 0:
            errs.append(f"{c} 股数 {sh} 非100整数倍")
        min_lot = uni[c]["min_lot"] if c in uni else int(p.get("min_lot", 200 if c.startswith("sh688") else 100))
        if sh < min_lot:
            errs.append(f"{c} 股数 {sh} 低于最小买入单位 {min_lot}")
        hold_d = int(p.get("hold", 12))
        if not (5 <= hold_d <= 25):
            errs.append(f"{c} hold={hold_d} 超出 adaptive_12 范围 [5,25]")
        init_stop = p.get("init_stop")
        stop = p.get("stop")
        cost = p.get("cost", 0)
        if init_stop is not None and init_stop >= cost:
            errs.append(f"{c} 初始止损 {init_stop} >= 成本 {cost}")
        if stop is not None and stop >= cost and not p.get("protected_1r", False):
            errs.append(f"{c} 非1R保护止损 {stop} >= 成本 {cost}")
        if p.get("entry_date") == today and p.get("days", 0) > 1:
            errs.append(f"{c} 当日买入 days={p.get('days')}")

    if NAV_PATH.exists():
        with open(NAV_PATH, encoding="utf-8") as fp:
            rows = list(csv.DictReader(fp))
    else:
        rows = []
    nav_map = {r["date"]: r for r in rows}
    if today not in nav_map:
        errs.append(f"nav.csv 缺 {today}")
    elif abs(float(nav_map[today]["nav"]) - a.get("nav", 0)) > 1.0:
        errs.append(f"nav.csv ({nav_map[today]['nav']}) 与 account.nav ({a.get('nav')}) 不一致")

    # Replay trades.jsonl to verify ledger consistency with account.json
    replay_cash = INIT_CASH
    replay_pos: dict[str, int] = {}
    if TRADES_PATH.exists():
        with open(TRADES_PATH, encoding="utf-8") as fp:
            for lineno, raw_line in enumerate(fp, 1):
                if not raw_line.strip():
                    continue
                try:
                    t = json.loads(raw_line)
                except Exception as exc:
                    errs.append(f"trades.jsonl:{lineno} 非法 JSON: {exc}")
                    continue
                if not isinstance(t, dict):
                    errs.append(f"trades.jsonl:{lineno} 非对象")
                    continue
                req_keys = ("date", "code", "side", "shares", "price", "gross", "fee")
                missing = [k for k in req_keys if k not in t]
                if missing:
                    errs.append(f"trades.jsonl:{lineno} 缺字段 {missing}")
                    continue
                note = str(t.get("note", ""))
                if "测试" in note:
                    errs.append(f"trades.jsonl:{lineno} 含测试脏单 note={note!r}")
                side = t.get("side")
                sh = int(t.get("shares", 0))
                px = float(t.get("price", 0))
                gross = float(t.get("gross", 0))
                fee = float(t.get("fee", 0))
                code = str(t.get("code", ""))
                if side not in ("buy", "sell") or sh <= 0 or px <= 0:
                    errs.append(f"trades.jsonl:{lineno} 非法委托 side={side} shares={sh} price={px}")
                    continue
                if side == "buy":
                    replay_cash -= gross + fee
                    replay_pos[code] = replay_pos.get(code, 0) + sh
                else:
                    replay_cash += gross - fee
                    new_sh = replay_pos.get(code, 0) - sh
                    if new_sh < 0:
                        errs.append(f"trades.jsonl:{lineno} 卖出后 {code} 持仓为负 ({new_sh})")
                    elif new_sh == 0:
                        replay_pos.pop(code, None)
                    else:
                        replay_pos[code] = new_sh

    acc_pos = {c: int(p["shares"]) for c, p in a["positions"].items()}
    if replay_pos != acc_pos:
        errs.append(f"trades.jsonl 重放持仓 {replay_pos} != account.positions {acc_pos}")
    if abs(replay_cash - float(a["cash"])) > 1.0:
        errs.append(f"trades.jsonl 重放现金 {replay_cash:.2f} != account.cash {float(a['cash']):.2f}")

    if stage == "post-plan":
        pf = PLANS_DIR / f"{today}.json"
        if not pf.exists():
            errs.append(f"缺 plans/{today}.json")
        else:
            with open(pf, encoding="utf-8") as fp:
                plan = json.load(fp)
            if not isinstance(plan.get("orders"), list):
                errs.append(f"plans/{today}.json orders 不是数组")
            for o in plan.get("orders", []):
                if o.get("type") == "limit_buy":
                    o_stop = o.get("stop")
                    o_price = o.get("price")
                    if o_stop is None or o_price is None:
                        errs.append(f"plan 订单 {o.get('code')} 缺 stop 或 price")
                    elif o_stop >= o_price:
                        errs.append(f"plan 订单 {o.get('code')} 止损 >= 买价")
                    hd = int(o.get("hold_days", 12))
                    if not (5 <= hd <= 25):
                        errs.append(f"plan 订单 {o.get('code')} hold_days={hd} 超出 [5,25]")

    st = load_status()
    total_cnt = int(st.get("total_count") or 0)
    if total_cnt > 0:
        failed_codes = st.get("failed_codes") or {}
        failed_cnt = int(st.get("failed_count") or len(failed_codes))
        max_fail = max(5, int(0.03 * total_cnt))
        if failed_cnt > max_fail:
            errs.append(f"行情更新失败 {failed_cnt}/{total_cnt} 超过阈值 {max_fail}")
        bad_pos = sorted(c for c in a["positions"] if c in failed_codes)
        if bad_pos:
            errs.append(f"持仓标的行情更新失败: {bad_pos}")

    if errs:
        print("自检失败：")
        for e in errs:
            print("  -", e)
        return 1
    print(f"自检通过 {today}（{stage} · v6）：净值 {a.get('nav', 0):,.2f} 现金 {a['cash']:,.2f} 持仓 {len(a['positions'])}/{MAX_POSITIONS} 只")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

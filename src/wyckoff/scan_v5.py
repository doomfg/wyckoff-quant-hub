#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""威科夫 v5 每日扫描（重构修复版）

修复点：
1. B1 三高确认：修复为连续 2 日高/低/收三高（r > p 且 p > pp），与 规则_v5.md 一致。
2. 量比 vr：分母改为前 20 日均量 vs[i-20:i]，不含当日成交量，避免压缩放量倍数。
3. 单独加载 sh000300 输出大盘背景（MA20/MA60/MA200/多空状态）。
4. 显式记录 stale_codes 与 data_freshness，不静默隐藏未更新标的。
5. 输出结构化 JSON：data/wyckoff/scans/{date}.json + latest.json。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.market_data import (
    benchmark_code,
    load_status,
    load_universe,
    read_csv_bars,
    update_all,
)
from src.common.json_utils import dump_json, should_update_latest
from src.common.tz import is_market_closed_sh, sh_timestamp, sh_today_str

SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans_v5"


def prep_indicators(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cs = [r["c"] for r in rows]
    vs = [r["v"] for r in rows]
    for i, r in enumerate(rows):
        r["ma5"] = sum(cs[i - 4 : i + 1]) / 5 if i >= 4 else None
        r["ma10"] = sum(cs[i - 9 : i + 1]) / 10 if i >= 9 else None
        r["ma20"] = sum(cs[i - 19 : i + 1]) / 20 if i >= 19 else None
        r["ma60"] = sum(cs[i - 59 : i + 1]) / 60 if i >= 59 else None
        r["ma200"] = sum(cs[i - 199 : i + 1]) / 200 if i >= 199 else None
        # Fix: prior 20-day avg volume excluding today
        v20_prev = sum(vs[i - 20 : i]) / 20 if i >= 20 else None
        r["vr"] = (r["v"] / v20_prev) if (v20_prev and v20_prev > 0) else None
        r["cp"] = (r["c"] - r["l"]) / (r["h"] - r["l"]) if r["h"] > r["l"] else 0.5
        r["chg"] = (r["c"] / cs[i - 1] - 1) * 100 if i > 0 and cs[i - 1] > 0 else 0.0
        tr = max(
            r["h"] - r["l"],
            abs(r["h"] - cs[i - 1]) if i > 0 else 0.0,
            abs(r["l"] - cs[i - 1]) if i > 0 else 0.0,
        )
        r["tr"] = tr
        r["atr"] = sum(x["tr"] for x in rows[i - 19 : i + 1]) / 20 if i >= 19 else tr
    return rows


def detect_v5_signal(rows: list[dict[str, Any]], i: int) -> str | None:
    """Detect A起涨点 / B1三高确认 at bar index i.

    B1 三高确认 requires 2 consecutive days of higher high, higher low, higher close:
      rows[i] > rows[i-1] AND rows[i-1] > rows[i-2]
    """
    r = rows[i]
    if r.get("ma20") is None or r["ma20"] <= 0:
        return None
    d20 = (r["c"] / r["ma20"] - 1) * 100
    vr = r.get("vr") or 0.0
    if r["chg"] >= 3.0 and vr >= 1.5 and d20 < 3.0 and r["cp"] >= 0.7:
        if i >= 2:
            p, pp = rows[i - 1], rows[i - 2]
            day1_3h = p["h"] > pp["h"] and p["l"] > pp["l"] and p["c"] > pp["c"]
            day2_3h = r["h"] > p["h"] and r["l"] > p["l"] and r["c"] > p["c"]
            if day1_3h and day2_3h:
                return "B1三高确认"
        return "A起涨点"
    return None


def detect_shadow_signal(rows: list[dict[str, Any]], i: int) -> tuple[str | None, list[str]]:
    r = rows[i]
    if r.get("ma20") is None or r["chg"] < 3.0:
        return None, []
    d20 = (r["c"] / r["ma20"] - 1) * 100
    vr = r.get("vr") or 0.0
    reasons: list[str] = []
    if vr < 1.5:
        reasons.append(f"量比{vr:.2f}<1.5")
    if d20 >= 3.0:
        reasons.append(f"距MA20 {d20:.1f}%≥3%")
    if r["cp"] < 0.7:
        reasons.append(f"收盘位{r['cp']:.2f}<0.7")
    if not reasons:
        return None, []
    return "未触发：" + "；".join(reasons), reasons


def build_benchmark_regime(bench_code: str, target_date: str | None = None) -> dict[str, Any]:
    rows = read_csv_bars(bench_code, drop_intraday=True)
    if not rows:
        return {"code": bench_code, "available": False}
    prep_indicators(rows)
    if target_date:
        idx = next((k for k, r in enumerate(rows) if r["date"] == target_date), len(rows) - 1)
    else:
        idx = len(rows) - 1
    r = rows[idx]
    above_ma200 = bool(r["ma200"] and r["c"] > r["ma200"])
    bull_ma = bool(r["ma60"] and r["ma200"] and r["ma60"] > r["ma200"])
    return {
        "code": bench_code,
        "name": "沪深300",
        "available": True,
        "date": r["date"],
        "close": round(r["c"], 2),
        "chg_pct": round(r["chg"], 2),
        "ma20": round(r["ma20"], 2) if r["ma20"] else None,
        "ma60": round(r["ma60"], 2) if r["ma60"] else None,
        "ma200": round(r["ma200"], 2) if r["ma200"] else None,
        "above_ma200": above_ma200,
        "bull_alignment": bull_ma,
        "regime_label": "多头背景(站上MA200)" if above_ma200 else "弱势背景(低于MA200)",
    }


def run(do_update: bool = False, target_date: str | None = None) -> dict[str, Any]:
    if do_update:
        update_all()
    uni = universe_map()
    bench = benchmark_code()

    stock_bars: dict[str, list[dict[str, Any]]] = {}
    latest_dates: dict[str, str] = {}
    for code in uni:
        rows = read_csv_bars(code, drop_intraday=True)
        if len(rows) > 25:
            prep_indicators(rows)
            stock_bars[code] = rows
            latest_dates[code] = rows[-1]["date"]

    canonical_date = target_date or (max(latest_dates.values()) if latest_dates else sh_today_str())
    stale_codes = sorted([c for c, d in latest_dates.items() if d < canonical_date])
    missing_codes = sorted([c for c in uni if c not in stock_bars])

    signals: list[dict[str, Any]] = []
    shadows: list[dict[str, Any]] = []

    for code, meta in uni.items():
        rows = stock_bars.get(code)
        if not rows:
            continue
        idx = next((k for k, r in enumerate(rows) if r["date"] == canonical_date), None)
        if idx is None:
            continue
        r = rows[idx]
        d20 = (r["c"] / r["ma20"] - 1) * 100 if r.get("ma20") else None
        sg = detect_v5_signal(rows, idx)
        if sg:
            low3 = min(x["l"] for x in rows[max(0, idx - 2) : idx + 1])
            signals.append({
                "date": canonical_date,
                "code": code,
                "name": meta["name"],
                "board": meta["board"],
                "signal": sg,
                "close": round(r["c"], 2),
                "chg_pct": round(r["chg"], 2),
                "vr": round(r["vr"], 2) if r["vr"] else None,
                "cp": round(r["cp"], 2),
                "dist_ma20_pct": round(d20, 2) if d20 is not None else None,
                "ma20": round(r["ma20"], 2) if r["ma20"] else None,
                "ma60": round(r["ma60"], 2) if r["ma60"] else None,
                "ma200": round(r["ma200"], 2) if r["ma200"] else None,
                "low_3d": round(low3, 2),
                "atr": round(r["atr"], 3),
                "bull_ma": bool(r["ma60"] and r["ma200"] and r["ma60"] > r["ma200"]),
            })
        else:
            sh_text, sh_reasons = detect_shadow_signal(rows, idx)
            if sh_text:
                shadows.append({
                    "date": canonical_date,
                    "code": code,
                    "name": meta["name"],
                    "close": round(r["c"], 2),
                    "chg_pct": round(r["chg"], 2),
                    "vr": round(r["vr"], 2) if r["vr"] else None,
                    "cp": round(r["cp"], 2),
                    "dist_ma20_pct": round(d20, 2) if d20 is not None else None,
                    "sig": sh_text,
                    "reasons": sh_reasons,
                })

    regime = build_benchmark_regime(bench, canonical_date)
    upd_status = load_status()

    result = {
        "date": canonical_date,
        "generated_at": sh_timestamp(),
        "universe_size": len(uni),
        "scanned_count": sum(1 for c in stock_bars if any(r["date"] == canonical_date for r in stock_bars[c])),
        "stale_codes": stale_codes,
        "stale_details": {c: {"name": uni[c]["name"], "last_date": latest_dates[c]} for c in stale_codes},
        "missing_codes": missing_codes,
        "data_freshness": "ok" if (not stale_codes and not missing_codes) else "degraded",
        "benchmark": regime,
        "signals_count": len(signals),
        "signals": signals,
        "shadows_count": len(shadows),
        "shadows": shadows,
        "update_meta": {
            "updated_at": upd_status.get("updated_at"),
            "market_closed": is_market_closed_sh(),
            "refetched_full_count": upd_status.get("refetched_full_count", 0),
        },
        "baseline_note": "v5 历史基准（旧口径）：45只A股池 517笔 持有20日胜率 66.4%（随机基准 50.2%）。待 Milestone 2 重学原著后重构 v6。",
    }

    with open(SCANS_DIR / f"{canonical_date}.json", "w", encoding="utf-8") as fp:
        dump_json(result, fp, ensure_ascii=False, indent=2)
    if should_update_latest(SCANS_DIR / "latest.json", canonical_date, target_date):
        with open(SCANS_DIR / "latest.json", "w", encoding="utf-8") as fp:
            dump_json(result, fp, ensure_ascii=False, indent=2)

    print(
        f"[wyckoff_scan_v5] {canonical_date} | scanned={result['scanned_count']}/{result['universe_size']} "
        f"| signals={len(signals)} | shadows={len(shadows)} | stale={len(stale_codes)} "
        f"| HS300={regime.get('close')} ({regime.get('regime_label')})"
    )
    if stale_codes:
        print("  STALE:", result["stale_details"])
    for s in signals:
        print(f"  HIT {s['code']} {s['name']} {s['signal']} close={s['close']} chg={s['chg_pct']:+.2f}% vr={s['vr']} cp={s['cp']}")
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Legacy Wyckoff v5 daily scan (isolated output)")
    ap.add_argument("--date", default=None, help="Target date YYYY-MM-DD")
    ap.add_argument("--update", action="store_true", help="Refresh market data before scanning")
    args = ap.parse_args()
    run(do_update=args.update, target_date=args.date)

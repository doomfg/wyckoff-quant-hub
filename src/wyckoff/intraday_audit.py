#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""威科夫关键日 5 分钟线微观体检（影子观察层，零破坏现役 v6 交易内核）。

只针对当日关键标的（通过 v6 的 signals + 当前持仓 positions + 黄金坑 top10 + 拦截 top5，上限 30 只）
拉取免费的腾讯 m5 分钟线（ifzq.gtimg.cn），提取客观日内威科夫微观特征：
- tail30_vol_pct / tail30_ret_pct / tail30_ret_share_pct（尾盘 30 分钟突袭度）
- vwap / close_vs_vwap_pct / above_vwap_ratio_pct（均价线承接度）
- up_bar_vol_share_pct（阳线成交量占比）
- dd_from_high_pct / first30_ret_pct / limit_touch_count / limit_open_count（分歧与炸板）
输出精简 JSON 至 data/wyckoff/intraday_audit/{date}.json 与 latest.json，供工作台徽章展示。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import dump_json, should_update_latest
from src.common.market_data import read_csv_bars, universe_map
from src.common.tz import sh_timestamp

SCANS_DIR = REPO_ROOT / "data" / "wyckoff" / "scans"
ACC_PATH = REPO_ROOT / "data" / "wyckoff" / "paper" / "account.json"
OUT_DIR = REPO_ROOT / "data" / "wyckoff" / "intraday_audit"
MAX_TARGETS = 30
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0"


def fetch_tencent_m5(code: str, target_date: str, timeout: int = 8) -> list[dict[str, Any]]:
    """Fetch Tencent m5 bars for target_date (exact verified column order: ts, o, c, h, l, vol_lots)."""
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={code},m5,,320"
    day_prefix = target_date.replace("-", "")
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            raw = ((d.get("data") or {}).get(code) or {}).get("m5") or []
            bars: list[dict[str, Any]] = []
            for row in raw:
                if len(row) < 6:
                    continue
                ts = str(row[0])
                if not ts.startswith(day_prefix):
                    continue
                bars.append({
                    "t": ts,
                    "o": float(row[1]),
                    "c": float(row[2]),
                    "h": float(row[3]),
                    "l": float(row[4]),
                    "v": float(row[5]),  # lots (手)
                })
            bars.sort(key=lambda x: x["t"])
            return bars
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(0.6)
    if last_err:
        raise last_err
    return []


def analyze_m5_bars(
    bars: list[dict[str, Any]],
    prev_close: float | None = None,
    limit_pct: float = 10.0,
) -> dict[str, Any] | None:
    """Compute objective intraday Wyckoff microstructure metrics and badge from 5m bars."""
    if not bars or len(bars) < 24:
        return None
    total_vol = sum(float(b["v"]) for b in bars)
    if total_vol <= 0:
        return None

    open_day = float(bars[0]["o"])
    close_last = float(bars[-1]["c"])
    day_high = max(float(b["h"]) for b in bars)
    if open_day <= 0 or day_high <= 0:
        return None

    # Typical-price weighted cumulative VWAP
    cum_v = 0.0
    cum_pv = 0.0
    above_cnt = 0
    for b in bars:
        v = float(b["v"])
        tp = (float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0
        cum_v += v
        cum_pv += tp * v
        c_vwap = (cum_pv / cum_v) if cum_v > 0 else tp
        if float(b["c"]) >= c_vwap:
            above_cnt += 1
    vwap = (cum_pv / cum_v) if cum_v > 0 else close_last
    if vwap <= 0:
        return None

    tail_bars = bars[-6:]  # last 30 minutes (14:35..15:00)
    first_bars = bars[:6]  # first 30 minutes (09:35..10:00)
    tail_vol = sum(float(b["v"]) for b in tail_bars)
    tail_open = float(tail_bars[0]["o"])
    tail30_vol_pct = tail_vol / total_vol * 100.0
    tail30_ret_pct = (close_last / tail_open - 1.0) * 100.0 if tail_open > 0 else 0.0
    if close_last > open_day:
        denom = max(close_last - open_day, 0.005 * close_last)
        tail30_ret_share_pct: float | None = round((close_last - tail_open) / denom * 100.0, 1)
    else:
        tail30_ret_share_pct = None

    first_open = float(first_bars[0]["o"])
    first_close = float(first_bars[-1]["c"])
    first30_ret_pct = (first_close / first_open - 1.0) * 100.0 if first_open > 0 else 0.0

    close_vs_vwap_pct = (close_last / vwap - 1.0) * 100.0
    above_vwap_ratio_pct = above_cnt / len(bars) * 100.0
    up_vol = sum(float(b["v"]) for b in bars if float(b["c"]) >= float(b["o"]))
    up_bar_vol_share_pct = up_vol / total_vol * 100.0
    dd_from_high_pct = (day_high - close_last) / day_high * 100.0

    # Guard against historical unadjusted 5m vs qfq prev_close ex-rights mismatch
    ex_rights_mismatch = False
    eff_prev_close = prev_close
    if eff_prev_close is not None and eff_prev_close > 0:
        open_gap = abs(open_day / eff_prev_close - 1.0)
        if open_gap > (float(limit_pct) / 100.0 + 0.05):
            ex_rights_mismatch = True
            eff_prev_close = None

    # Exact A-share half-tick limit-up touch & open (board-break) counts
    limit_touch_count = 0
    limit_open_count = 0
    if eff_prev_close is not None and eff_prev_close > 0:
        lim_px = round(eff_prev_close * (1.0 + float(limit_pct) / 100.0) + 1e-8, 2) - 0.005
        for b in bars:
            if float(b["h"]) >= lim_px:
                limit_touch_count += 1
                if float(b["c"]) < lim_px:
                    limit_open_count += 1

    # Classification badge
    if (dd_from_high_pct >= 3.0 and (close_vs_vwap_pct < 0.0 or limit_open_count >= 2)) or (
        close_vs_vwap_pct < -0.5 and up_bar_vol_share_pct < 45.0
    ):
        badge, level = "隐蔽派发", "bad"
    elif tail30_vol_pct >= 28.0 or (tail30_ret_pct >= 1.8 and above_vwap_ratio_pct < 45.0):
        badge, level = "尾盘突袭", "warn"
    elif dd_from_high_pct >= 2.2 or limit_open_count >= 1:
        badge, level = "冲高分歧", "warn"
    elif above_vwap_ratio_pct >= 60.0 and close_vs_vwap_pct >= 0.0 and dd_from_high_pct < 2.2:
        badge, level = "健康推升", "ok"
    else:
        badge, level = "中性震荡", "muted"

    summary = (
        f"{badge} | 尾盘30m量占 {tail30_vol_pct:.1f}% 涨幅 {tail30_ret_pct:+.2f}% | "
        f"站VWAP {above_vwap_ratio_pct:.0f}% (收 {close_vs_vwap_pct:+.2f}%) | "
        f"阳量 {up_bar_vol_share_pct:.0f}% | 高点回撤 {dd_from_high_pct:.2f}%"
    )
    if limit_open_count > 0:
        summary += f" | 触板{limit_touch_count}次/炸板{limit_open_count}次"

    out_item: dict[str, Any] = {
        "bars_count": len(bars),
        "vwap": round(vwap, 3),
        "tail30_vol_pct": round(tail30_vol_pct, 1),
        "tail30_ret_pct": round(tail30_ret_pct, 2),
        "tail30_ret_share_pct": tail30_ret_share_pct,
        "close_vs_vwap_pct": round(close_vs_vwap_pct, 2),
        "above_vwap_ratio_pct": round(above_vwap_ratio_pct, 1),
        "up_bar_vol_share_pct": round(up_bar_vol_share_pct, 1),
        "dd_from_high_pct": round(dd_from_high_pct, 2),
        "first30_ret_pct": round(first30_ret_pct, 2),
        "limit_touch_count": limit_touch_count,
        "limit_open_count": limit_open_count,
        "badge": badge,
        "level": level,
        "summary": summary,
    }
    if ex_rights_mismatch:
        out_item["ex_rights_mismatch"] = True
    return out_item


def _prev_close_before(code: str, target_date: str) -> float | None:
    try:
        rows = read_csv_bars(code, drop_intraday=False)
        for i in range(len(rows) - 1, -1, -1):
            if rows[i]["date"] < target_date and rows[i]["c"] > 0:
                return float(rows[i]["c"])
    except Exception:
        return None
    return None


def _collect_targets(scan: dict[str, Any], acc: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect deduplicated critical-day targets capped at MAX_TARGETS."""
    seen: dict[str, list[str]] = {}

    def add(code: str, role: str) -> None:
        if not code:
            return
        if code in seen:
            if role not in seen[code]:
                seen[code].append(role)
            return
        if len(seen) < MAX_TARGETS:
            seen[code] = [role]

    for s in scan.get("signals") or []:
        add(str(s.get("code", "")), "signal")
    for code in (acc.get("positions") or {}).keys():
        add(str(code), "position")
    for g in (scan.get("golden_pits") or [])[:10]:
        add(str(g.get("code", "")), "golden_pit")
    for v in (scan.get("vetoed_signals") or [])[:5]:
        add(str(v.get("code", "")), "vetoed")

    return [(c, "+".join(roles)) for c, roles in seen.items()]


def run(target_date: str | None = None) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    scan_path = (SCANS_DIR / f"{target_date}.json") if target_date else (SCANS_DIR / "latest.json")
    with open(scan_path, encoding="utf-8") as fp:
        scan = json.load(fp)
    dt = str(scan["date"])
    if ACC_PATH.exists():
        with open(ACC_PATH, encoding="utf-8") as fp:
            acc = json.load(fp)
    else:
        acc = {}
    uni = universe_map()

    targets = _collect_targets(scan, acc)
    items: dict[str, Any] = {}
    failed_codes: list[str] = []

    def work(code: str, role: str) -> tuple[str, dict[str, Any] | None, str | None]:
        try:
            bars = fetch_tencent_m5(code, dt)
            prev_c = _prev_close_before(code, dt)
            lim_pct = float((uni.get(code) or {}).get("limit_pct", 10.0))
            res = analyze_m5_bars(bars, prev_close=prev_c, limit_pct=lim_pct)
            if res is None:
                return code, None, f"bars={len(bars)}"
            res["code"] = code
            res["name"] = (uni.get(code) or {}).get("name", code)
            res["role"] = role
            res["date"] = dt
            return code, res, None
        except Exception as e:
            return code, None, f"{type(e).__name__}:{str(e)[:80]}"

    if targets:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(work, c, role) for c, role in targets]
            for fut in as_completed(futs):
                code, res, err = fut.result()
                if res is not None:
                    items[code] = res
                else:
                    failed_codes.append(f"{code}({err})")

    counts_by_badge: dict[str, int] = {}
    for it in items.values():
        b = it["badge"]
        counts_by_badge[b] = counts_by_badge.get(b, 0) + 1

    payload = {
        "date": dt,
        "generated_at": sh_timestamp(),
        "source": "tencent_m5",
        "mode": "shadow_audit_only",
        "target_count": len(targets),
        "audited_count": len(items),
        "failed_codes": sorted(failed_codes),
        "counts_by_badge": counts_by_badge,
        "items": dict(sorted(items.items())),
    }
    if targets and not items:
        print(
            f"[intraday_audit] {dt} | ERROR: all {len(targets)} targets failed; preserving previous latest.json",
            file=sys.stderr,
        )
    else:
        with open(OUT_DIR / f"{dt}.json", "w", encoding="utf-8") as fp:
            dump_json(payload, fp, ensure_ascii=False, indent=2)
        if should_update_latest(OUT_DIR / "latest.json", dt, target_date):
            with open(OUT_DIR / "latest.json", "w", encoding="utf-8") as fp:
                dump_json(payload, fp, ensure_ascii=False, indent=2)

    print(
        f"[intraday_audit] {dt} | audited={len(items)}/{len(targets)} | "
        f"failed={len(failed_codes)} | badges={counts_by_badge}"
    )
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Wyckoff 5m intraday critical-day audit")
    ap.add_argument("--date", default=None, help="Target date YYYY-MM-DD")
    args = ap.parse_args()
    res_payload = run(target_date=args.date)
    raise SystemExit(1 if res_payload.get("target_count", 0) > 0 and res_payload.get("audited_count", 0) == 0 else 0)

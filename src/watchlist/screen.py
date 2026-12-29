#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""高分红科技股估值监控（重构版）

特性：
- 配置集中在 config/watchlist_tech.json
- 动态识别最新完整年报与最新 YTD 季报进行年化（无硬编码年份）
- 正确处理 sh/sz/bj 交易所前缀
- 同时输出结构化 JSON（data/watchlist/{date}.json + latest.json）与 Markdown
"""
from __future__ import annotations

import gzip
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.tz import sh_timestamp, sh_today, sh_today_str

CONFIG_PATH = REPO_ROOT / "config" / "watchlist_tech.json"
OUT_DIR = REPO_ROOT / "data" / "watchlist"
OUT_DIR.mkdir(parents=True, exist_ok=True)
H = {"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}


def exchange_prefix(code: str) -> str:
    if code.startswith("6"):
        return "sh"
    if code.startswith(("0", "3")):
        return "sz"
    if code.startswith(("4", "8", "9")):
        return "bj"
    return "sz"


def fetch(url: str, retries: int = 3) -> str | None:
    for attempt in range(retries):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=20)
            b = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                b = gzip.decompress(b)
            return b.decode("utf-8-sig", "ignore")
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return None


def fetch_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    q = ",".join(exchange_prefix(c) + c for c in codes)
    t = fetch("http://qt.gtimg.cn/q=" + q) or ""
    out: dict[str, dict[str, Any]] = {}
    for line in t.strip().split(";"):
        if "=" not in line:
            continue
        v = line.split("=")[1].strip('"').split("~")
        if len(v) < 50:
            continue
        try:
            out[v[2]] = {
                "name": v[1],
                "price": float(v[3]),
                "chg_pct": float(v[32] or 0),
                "pe_ttm": float(v[39] or 0),
                "pb": float(v[46] or 0),
                "mcap_yi": float(v[45] or 0),
                "trade_time": v[30][:8] if len(v[30]) >= 8 else "",
            }
        except Exception:
            continue
    return out


def fetch_deduct_history(code: str) -> dict[str, float]:
    u = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?reportName=RPT_DMSK_FN_INCOME&columns=ALL"
        f"&filter=(SECURITY_CODE%3D%22{code}%22)"
        "&pageSize=20&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
    )
    t = fetch(u)
    res: dict[str, float] = {}
    if not t:
        return res
    try:
        d = json.loads(t)
        for x in (d.get("result") or {}).get("data") or []:
            rd = (x.get("REPORT_DATE") or "")[:10]
            val = x.get("DEDUCT_PARENT_NETPROFIT")
            if rd and val is not None:
                res[rd] = float(val) / 1e8
    except Exception:
        pass
    return res


def dynamic_annualize(reports: dict[str, float]) -> tuple[float | None, int | None, str]:
    """Infer target full-year profit dynamically from latest YTD report and prior FY."""
    if not reports:
        return None, None, "无财务数据"
    dates = sorted(reports.keys(), reverse=True)
    latest_rd = dates[0]
    latest_yr = int(latest_rd[:4])
    latest_md = latest_rd[5:]
    # If latest report IS a full-year report, use it directly
    if latest_md == "12-31":
        return reports[latest_rd], latest_yr, f"FY{latest_yr}实绩"
    prev_fy = f"{latest_yr - 1}-12-31"
    prev_same = f"{latest_yr - 1}-{latest_md}"
    if prev_fy in reports and prev_same in reports and reports[prev_same] > 0:
        est = reports[latest_rd] * reports[prev_fy] / reports[prev_same]
        return est, latest_yr, f"按{latest_rd}同比年化"
    # Fallback: simple linear annualization
    months = {"03-31": 3, "06-30": 6, "09-30": 9}.get(latest_md)
    if months and reports[latest_rd] > 0:
        return reports[latest_rd] * 12 / months, latest_yr, f"按{latest_rd}线性年化"
    return None, latest_yr, "同比基数失真/不足"


def run(target_date: str | None = None, print_only: bool = False) -> int:
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    stocks = cfg["stocks"]
    est_ovr = cfg.get("est_override") or {}
    ovr_year = est_ovr.get("est_year")
    ovr_vals = est_ovr.get("values_yi") or {}

    dt = target_date or sh_today_str()
    codes = [s["code"] for s in stocks]
    quotes = fetch_quotes(codes)
    with ThreadPoolExecutor(max_workers=6) as ex:
        histories = list(ex.map(fetch_deduct_history, codes))

    items: list[dict[str, Any]] = []
    for s, hist in zip(stocks, histories):
        code = s["code"]
        qq = quotes.get(code)
        if not qq or qq["price"] <= 0:
            continue
        price, mcap, pb = qq["price"], qq["mcap_yi"], qq["pb"]
        shares_yi = mcap / price if price > 0 else 0
        auto_est, est_yr, est_src = dynamic_annualize(hist)
        # Apply manual override only when est_year matches target estimation year
        use_yr = est_yr or sh_today().year
        if ovr_year == use_yr and code in ovr_vals:
            e = float(ovr_vals[code])
            est_src = f"人工修正({use_yr}E)"
        else:
            e = auto_est

        lo, hi = float(s["pe_low"]), float(s["pe_high"])
        typ = s["type"]
        normal = s.get("normal_profit_yi")
        if typ == "PB":
            bv = mcap / pb if pb > 0 else 0
            buy = lo * bv / shares_yi if shares_yi > 0 else 0
            watch = hi * bv / shares_yi if shares_yi > 0 else 0
            fwd_pe = None
            val_metric = f"PB {pb:.2f}"
        else:
            base = float(normal) if normal else e
            if not base or base <= 0 or shares_yi <= 0:
                continue
            buy = base * lo / shares_yi
            watch = base * hi / shares_yi
            fwd_pe = round(mcap / e, 1) if e and e > 0 else None
            val_metric = f"{use_yr}E PE {fwd_pe:.1f}x" if fwd_pe else "-"
        heavy = buy * 0.88
        dist_pct = (price / buy - 1) * 100 if buy > 0 else 999.0

        if price <= heavy:
            zone = "重仓区"
        elif price <= buy:
            zone = "买入区"
        elif price <= watch:
            zone = "观察区"
        else:
            zone = "偏高"

        items.append({
            "code": code,
            "symbol": exchange_prefix(code) + code,
            "name": s["name"],
            "type": typ,
            "price": round(price, 2),
            "chg_pct": round(qq["chg_pct"], 2),
            "mcap_yi": round(mcap, 1),
            "pe_ttm": round(qq["pe_ttm"], 1) if qq["pe_ttm"] else None,
            "pb": round(pb, 2) if pb else None,
            "est_year": use_yr,
            "est_profit_yi": round(e, 2) if e is not None else None,
            "est_source": est_src,
            "fwd_pe": fwd_pe,
            "val_metric": val_metric,
            "buy_price": round(buy, 2),
            "heavy_price": round(heavy, 2),
            "watch_high": round(watch, 2),
            "dist_to_buy_pct": round(dist_pct, 1),
            "range_low": lo,
            "range_high": hi,
            "range_label": f"{lo:g}-{hi:g}x",
            "zone": zone,
            "note": s["note"],
        })

    items.sort(key=lambda x: x["dist_to_buy_pct"])
    for idx, it in enumerate(items, 1):
        it["priority"] = idx

    payload = {
        "date": dt,
        "generated_at": sh_timestamp(),
        "total_count": len(items),
        "in_buy_or_heavy": sum(1 for x in items if x["zone"] in ("重仓区", "买入区")),
        "in_watch": sum(1 for x in items if x["zone"] == "观察区"),
        "items": items,
    }

    lines = [
        f"# 高分红科技股估值监控 · 优先级排序（{dt}）", "",
        "> 瑞芯微模板：持续盈利 + 愿意分红 + 低融资 + 仍在成长。点位为估值锚，非价格预测。", "",
        "| 优先级 | 公司 | 现价 | 买入位 | 距买点 | 重仓位 | 合理区间 | 当期估值 | 区域 | 说明 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in items:
        lines.append(
            f"| {r['priority']} | {r['name']} | {r['price']:.2f} | **{r['buy_price']:.2f}** | "
            f"{r['dist_to_buy_pct']:+.1f}% | {r['heavy_price']:.2f} | {r['range_label']} | "
            f"{r['val_metric']} | {r['zone']} | {r['note']} |"
        )
    lines.extend(["", "*数据源：腾讯行情 / 东方财富数据中心。技术参考，不构成投资建议。*"])
    md = "\n".join(lines)

    if print_only:
        print(md)
        return 0

    with open(OUT_DIR / f"{dt}.json", "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    with open(OUT_DIR / "latest.json", "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    with open(OUT_DIR / f"{dt}.md", "w", encoding="utf-8") as fp:
        fp.write(md)
    print(f"[watchlist] saved {dt} ({len(items)} stocks, buy/heavy={payload['in_buy_or_heavy']})")
    return 0 if items else 1


if __name__ == "__main__":
    dt_arg = sys.argv[sys.argv.index("--date") + 1] if "--date" in sys.argv else None
    raise SystemExit(run(target_date=dt_arg, print_only="--print" in sys.argv))

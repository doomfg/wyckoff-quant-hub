#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compile structured JSON data from all 4 retained modules into docs/data/ for GitHub Pages."""
from __future__ import annotations

import csv
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import atomic_write_json
from src.common.market_data import load_status
from src.common.tz import sh_timestamp

DATA_ROOT = REPO_ROOT / "data"
DOCS_DATA = REPO_ROOT / "docs" / "data"


def _read_json(p: Path) -> Any | None:
    if not p.exists():
        return None
    try:
        with open(p, encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return None


def _read_jsonl(p: Path, limit: int = 200) -> list[dict[str, Any]]:
    if not p.exists():
        return []
    rows = []
    with open(p, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows[-limit:]


def build() -> dict[str, Any]:
    DOCS_DATA.parent.mkdir(parents=True, exist_ok=True)
    DOCS_DATA.mkdir(parents=True, exist_ok=True)
    stage_dir = DOCS_DATA.parent / f".staging_{DOCS_DATA.name}_{os.getpid()}"
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    try:
        for sub in ("bottom", "watchlist", "wyckoff", "liquidity"):
            (stage_dir / sub).mkdir(parents=True, exist_ok=True)

        # 1. Market Bottom 5D
        bm_dir = DATA_ROOT / "bottom" / "data_v2"
        bm_dates: list[str] = []
        bm_history: list[dict[str, Any]] = []
        bm_latest: dict[str, Any] | None = None
        if bm_dir.exists():
            for p in sorted(bm_dir.glob("*.json")):
                obj = _read_json(p)
                if not obj or "date" not in obj:
                    continue
                dt = obj["date"]
                bm_dates.append(dt)
                atomic_write_json(stage_dir / "bottom" / f"{dt}.json", obj, ensure_ascii=False)
                dims = obj.get("dimensions") or {}
                bm_history.append({
                    "date": dt,
                    "total": obj.get("total_capped", obj.get("total")),
                    "raw_total": obj.get("total"),
                    "hs300": (obj.get("index") or {}).get("close"),
                    "pe": (obj.get("index") or {}).get("pe"),
                    "level": obj.get("level"),
                    "credit": (dims.get("信贷") or {}).get("score"),
                    "cycle": (dims.get("周期") or {}).get("score"),
                    "policy_dir": (dims.get("政策方向") or {}).get("score"),
                    "policy_impl": (dims.get("政策落地") or {}).get("score"),
                    "sentiment": (dims.get("情绪") or {}).get("score"),
                })
                bm_latest = obj
        bm_dates = sorted(set(bm_dates), reverse=True)
        atomic_write_json(stage_dir / "bottom_history.json", bm_history, ensure_ascii=False)

        # 2. High-Dividend Tech Watchlist
        wl_dir = DATA_ROOT / "watchlist"
        wl_dates: list[str] = []
        wl_latest: dict[str, Any] | None = None
        if wl_dir.exists():
            for p in sorted(wl_dir.glob("20??-??-??.json")):
                obj = _read_json(p)
                if not obj or "date" not in obj:
                    continue
                dt = obj["date"]
                wl_dates.append(dt)
                atomic_write_json(stage_dir / "watchlist" / f"{dt}.json", obj, ensure_ascii=False)
                wl_latest = obj
        wl_dates = sorted(set(wl_dates), reverse=True)

        # 3. Wyckoff scans + paper trading
        scan_dir = DATA_ROOT / "wyckoff" / "scans"
        paper_dir = DATA_ROOT / "wyckoff" / "paper"
        trades = _read_jsonl(paper_dir / "trades.jsonl", limit=300)
        trades_rev = list(reversed(trades))
        all_shadows = _read_jsonl(paper_dir / "shadows.jsonl", limit=500)
        paper_state = _read_json(paper_dir / "latest_state.json") or {}
        init_cash = float(paper_state.get("init_cash") or 1_000_000.0)
        nav_rows: list[dict[str, Any]] = []
        nav_csv = paper_dir / "nav.csv"
        if nav_csv.exists():
            with open(nav_csv, encoding="utf-8") as fp:
                for r in csv.DictReader(fp):
                    try:
                        nav_rows.append({
                            "date": r["date"],
                            "nav": float(r["nav"]),
                            "cash": float(r["cash"]),
                            "mv": float(r["mv"]),
                            "ret_pct": round((float(r["nav"]) / init_cash - 1) * 100, 2),
                        })
                    except Exception:
                        continue

        wy_dates_set: set[str] = set()
        scans_by_date: dict[str, dict[str, Any]] = {}
        if scan_dir.exists():
            for p in sorted(scan_dir.glob("20??-??-??.json")):
                obj = _read_json(p)
                if obj and "date" in obj:
                    scans_by_date[obj["date"]] = obj
                    wy_dates_set.add(obj["date"])
        plans_by_date: dict[str, dict[str, Any]] = {}
        plans_dir = paper_dir / "plans"
        if plans_dir.exists():
            for p in sorted(plans_dir.glob("20??-??-??.json")):
                obj = _read_json(p)
                if obj and "date" in obj:
                    plans_by_date[obj["date"]] = obj
                    wy_dates_set.add(obj["date"])

        ia_dir = DATA_ROOT / "wyckoff" / "intraday_audit"
        ia_by_date: dict[str, dict[str, Any]] = {}
        if ia_dir.exists():
            for p in sorted(ia_dir.glob("20??-??-??.json")):
                obj = _read_json(p)
                if obj and "date" in obj:
                    ia_by_date[obj["date"]] = obj
        ia_latest = _read_json(ia_dir / "latest.json") if ia_dir.exists() else None

        wy_dates = sorted(wy_dates_set, reverse=True)
        wy_latest: dict[str, Any] = {}
        for idx, dt in enumerate(wy_dates):
            sh_day = [s for s in all_shadows if s.get("date") == dt]
            sc = scans_by_date.get(dt)
            pl = plans_by_date.get(dt)
            ia = ia_by_date.get(dt)
            ps_day = paper_state if paper_state.get("date") == dt else None
            # For the latest Wyckoff date, attach fallback paper_state/intraday_audit BEFORE writing
            # so docs/data/wyckoff/{latest_dt}.json and docs/data/latest.json["wyckoff"] stay identical.
            if idx == 0:
                if not ps_day and paper_state:
                    ps_day = paper_state
                if not ia and ia_latest:
                    ia = ia_latest
            bundle = {
                "date": dt,
                "scan": sc,
                "plan": pl,
                "shadows": sc.get("shadows", sh_day) if sc else sh_day,
                "paper_state": ps_day,
                "intraday_audit": ia,
            }
            atomic_write_json(stage_dir / "wyckoff" / f"{dt}.json", bundle, ensure_ascii=False)
            if idx == 0:
                wy_latest = bundle

        atomic_write_json(stage_dir / "wyckoff_nav.json", {
            "nav_history": nav_rows,
            "paper_state": paper_state,
            "trades": trades_rev,
            "recent_shadows": list(reversed(all_shadows[-80:])),
        }, ensure_ascii=False)

        # 4. US & China Liquidity Monitor
        liq_dir = DATA_ROOT / "liquidity"
        liq_dates: list[str] = []
        liq_latest: dict[str, Any] | None = None
        if liq_dir.exists():
            for p in sorted(liq_dir.glob("20??-??-??.json")):
                obj = _read_json(p)
                if not obj or "date" not in obj:
                    continue
                dt = obj["date"]
                liq_dates.append(dt)
                atomic_write_json(stage_dir / "liquidity" / f"{dt}.json", obj, ensure_ascii=False)
                liq_latest = obj
            if liq_latest is None:
                liq_latest = _read_json(liq_dir / "latest.json")
        liq_dates = sorted(set(liq_dates), reverse=True)
        us_hist = _read_json(liq_dir / "us_history.json") or []
        cn_hist = _read_json(liq_dir / "cn_history.json") or []
        liq_history = {"us": us_hist, "cn": cn_hist}
        atomic_write_json(stage_dir / "liquidity_history.json", liq_history, ensure_ascii=False)

        all_dates = sorted(set(bm_dates) | set(wl_dates) | set(wy_dates) | set(liq_dates), reverse=True)
        market_status = load_status()
        ia_cur = (wy_latest or {}).get("intraday_audit") or ia_latest or {}

        manifest = {
            "generated_at": sh_timestamp(),
            "timezone": "Asia/Shanghai",
            "wyckoff_version": (wy_latest.get("scan") or {}).get("version", "v6"),
            "dates": {
                "all": all_dates,
                "bottom": bm_dates,
                "watchlist": wl_dates,
                "wyckoff": wy_dates,
                "liquidity": liq_dates,
            },
            "latest_dates": {
                "bottom": bm_dates[0] if bm_dates else None,
                "watchlist": wl_dates[0] if wl_dates else None,
                "wyckoff": wy_dates[0] if wy_dates else None,
                "liquidity": liq_dates[0] if liq_dates else None,
            },
            "data_health": {
                "market_canonical_date": market_status.get("canonical_latest_date"),
                "market_updated_at": market_status.get("updated_at"),
                "market_total": market_status.get("total_count"),
                "market_stale_count": market_status.get("stale_count", 0),
                "market_failed_count": market_status.get("failed_count", 0),
                "market_stale_details": market_status.get("stale_details", {}),
                "bottom_health": (bm_latest or {}).get("data_health", {}),
                "policy_alerts": (bm_latest or {}).get("policy_alerts", {}),
                "watchlist_health": (wl_latest or {}).get("data_health", {}),
                "liquidity_health": (liq_latest or {}).get("data_health", {}),
                "wyckoff_intraday_health": {
                    "date": ia_cur.get("date"),
                    "audited_count": ia_cur.get("audited_count", 0),
                    "target_count": ia_cur.get("target_count", 0),
                    "failed_count": len(ia_cur.get("failed_codes") or []),
                },
            },
        }
        atomic_write_json(stage_dir / "manifest.json", manifest, ensure_ascii=False, indent=2)

        latest = {
            "manifest": manifest,
            "bottom": bm_latest,
            "bottom_history": bm_history,
            "watchlist": wl_latest,
            "wyckoff": wy_latest,
            "wyckoff_nav": {
                "nav_history": nav_rows,
                "paper_state": paper_state,
                "trades": trades_rev,
                "recent_shadows": list(reversed(all_shadows[-80:])),
            },
            "liquidity": liq_latest,
            "liquidity_history": liq_history,
        }
        atomic_write_json(stage_dir / "latest.json", latest, ensure_ascii=False)

        # Swap completed staging outputs into DOCS_DATA atomically per subdir/file
        for sub in ("bottom", "watchlist", "wyckoff", "liquidity"):
            dst = DOCS_DATA / sub
            if dst.exists():
                shutil.rmtree(dst)
            shutil.move(str(stage_dir / sub), str(dst))
        for fname in ("bottom_history.json", "wyckoff_nav.json", "liquidity_history.json", "manifest.json", "latest.json"):
            os.replace(stage_dir / fname, DOCS_DATA / fname)
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)

    print(
        f"[build_site] built docs/data/ | dates: bottom={len(bm_dates)} "
        f"watchlist={len(wl_dates)} wyckoff={len(wy_dates)} liquidity={len(liq_dates)} | latest={all_dates[0] if all_dates else '-'}"
    )
    return manifest


if __name__ == "__main__":
    build()

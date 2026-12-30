#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified daily runner for US & China Liquidity & Credit Risk monitors."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.common.json_utils import dump_json
from src.common.tz import sh_timestamp, sh_today_str
from src.liquidity import cn_liquidity, us_liquidity

OUT_DIR = REPO_ROOT / "data" / "liquidity"


def _load_fallback(path: Path) -> dict[str, Any] | None:
    if path.exists():
        try:
            with open(path, encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                return data
        except Exception:
            return None
    return None


def _mark_stale_fallback(obj: dict[str, Any] | None) -> dict[str, Any]:
    if not obj:
        return {}
    out = dict(obj)
    out["stale_fallback"] = True
    return out


def run() -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    today_s = sh_today_str()
    errs: dict[str, str] = {}

    try:
        us = us_liquidity.run()
    except Exception as e:
        errs["us"] = f"{type(e).__name__}: {str(e)[:120]}"
        us = _mark_stale_fallback(_load_fallback(OUT_DIR / "us" / "latest.json"))

    try:
        cn = cn_liquidity.run()
    except Exception as e:
        errs["cn"] = f"{type(e).__name__}: {str(e)[:120]}"
        cn = _mark_stale_fallback(_load_fallback(OUT_DIR / "cn" / "latest.json"))

    us_h = us.get("data_health") or {}
    cn_h = cn.get("data_health") or {}
    us_ok = sum(1 for v in us_h.values() if v == "ok")
    cn_ok = sum(1 for v in cn_h.values() if v == "ok")
    merged = {
        "date": today_s,
        "generated_at": sh_timestamp(),
        "us": us,
        "cn": cn,
        "errors": errs,
        "data_health": {
            "us_ok": us_ok,
            "us_total": len(us_h),
            "cn_ok": cn_ok,
            "cn_total": len(cn_h),
            "us_stale_fallback": bool(us.get("stale_fallback")),
            "cn_stale_fallback": bool(cn.get("stale_fallback")),
            "errors": errs,
        },
    }
    if not ("us" in errs and "cn" in errs):
        with open(OUT_DIR / f"{today_s}.json", "w", encoding="utf-8") as fp:
            dump_json(merged, fp, ensure_ascii=False, indent=2)
        with open(OUT_DIR / "latest.json", "w", encoding="utf-8") as fp:
            dump_json(merged, fp, ensure_ascii=False, indent=2)
    else:
        print(
            f"[liquidity] {today_s} | ERROR: both US and CN liquidity failed; preserving previous latest.json",
            file=sys.stderr,
        )
    print(
        f"[liquidity] {today_s} | US={us.get('overall_label', '-')} ({us_ok}/{len(us_h)}) "
        f"| CN={cn.get('overall_label', '-')} ({cn_ok}/{len(cn_h)})"
        + (f" | errs={errs}" if errs else "")
    )
    return merged


def main() -> int:
    merged = run()
    dh = merged.get("data_health") or {}
    if merged.get("errors") or dh.get("us_ok", 0) == 0 or dh.get("cn_ok", 0) == 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

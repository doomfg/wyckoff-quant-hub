#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Deterministic unit tests for Wyckoff critical-day 5m intraday audit and build_site wiring."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.wyckoff.intraday_audit import analyze_m5_bars


def _make_bars(specs: list[tuple[float, float, float, float, float]]) -> list[dict]:
    out = []
    for i, (o, c, h, l, v) in enumerate(specs):
        out.append({"t": f"20261229{i:04d}", "o": o, "c": c, "h": h, "l": l, "v": v})
    return out


def test_insufficient_and_zero_vol():
    assert analyze_m5_bars([]) is None
    short = _make_bars([(10.0, 10.1, 10.2, 9.9, 100.0)] * 10)
    assert analyze_m5_bars(short) is None
    zero_v = _make_bars([(10.0, 10.0, 10.0, 10.0, 0.0)] * 48)
    assert analyze_m5_bars(zero_v) is None


def test_healthy_push():
    # Steady upward grind all day, uniform volume, small dip from high
    specs = []
    px = 10.0
    for _ in range(48):
        o = px
        c = px + 0.015
        h = c + 0.005
        l = o - 0.005
        specs.append((o, c, h, l, 100.0))
        px = c
    res = analyze_m5_bars(_make_bars(specs), prev_close=10.0, limit_pct=10.0)
    assert res is not None
    assert res["badge"] == "健康推升", res
    assert res["level"] == "ok"


def test_tail_surge():
    # Flat/weak volume most of day, huge late 30m spike (>=28% volume)
    specs = [(10.0, 9.99, 10.01, 9.98, 10.0)] * 42
    for i in range(6):
        o = 10.0 + i * 0.05
        c = o + 0.05
        specs.append((o, c, c + 0.01, o, 100.0))
    res = analyze_m5_bars(_make_bars(specs), prev_close=10.0, limit_pct=10.0)
    assert res is not None
    assert res["badge"] == "尾盘突袭", res
    assert res["level"] == "warn"
    assert res["tail30_vol_pct"] >= 28.0


def test_hidden_distribution():
    # Early surge to 10.8, then steady sell-off closing at 10.15 below VWAP (dd >= 3%)
    specs = []
    for i in range(12):
        o = 10.0 + i * 0.06
        c = o + 0.06
        specs.append((o, c, c + 0.05, o, 200.0))
    for i in range(36):
        o = 10.75 - i * 0.017
        c = o - 0.017
        specs.append((o, c, o + 0.01, c - 0.01, 120.0))
    res = analyze_m5_bars(_make_bars(specs), prev_close=10.0, limit_pct=10.0)
    assert res is not None
    assert res["badge"] == "隐蔽派发", res
    assert res["level"] == "bad"
    assert res["dd_from_high_pct"] >= 3.0


def test_high_divergence_limit_open():
    # Mostly strong day touching 10% limit up (11.00) and cracking once, dd >= 2.2%
    specs = [(10.0 + i * 0.02, 10.02 + i * 0.02, 10.03 + i * 0.02, 9.99 + i * 0.02, 100.0) for i in range(44)]
    specs.append((10.90, 10.95, 11.00, 10.88, 120.0))  # touch limit & crack
    specs.append((10.95, 10.85, 10.95, 10.80, 100.0))
    specs.append((10.85, 10.78, 10.85, 10.75, 100.0))
    specs.append((10.78, 10.74, 10.80, 10.72, 100.0))
    res = analyze_m5_bars(_make_bars(specs), prev_close=10.0, limit_pct=10.0)
    assert res is not None
    assert res["badge"] == "冲高分歧", res
    assert res["level"] == "warn"
    assert res["limit_open_count"] >= 1


def test_build_site_intraday_schema():
    latest_path = REPO_ROOT / "docs" / "data" / "latest.json"
    assert latest_path.exists(), "docs/data/latest.json missing"
    raw = latest_path.read_text(encoding="utf-8")
    assert "NaN" not in raw, "Found NaN in docs/data/latest.json"
    latest = json.loads(raw)
    assert "wyckoff_intraday_health" in latest["manifest"]["data_health"]
    ia = latest["wyckoff"].get("intraday_audit")
    assert ia is not None and "items" in ia, "wyckoff.intraday_audit missing"


if __name__ == "__main__":
    test_insufficient_and_zero_vol()
    test_healthy_push()
    test_tail_surge()
    test_hidden_distribution()
    test_high_divergence_limit_open()
    if (REPO_ROOT / "docs" / "data" / "latest.json").exists():
        test_build_site_intraday_schema()
        print("PASS: all 6 intraday_audit tests")
    else:
        print("PASS: 5 unit tests (skipped build_site schema)")

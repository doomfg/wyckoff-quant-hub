#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for US & China liquidity classification, calendar disturbance, and build_site schema."""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.liquidity.us_liquidity import classify_corridor
from src.liquidity.cn_liquidity import detect_calendar_disturbance, evaluate_cn_stance


def test_classify_corridor():
    assert classify_corridor(None, 4.15, 4.25, 0.0) == "na"
    assert classify_corridor(4.10, 4.15, 4.25, 0.0) == "ok"
    assert classify_corridor(4.15, 4.15, 4.25, 0.0) == "ok"
    assert classify_corridor(4.20, 4.15, 4.25, 0.0) == "warn"
    assert classify_corridor(4.10, 4.15, 4.25, 5.0) == "warn"
    assert classify_corridor(4.25, 4.15, 4.25, 0.0) == "alert"
    assert classify_corridor(4.10, 4.15, 4.25, 60.0) == "alert"


def test_evaluate_cn_stance():
    assert evaluate_cn_stance(None, 1.5, 5.0, 10.0) == ("na", "数据不足")
    assert evaluate_cn_stance(1.50, 1.50, 5.0, 10.0) == ("ok", "宽松")
    assert evaluate_cn_stance(1.60, 1.50, 5.0, 10.0) == ("ok", "中性")
    assert evaluate_cn_stance(1.75, 1.50, 5.0, 10.0) == ("warn", "边际偏紧")
    assert evaluate_cn_stance(1.55, 1.50, 20.0, 10.0) == ("warn", "边际偏紧")
    assert evaluate_cn_stance(1.55, 1.50, 5.0, 35.0) == ("warn", "边际偏紧")
    assert evaluate_cn_stance(1.95, 1.50, 5.0, 10.0) == ("alert", "偏紧")
    assert evaluate_cn_stance(1.55, 1.50, 40.0, 10.0) == ("alert", "偏紧")
    assert evaluate_cn_stance(1.55, 1.50, 5.0, 85.0) == ("alert", "偏紧")


def test_detect_calendar_disturbance():
    # Tax period
    assert "税期扰动窗口(15-18日)" in detect_calendar_disturbance(date(2026, 10, 16))
    # Normal mid-month day
    assert detect_calendar_disturbance(date(2026, 10, 12)) == []
    # Quarter-end last 5 weekdays (Dec 29 2026 is Tuesday: Tue/Wed/Thu = 3 weekdays left)
    tags_qe = detect_calendar_disturbance(date(2026, 12, 29))
    assert "季末跨季扰动" in tags_qe
    # Month-end (non-quarter, e.g. Nov 27 2026 Friday = 2 weekdays left: 27, 30)
    tags_me = detect_calendar_disturbance(date(2026, 11, 27))
    assert "月末跨月扰动" in tags_me


def test_build_site_liquidity_schema():
    latest_path = REPO_ROOT / "docs" / "data" / "latest.json"
    hist_path = REPO_ROOT / "docs" / "data" / "liquidity_history.json"
    assert latest_path.exists(), "docs/data/latest.json missing"
    assert hist_path.exists(), "docs/data/liquidity_history.json missing"
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    hist = json.loads(hist_path.read_text(encoding="utf-8"))
    assert "liquidity" in latest["manifest"]["dates"]
    assert "liquidity_health" in latest["manifest"]["data_health"]
    assert "liquidity" in latest
    assert "liquidity_history" in latest
    assert "us" in hist and "cn" in hist
    raw_latest = latest_path.read_text(encoding="utf-8")
    assert "NaN" not in raw_latest, "Found NaN in docs/data/latest.json"


if __name__ == "__main__":
    test_classify_corridor()
    test_evaluate_cn_stance()
    test_detect_calendar_disturbance()
    if (REPO_ROOT / "docs" / "data" / "latest.json").exists():
        test_build_site_liquidity_schema()
        print("PASS: all 4 tests (including build_site schema)")
    else:
        print("PASS: 3 unit tests (skipped build_site schema — latest.json not built yet)")

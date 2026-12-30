#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared strict JSON serialization, NaN-safe float parsing, and latest.json guards."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


def safe_float(val: Any) -> float | None:
    """Convert val to a finite float, returning None for None/empty/NaN/Inf."""
    if val is None or val == "":
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def sanitize_json(obj: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf/-Inf) with None."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_json(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_json(v) for v in obj]
    return obj


def dump_json(obj: Any, fp: Any, **kwargs: Any) -> None:
    """Write strictly RFC 8259 compliant JSON (sanitizing non-finite floats and allow_nan=False)."""
    kwargs.setdefault("allow_nan", False)
    json.dump(sanitize_json(obj), fp, **kwargs)


def should_update_latest(latest_path: Path, dt: str, target_date: str | None) -> bool:
    """Guard latest.json against being overwritten by historical --date backfills."""
    if target_date is None or not latest_path.exists():
        return True
    try:
        with open(latest_path, encoding="utf-8") as fp:
            existing = json.load(fp)
        existing_dt = str(existing.get("date") or "")
        if not existing_dt:
            return True
        return dt >= existing_dt
    except Exception:
        return True

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared strict JSON serialization, NaN-safe float parsing, and latest.json guards."""
from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_text(path: Path | str, text: str, encoding: str = "utf-8", newline: str | None = None) -> None:
    """Atomically write text to path using a same-directory temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path | str, obj: Any, **kwargs: Any) -> None:
    """Atomically write strictly RFC 8259 compliant JSON (sanitizing non-finite floats and allow_nan=False)."""
    kwargs.setdefault("allow_nan", False)
    text = json.dumps(sanitize_json(obj), **kwargs)
    atomic_write_text(path, text, encoding="utf-8")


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

# -*- coding: utf-8 -*-
"""Unified Asia/Shanghai timezone utilities for all pipeline scripts."""
from datetime import datetime, date, time
from zoneinfo import ZoneInfo

SH_TZ = ZoneInfo("Asia/Shanghai")


def sh_now() -> datetime:
    return datetime.now(SH_TZ)


def sh_today() -> date:
    return sh_now().date()


def sh_today_str() -> str:
    return sh_today().isoformat()


def sh_timestamp() -> str:
    return sh_now().strftime("%Y-%m-%d %H:%M:%S")


def is_weekday_sh(d: date | None = None) -> bool:
    d = d or sh_today()
    return d.weekday() < 5


def is_market_closed_sh() -> bool:
    """Return True if A-share daily bar for today is safely finalized (>= 15:20 CST or weekend)."""
    now = sh_now()
    if now.weekday() >= 5:
        return True
    return now.time() >= time(15, 20)

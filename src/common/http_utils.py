#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared HTTP client helpers with exponential backoff retries and context-managed sockets."""
from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0"


def _is_retryable_http(err: urllib.error.HTTPError) -> bool:
    return err.code == 429 or err.code >= 500


def http_get_bytes(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 15,
    retries: int = 3,
    backoff_base: float = 0.8,
    max_backoff: float = 8.0,
) -> bytes:
    """Fetch raw bytes with exponential backoff + jitter for transient failures."""
    hdrs = {"User-Agent": DEFAULT_UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    last_err: Exception | None = None
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if not _is_retryable_http(e) or attempt >= attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if attempt >= attempts - 1:
                raise
        delay = min(max_backoff, backoff_base * (2 ** attempt)) + random.uniform(0.0, 0.3)
        time.sleep(delay)
    raise last_err or RuntimeError(f"GET failed: {url}")


def http_get_text(
    url: str,
    headers: dict[str, str] | None = None,
    encoding: str = "utf-8",
    timeout: int = 15,
    retries: int = 3,
    backoff_base: float = 0.8,
    max_backoff: float = 8.0,
) -> str:
    """Fetch decoded text with exponential backoff retries."""
    raw = http_get_bytes(
        url,
        headers=headers,
        timeout=timeout,
        retries=retries,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
    )
    return raw.decode(encoding, "ignore")


def http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    encoding: str = "utf-8",
    timeout: int = 15,
    retries: int = 3,
    backoff_base: float = 0.8,
    max_backoff: float = 8.0,
) -> Any:
    """Fetch and decode JSON with exponential backoff retries."""
    txt = http_get_text(
        url,
        headers=headers,
        encoding=encoding,
        timeout=timeout,
        retries=retries,
        backoff_base=backoff_base,
        max_backoff=max_backoff,
    )
    return json.loads(txt)

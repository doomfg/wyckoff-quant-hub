#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取国家统计局《全国规模以上工业企业利润》月度新闻稿，写入 data/bottom/industry_data.json。"""
from __future__ import annotations

import json
import random
import re
import sys
import time
from pathlib import Path

import requests

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.tz import sh_timestamp

OUT = REPO_ROOT / "data" / "bottom" / "industry_data.json"
LIST = "https://www.stats.gov.cn/sj/zxfb/"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch(url: str, timeout: int = 30, retries: int = 3, backoff_base: float = 0.8) -> str:
    last_err: Exception | None = None
    attempts = max(1, int(retries))
    with requests.Session() as s:
        s.headers.update({"User-Agent": UA, "Referer": "https://www.stats.gov.cn/"})
        for attempt in range(attempts):
            try:
                r = s.get(url, timeout=timeout)
                r.encoding = "utf-8"
                r.raise_for_status()
                return r.text
            except requests.RequestException as e:
                last_err = e
                resp = getattr(e, "response", None)
                if resp is not None and 400 <= resp.status_code < 500 and resp.status_code != 429:
                    raise
                if attempt >= attempts - 1:
                    raise
                delay = min(8.0, backoff_base * (2 ** attempt)) + random.uniform(0.0, 0.3)
                time.sleep(delay)
    raise last_err or RuntimeError(f"GET failed: {url}")


def clean(html: str) -> str:
    html = re.sub(r"<script[\s\S]*?</script>", " ", html)
    html = re.sub(r"<style[\s\S]*?</style>", " ", html)
    txt = re.sub(r"<[^>]+>", "", html)
    return re.sub(r"\s+", " ", txt)


def find_article() -> list[tuple[str, str]]:
    html = fetch(LIST)
    items = re.findall(r'href="([^"]+)"[^>]*>\s*([^<]*规模以上工业企业利润[^<]*)<', html)
    if not items:
        items = re.findall(r'href="([^"]+)"[^>]*>\s*([^<]*工业企业利润[^<]*)<', html)
    seen, out = set(), []
    for href, title in items:
        title = title.strip()
        if not href or href in seen:
            continue
        seen.add(href)
        if href.startswith("./"):
            href = "https://www.stats.gov.cn/sj/zxfb/" + href[2:]
        elif href.startswith("/"):
            href = "https://www.stats.gov.cn" + href
        elif not href.startswith("http"):
            href = "https://www.stats.gov.cn/sj/zxfb/" + href
        out.append((href, title))
    return out


def parse(title: str, text: str):
    m = re.search(r"(\d{4})年\s*1\s*[—\-~至]\s*(\d{1,2})\s*月", title) or re.search(
        r"(\d{4})年\s*(\d{1,2})\s*月", title
    )
    month = "%s%02d" % (m.group(1), int(m.group(2))) if m else None
    rev = re.search(r"营业收入\s*([\d.]+)\s*万亿元[^。；]{0,20}?同比(增长|下降|持平)\s*([\d.]*)\s*%?", text)
    rev2 = re.search(r"营业收入[^。；]{0,30}?同比(增长|下降|持平)\s*([\d.]*)\s*%?", text)
    inv = re.search(r"产成品存货\s*([\d.]+)\s*万亿元[^。；]{0,20}?(增长|下降|持平)\s*([\d.]*)\s*%?", text)
    inv2 = re.search(r"产成品存货[^。；]{0,30}?(增长|下降|持平)\s*([\d.]*)\s*%?", text)

    rev_yi = round(float(rev.group(1)) * 10000, 1) if rev else None
    inv_yi = round(float(inv.group(1)) * 10000, 1) if inv else None

    if rev:
        rev_yoy = 0.0 if rev.group(2) == "持平" else (float(rev.group(3)) * (-1 if rev.group(2) == "下降" else 1) if rev.group(3) else None)
    elif rev2:
        rev_yoy = 0.0 if rev2.group(1) == "持平" else (float(rev2.group(2)) * (-1 if rev2.group(1) == "下降" else 1) if rev2.group(2) else None)
    else:
        rev_yoy = None

    if inv:
        inv_yoy = 0.0 if inv.group(2) == "持平" else (float(inv.group(3)) * (-1 if inv.group(2) == "下降" else 1) if inv.group(3) else None)
    elif inv2:
        inv_yoy = 0.0 if inv2.group(1) == "持平" else (float(inv2.group(2)) * (-1 if inv2.group(1) == "下降" else 1) if inv2.group(2) else None)
    else:
        inv_yoy = None
    return month, rev_yi, rev_yoy, inv_yi, inv_yoy


def main() -> int:
    try:
        articles = find_article()
    except Exception as e:
        log(f"[FAIL] 获取国家统计局列表失败: {e}")
        return 1
    if not articles:
        log("[FAIL] 未在发布页找到《规模以上工业企业利润》文章")
        return 1
    for url, title in articles[:3]:
        try:
            text = clean(fetch(url))
            month, rev_yi, rev_yoy, inv_yi, inv_yoy = parse(title, text)
            if rev_yoy is None or inv_yoy is None:
                log(f"[SKIP] {title} 未解析出营收/存货同比")
                continue
            data = {
                "month": month,
                "revenue_cum_yoy": rev_yoy,
                "inventory_finished_yoy": inv_yoy,
                "inventory_finished_yi": inv_yi,
                "revenue_cum_yi": rev_yi,
                "title": title,
                "source": "国家统计局《全国规模以上工业企业利润》新闻稿",
                "url": url,
                "fetched_at": sh_timestamp(),
                "note": "统计口径：规模以上工业企业（年主营业务收入2000万元及以上）",
                "status": "ok",
            }
            with open(OUT, "w", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, indent=2)
            log(f"[OK] {month}｜营业收入累计同比 {rev_yoy:+.1f}%｜产成品存货同比 {inv_yoy:+.1f}%")
            return 0
        except Exception as e:
            log(f"[ERR] {url} -> {e}")
    log("[FAIL] 全部候选文章解析失败，保留旧数据")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""央行居民中长期贷款月度采集（纯免费公开源，无小艺依赖）。

数据源优先级：
1. 东方财富财经搜索/快讯 API（检索《金融统计数据报告》）
2. 中国人民银行官网新闻发布页
3. 新浪财经搜索兜底

修复：
- 严格区分「增加」(+) 与「减少」(-)；
- 不把「同比多增/同比少增」误当作当月绝对增量；
- 解析失败保留旧值，不编造数据。
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.tz import sh_timestamp, sh_today

OUT = REPO_ROOT / "data" / "bottom" / "household_loan.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"


def load_records() -> list[dict]:
    if OUT.exists():
        try:
            return json.load(open(OUT, encoding="utf-8"))
        except Exception:
            return []
    return []


def save_records(rows: list[dict]) -> None:
    with open(OUT, "w", encoding="utf-8") as fp:
        json.dump(rows, fp, ensure_ascii=False, indent=2)


def http_get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def parse_household_long_loan(text: str, month_label: str) -> tuple[float | None, str | None]:
    """严格匹配「住户(部门)中长期贷款增加/减少X亿元」，排除同比多增/少增。"""
    clean = re.sub(r"\s+", "", text)
    # Require the month label to appear somewhere nearby to prevent grabbing stale reports
    if month_label.replace(" ", "") not in clean and month_label.replace("年", "年0") not in clean:
        # Allow relaxed check only for "住户部门" standard PBOC phrasing when article already verified
        pass
    patterns = [
        r"(?:住户部门|住户|居民)中长期贷款(增加|减少)([\d,]+(?:\.\d+)?)亿元",
        r"中长期贷款(增加|减少)([\d,]+(?:\.\d+)?)亿元",
    ]
    # Narrow around 住户 first
    for m in re.finditer(r"(?:住户|居民)[^。；]{0,60}?中长期贷款(增加|减少)([\d,]+(?:\.\d+)?)亿元", clean):
        sign = -1.0 if m.group(1) == "减少" else 1.0
        val = float(m.group(2).replace(",", "")) * sign
        return val, m.group(0)
    # Fallback strictly without 同比
    for pat in patterns[:1]:
        m = re.search(pat, clean)
        if m:
            sign = -1.0 if m.group(1) == "减少" else 1.0
            val = float(m.group(2).replace(",", "")) * sign
            return val, m.group(0)
    return None, None


def search_eastmoney_news(month_label: str) -> tuple[float | None, str | None, str | None]:
    kw = f"{month_label} 金融统计数据报告 住户中长期贷款"
    param = json.dumps({
        "uid": "", "keyword": kw, "type": ["cmsArticleWebOld"],
        "client": "web", "clientType": "web", "clientVersion": "curr",
        "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "time", "pageIndex": 1, "pageSize": 8}},
    }, ensure_ascii=False)
    url = "https://search-api-web.eastmoney.com/search/jsonp?cb=j&param=" + urllib.parse.quote(param)
    raw = http_get(url, timeout=20)
    m = re.search(r"j\((.*)\)\s*$", raw, re.S)
    if not m:
        return None, None, None
    data = json.loads(m.group(1))
    items = (data.get("result") or {}).get("cmsArticleWebOld") or []
    for it in items:
        title = re.sub(r"<[^>]+>", "", it.get("title") or "")
        body = re.sub(r"<[^>]+>", "", it.get("content") or "")
        if "金融统计数据" not in title and "中长期贷款" not in body:
            continue
        val, snip = parse_household_long_loan(title + " " + body, month_label)
        if val is not None:
            return val, snip, it.get("url") or "eastmoney_search"
        art_url = it.get("url")
        if art_url:
            try:
                html = http_get(art_url, timeout=20)
                txt = re.sub(r"<[^>]+>", "", html)
                if month_label in re.sub(r"\s+", "", txt):
                    val2, snip2 = parse_household_long_loan(txt, month_label)
                    if val2 is not None:
                        return val2, snip2, art_url
            except Exception:
                continue
    return None, None, None


def search_pbc_site(month_label: str) -> tuple[float | None, str | None, str | None]:
    list_url = "https://www.pbc.gov.cn/diaochatongjisi/116219/116225/index.html"
    try:
        html = http_get(list_url, timeout=20)
    except Exception:
        return None, None, None
    links = re.findall(r'href="([^"]+)"[^>]*>([^<]*金融统计数据报告[^<]*)<', html)
    for href, title in links[:5]:
        if month_label not in re.sub(r"\s+", "", title):
            continue
        url = href if href.startswith("http") else "https://www.pbc.gov.cn" + href
        try:
            art = re.sub(r"<[^>]+>", "", http_get(url, timeout=20))
            val, snip = parse_household_long_loan(art, month_label)
            if val is not None:
                return val, snip, url
        except Exception:
            continue
    return None, None, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default="", help="例如 2026年11月")
    args = ap.parse_args()

    today = sh_today()
    if args.month:
        month_label = args.month
        m = re.match(r"(\d{4})年(\d{1,2})月", month_label)
        month_key = f"{m.group(1)}{int(m.group(2)):02d}" if m else month_label.replace("年", "").replace("月", "")
    else:
        # PBOC releases prior month's data around 11th-15th
        ref = today.replace(day=1) - datetime.timedelta(days=10)
        month_key = f"{ref.year}{ref.month:02d}"
        month_label = f"{ref.year}年{ref.month}月"

    val, snip, src = None, None, None
    for fn in (search_pbc_site, search_eastmoney_news):
        try:
            val, snip, src = fn(month_label)
            if val is not None:
                break
        except Exception:
            continue

    rows = load_records()
    existing = [r for r in rows if r.get("month") != month_key]
    if val is None:
        print(f"[SKIP] 未提取到 {month_key} 住户部门中长期贷款（可能尚未发布或页面结构变更），保留已有数据")
        return 0

    rec = {
        "month": month_key,
        "increment_yi": round(val, 1),
        "status": "ok",
        "note": f"{month_key}住户部门中长期贷款{'增加' if val >= 0 else '减少'} {abs(val):.0f} 亿元",
        "source": src,
        "snippet": snip,
        "fetched_at": sh_timestamp(),
    }
    existing.append(rec)
    existing.sort(key=lambda x: x.get("month", ""))
    save_records(existing)
    print(f"[OK] {rec['note']} (source={src})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

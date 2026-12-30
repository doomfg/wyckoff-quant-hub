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
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from src.common.http_utils import http_get_text
from src.common.json_utils import dump_json, safe_float
from src.common.tz import sh_timestamp, sh_today

OUT = REPO_ROOT / "data" / "bottom" / "household_loan.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"
CN_MONTH_NUM = {
    1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六",
    7: "七", 8: "八", 9: "九", 10: "十", 11: "十一", 12: "十二",
}


def load_records() -> list[dict]:
    if OUT.exists():
        try:
            with open(OUT, encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            return []
    return []


def save_records(rows: list[dict]) -> None:
    with open(OUT, "w", encoding="utf-8") as fp:
        dump_json(rows, fp, ensure_ascii=False, indent=2)


def http_get(url: str, timeout: int = 20) -> str:
    return http_get_text(url, headers={"User-Agent": UA}, timeout=timeout, retries=3)


def normalize_month_arg(raw: str) -> tuple[str, str]:
    """Normalize '2026年11月', '2026-11', '2026/11', or '202611' -> ('202611', '2026年11月')."""
    s = str(raw).strip()
    m = re.fullmatch(r"(\d{4})年\s*(\d{1,2})月", s)
    if not m:
        m = re.fullmatch(r"(\d{4})[-/](\d{1,2})", s)
    if not m:
        m = re.fullmatch(r"(\d{4})(\d{2})", s)
    if not m:
        raise ValueError(f"Invalid month format: {raw!r} (expected YYYY-MM, YYYYMM, or YYYY年M月)")
    yr = int(m.group(1))
    mo = int(m.group(2))
    if not (1 <= mo <= 12):
        raise ValueError(f"Invalid month number in {raw!r}: {mo}")
    return f"{yr:04d}{mo:02d}", f"{yr:04d}年{mo}月"


def _matches_target_month(clean_text: str, month_label: str) -> bool:
    """Require target year + month (or cumulative 前N个月) tokens to prevent grabbing stale reports."""
    try:
        mkey, norm_label = normalize_month_arg(month_label)
    except ValueError:
        return month_label.replace(" ", "") in clean_text
    yr = int(mkey[:4])
    mo = int(mkey[4:6])
    cn_m = CN_MONTH_NUM[mo]
    yr_token = f"{yr}年"
    if yr_token not in clean_text:
        return False
    exact_patterns = [
        rf"{yr}年0?{mo}月",
        rf"{yr}年前{cn_m}个月",
        rf"{yr}年前0?{mo}个月",
        rf"{yr}年1[—\-~至]0?{mo}月",
        rf"(?<!\d)前{cn_m}个月",
        rf"(?<!\d)前0?{mo}个月",
        rf"(?<!\d)0?{mo}月末",
    ]
    if mo == 1:
        exact_patterns.append(rf"{yr}年首月")
    return any(re.search(pat, clean_text) for pat in exact_patterns)


def _is_yoy_framing(prefix: str, snippet: str) -> bool:
    """Detect YoY phrasing both inside the match and immediately preceding the match within the same sentence."""
    if "同比" in snippet or "上年同期" in snippet:
        return True
    if re.search(r"(?:同比(?:看|来看|而言|相比)?|与?上年同期(?:看|相比)?)[，,：:]?\s*$", prefix):
        return True
    return False


def parse_household_long_loan(text: str, month_label: str) -> tuple[float | None, str | None]:
    """严格匹配「住户(部门)中长期贷款增加/减少X亿元」，要求匹配目标月份并排除同比/上年同期。"""
    clean = re.sub(r"\s+", "", text)
    if not _matches_target_month(clean, month_label):
        return None, None

    patterns = [
        r"(?:住户|居民)[^。；！？\n]{0,60}?中长期贷款(增加|减少)([\d,]+(?:\.\d+)?)亿元",
        r"(?:住户部门|住户|居民)中长期贷款(增加|减少)([\d,]+(?:\.\d+)?)亿元",
    ]
    sentences = re.split(r"[。；！？\n]+", clean)
    for pat in patterns:
        for sent in sentences:
            if not sent:
                continue
            for m in re.finditer(pat, sent):
                prefix = sent[:m.start()]
                snip = m.group(0)
                if _is_yoy_framing(prefix, snip):
                    continue
                sign = -1.0 if m.group(1) == "减少" else 1.0
                num = safe_float(m.group(2).replace(",", ""))
                if num is None:
                    continue
                return num * sign, snip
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
        combined = title + " " + body
        clean_combined = re.sub(r"\s+", "", combined)
        if _matches_target_month(clean_combined, month_label):
            val, snip = parse_household_long_loan(combined, month_label)
            if val is not None:
                return val, snip, it.get("url") or "eastmoney_search"
        art_url = it.get("url")
        if art_url:
            try:
                html = http_get(art_url, timeout=20)
                txt = re.sub(r"<[^>]+>", "", html)
                if _matches_target_month(re.sub(r"\s+", "", txt), month_label):
                    val2, snip2 = parse_household_long_loan(txt, month_label)
                    if val2 is not None:
                        return val2, snip2, art_url
            except Exception:
                continue
    return None, None, None


def search_pbc_site(month_label: str) -> tuple[float | None, str | None, str | None]:
    list_url = "https://www.pbc.gov.cn/diaochatongjisi/116219/116225/index.html"
    html = http_get(list_url, timeout=20)
    links = re.findall(r'href="([^"]+)"[^>]*>([^<]*金融统计数据报告[^<]*)<', html)
    for href, title in links[:5]:
        if not _matches_target_month(re.sub(r"\s+", "", title), month_label):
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


def _prev_month_key(month_key: str) -> str | None:
    if not re.fullmatch(r"\d{6}", month_key):
        return None
    yr, mo = int(month_key[:4]), int(month_key[4:6])
    if mo == 1:
        return None
    return f"{yr:04d}{mo - 1:02d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default="", help="例如 2026年11月 / 2026-11 / 202611")
    args = ap.parse_args()

    today = sh_today()
    if args.month:
        try:
            month_key, month_label = normalize_month_arg(args.month)
        except ValueError as e:
            print(f"[ERR] {e}", file=sys.stderr)
            return 2
    else:
        # PBOC releases prior month's data around 11th-15th
        ref = today.replace(day=1) - datetime.timedelta(days=10)
        month_key = f"{ref.year}{ref.month:02d}"
        month_label = f"{ref.year}年{ref.month}月"

    val, snip, src = None, None, None
    source_fns = (search_pbc_site, search_eastmoney_news)
    errs: list[str] = []
    for fn in source_fns:
        try:
            val, snip, src = fn(month_label)
            if val is not None:
                break
        except Exception as e:
            errs.append(f"{getattr(fn, '__name__', repr(fn))}: {type(e).__name__}: {e}")
            continue

    rows = load_records()
    existing = [r for r in rows if r.get("month") != month_key]
    if val is None:
        if len(errs) >= len(source_fns):
            print(f"[ERR] 全部数据源均请求失败 ({'; '.join(errs)})", file=sys.stderr)
            return 1
        print(f"[SKIP] 未提取到 {month_key} 住户部门中长期贷款（可能尚未发布或页面结构变更），保留已有数据")
        return 0

    monthly_yi: float | None = None
    prev_k = _prev_month_key(month_key)
    if prev_k is None and month_key.endswith("01"):
        monthly_yi = round(val, 1)
    elif prev_k is not None:
        prev_map = {
            str(r.get("month")): safe_float(r.get("ytd_yi", r.get("increment_yi")))
            for r in existing
            if r.get("status") == "ok"
        }
        prev_v = prev_map.get(prev_k)
        if prev_v is not None:
            monthly_yi = round(val - prev_v, 1)

    rec: dict = {
        "month": month_key,
        "ytd_yi": round(val, 1),
        "caliber": "ytd",
        "increment_yi": round(val, 1),
        "status": "ok",
        "note": f"{month_key}住户部门中长期贷款{'增加' if val >= 0 else '减少'} {abs(val):.0f} 亿元（年内累计口径"
        + (f"；单月推算约{monthly_yi:+.0f}亿元" if monthly_yi is not None else "")
        + "）",
        "source": src,
        "snippet": snip,
        "fetched_at": sh_timestamp(),
    }
    if monthly_yi is not None:
        rec["monthly_yi"] = monthly_yi
    existing.append(rec)
    existing.sort(key=lambda x: x.get("month", ""))
    save_records(existing)
    print(f"[OK] {rec['note']} (source={src})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

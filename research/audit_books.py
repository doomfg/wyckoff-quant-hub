#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Audit the 8 raw Wyckoff books (EPUB & PDF text layer vs image-only pages)."""
from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from bs4 import BeautifulSoup
import pymupdf

BOOKS_DIR = Path(__file__).resolve().parent / "books_raw"
OUT_JSON = Path(__file__).resolve().parent / "books_audit.json"

BOOK_META = {
    "book_compendium.epub": "威科夫理论大全集（理查德·D·威科夫）",
    "book_qinzhuang.epub": "擒庄秘籍——威科夫股票技术分析方法导论",
    "book_meng_2016.epub": "威科夫操盘法（孟洪涛 2016）",
    "book_livermore.epub": "利弗莫尔的股票交易方法（威科夫独家专访）",
    "book_studies_tape.pdf": "理查德·D·威科夫操盘术",
    "book_intraday.pdf": "威科夫股票日内交易的秘密",
    "book_meng_new.pdf": "新威科夫操盘法（孟洪涛）",
    "book_china_practice.pdf": "威科夫操盘理论在中国股市的实战",
}


def audit_epub(path: Path) -> dict:
    chapters = 0
    images = 0
    total_chars = 0
    cjk_chars = 0
    with zipfile.ZipFile(path, "r") as zf:
        for info in zf.infolist():
            low = info.filename.lower()
            if low.endswith((".xhtml", ".html", ".htm")):
                chapters += 1
                raw = zf.read(info.filename)
                soup = BeautifulSoup(raw, "lxml")
                txt = soup.get_text(" ", strip=True)
                total_chars += len(txt)
                cjk_chars += len(re.findall(r"[\u4e00-\u9fff]", txt))
            elif low.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
                images += 1
    return {
        "format": "epub",
        "size_mb": round(path.stat().st_size / 1024 / 1024, 2),
        "html_chapters": chapters,
        "total_chars": total_chars,
        "cjk_chars": cjk_chars,
        "embedded_images": images,
        "needs_ocr": cjk_chars < 5000 and images > 20,
    }


def audit_pdf(path: Path) -> dict:
    doc = pymupdf.open(path)
    pages = len(doc)
    text_pages = 0
    image_only_pages = 0
    total_chars = 0
    cjk_chars = 0
    total_images = 0
    sample_texts = []
    for i, page in enumerate(doc):
        txt = (page.get_text("text") or "").strip()
        imgs = len(page.get_images())
        total_images += imgs
        c_len = len(txt)
        total_chars += c_len
        cjk_chars += len(re.findall(r"[\u4e00-\u9fff]", txt))
        if c_len >= 50:
            text_pages += 1
            if len(sample_texts) < 2 and i >= 5:
                sample_texts.append({"page": i + 1, "preview": txt[:160].replace("\n", " ")})
        elif imgs > 0:
            image_only_pages += 1
    doc.close()
    text_ratio = text_pages / pages if pages else 0.0
    return {
        "format": "pdf",
        "size_mb": round(path.stat().st_size / 1024 / 1024, 2),
        "pages": pages,
        "text_pages": text_pages,
        "image_only_pages": image_only_pages,
        "text_page_ratio": round(text_ratio, 3),
        "total_chars": total_chars,
        "cjk_chars": cjk_chars,
        "embedded_images": total_images,
        "needs_ocr": text_ratio < 0.7 or cjk_chars < 10000,
        "samples": sample_texts,
    }


def main() -> None:
    report = {}
    for fn, title in BOOK_META.items():
        p = BOOKS_DIR / fn
        if not p.exists():
            report[fn] = {"title": title, "status": "missing"}
            continue
        info = audit_epub(p) if fn.endswith(".epub") else audit_pdf(p)
        info["title"] = title
        info["status"] = "ok"
        report[fn] = info
        print(f"[audit] {fn}: {info['format']} {info['size_mb']}MB | cjk={info['cjk_chars']} | imgs={info['embedded_images']} | needs_ocr={info['needs_ocr']}")
    with open(OUT_JSON, "w", encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False, indent=2)
    print(f"Saved {OUT_JSON}")


if __name__ == "__main__":
    main()

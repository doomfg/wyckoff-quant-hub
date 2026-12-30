#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extract all 8 Wyckoff books into gitignored research/books_text/.

- 4 EPUBs: parsed in exact OPF spine order with chapter headings and [IMAGE: ...] tags.
- 1 text-layer PDF (book_meng_new.pdf): page-by-page extraction via pymupdf.
- 3 scanned PDFs (book_studies_tape.pdf, book_intraday.pdf, book_china_practice.pdf):
  parallel RapidOCR (180 DPI grayscale) with resumable JSONL checkpoints per book.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pymupdf
from bs4 import BeautifulSoup

BOOKS_RAW = Path(__file__).resolve().parent / "books_raw"
BOOKS_TEXT = Path(__file__).resolve().parent / "books_text"
MANIFEST_OUT = Path(__file__).resolve().parent / "books_corpus_manifest.json"

BOOKS = [
    ("book_compendium.epub", "威科夫理论大全集（理查德·D·威科夫）", "epub"),
    ("book_qinzhuang.epub", "擒庄秘籍——威科夫股票技术分析方法导论", "epub"),
    ("book_meng_2016.epub", "威科夫操盘法（孟洪涛 2016）", "epub"),
    ("book_livermore.epub", "利弗莫尔的股票交易方法（威科夫独家专访）", "epub"),
    ("book_meng_new.pdf", "新威科夫操盘法（孟洪涛）", "pdf_text"),
    ("book_studies_tape.pdf", "理查德·D·威科夫操盘术", "pdf_ocr"),
    ("book_intraday.pdf", "威科夫股票日内交易的秘密", "pdf_ocr"),
    ("book_china_practice.pdf", "威科夫操盘理论在中国股市的实战", "pdf_ocr"),
]

_WORKER_OCR = None


def _init_ocr_worker() -> None:
    global _WORKER_OCR
    from rapidocr_onnxruntime import RapidOCR
    _WORKER_OCR = RapidOCR()


def _ocr_single_page(args: tuple[str, int, int]) -> tuple[int, str, int]:
    pdf_path, page_idx, dpi = args
    doc = pymupdf.open(pdf_path)
    page = doc[page_idx]
    img_count = len(page.get_images())
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    png_bytes = pix.tobytes("png")
    doc.close()
    res, _ = _WORKER_OCR(png_bytes)
    lines = [item[1].strip() for item in (res or []) if item[1].strip()]
    return page_idx, "\n".join(lines), img_count


def count_cjk(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text))


def extract_epub(path: Path, title: str) -> dict[str, Any]:
    stem = path.stem
    out_md = BOOKS_TEXT / f"{stem}.md"
    sections: list[str] = [f"# {title}", ""]
    chapter_count = 0
    image_refs = 0

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        container_xml = ET.fromstring(zf.read("META-INF/container.xml"))
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rootfile = container_xml.find(".//c:rootfile", ns)
        opf_path = rootfile.attrib["full-path"] if rootfile is not None else None
        if not opf_path or opf_path not in names:
            raise RuntimeError(f"OPF not found in {path}")
        opf_dir = posixpath.dirname(opf_path)
        opf = ET.fromstring(zf.read(opf_path))

        # Build id -> href map stripping XML namespaces
        manifest: dict[str, str] = {}
        spine_ids: list[str] = []
        for elem in opf.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "item" and "id" in elem.attrib and "href" in elem.attrib:
                mt = elem.attrib.get("media-type", "")
                if "html" in mt or elem.attrib["href"].lower().endswith((".xhtml", ".html", ".htm")):
                    manifest[elem.attrib["id"]] = elem.attrib["href"]
            elif tag == "itemref" and "idref" in elem.attrib:
                spine_ids.append(elem.attrib["idref"])

        ordered_files = []
        for sid in spine_ids:
            href = manifest.get(sid)
            if not href:
                continue
            full = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
            if full in names:
                ordered_files.append(full)

        for idx, member in enumerate(ordered_files, 1):
            raw = zf.read(member)
            soup = BeautifulSoup(raw, "html.parser")
            for tag in soup.find_all(["script", "style"]):
                tag.decompose()
            for img in soup.find_all("img"):
                src = posixpath.basename(img.get("src") or "img")
                img.replace_with(f"\n[IMAGE: {src}]\n")
                image_refs += 1
            for h_lvl, tag_name in ((2, "h1"), (3, "h2"), (3, "h3"), (4, "h4")):
                for h in soup.find_all(tag_name):
                    txt = h.get_text(" ", strip=True)
                    if txt:
                        h.replace_with(f"\n\n{'#' * h_lvl} {txt}\n\n")
            text = soup.get_text("\n")
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if not lines:
                continue
            chapter_count += 1
            sections.append(f"\n---\n<!-- SECTION {idx}: {posixpath.basename(member)} -->\n")
            sections.append("\n\n".join(lines))

    full_md = "\n".join(sections) + "\n"
    out_md.write_text(full_md, encoding="utf-8")
    cjk = count_cjk(full_md)
    preview = re.sub(r"\s+", " ", full_md)[:240]
    print(f"[epub] {stem}: sections={chapter_count} cjk={cjk} images={image_refs}", flush=True)
    return {
        "file": path.name,
        "title": title,
        "mode": "epub_spine",
        "units": chapter_count,
        "total_chars": len(full_md),
        "cjk_chars": cjk,
        "avg_cjk_per_unit": round(cjk / chapter_count, 1) if chapter_count else 0,
        "image_refs": image_refs,
        "output_md": f"research/books_text/{stem}.md",
        "preview": preview,
    }


def extract_pdf_text(path: Path, title: str) -> dict[str, Any]:
    stem = path.stem
    out_md = BOOKS_TEXT / f"{stem}.md"
    doc = pymupdf.open(str(path))
    pages = len(doc)
    sections = [f"# {title}", ""]
    image_refs = 0
    for i, page in enumerate(doc):
        txt = (page.get_text("text") or "").strip()
        imgs = len(page.get_images())
        image_refs += imgs
        sections.append(f"\n## Page {i + 1}\n")
        if imgs > 0:
            sections.append(f"[IMAGES: {imgs}]")
        if txt:
            sections.append(txt)
    doc.close()
    full_md = "\n".join(sections) + "\n"
    out_md.write_text(full_md, encoding="utf-8")
    cjk = count_cjk(full_md)
    preview = re.sub(r"\s+", " ", full_md)[:240]
    print(f"[pdf_text] {stem}: pages={pages} cjk={cjk} images={image_refs}", flush=True)
    return {
        "file": path.name,
        "title": title,
        "mode": "pdf_text",
        "units": pages,
        "total_chars": len(full_md),
        "cjk_chars": cjk,
        "avg_cjk_per_unit": round(cjk / pages, 1) if pages else 0,
        "image_refs": image_refs,
        "output_md": f"research/books_text/{stem}.md",
        "preview": preview,
    }


def extract_pdf_ocr(path: Path, title: str, dpi: int = 120, max_pages: int | None = None) -> dict[str, Any]:
    stem = path.stem
    out_md = BOOKS_TEXT / f"{stem}.md"
    ckpt = BOOKS_TEXT / f"{stem}.pages.jsonl"
    doc = pymupdf.open(str(path))
    total_pages = len(doc)
    doc.close()

    done_pages: dict[int, dict[str, Any]] = {}
    if ckpt.exists():
        with open(ckpt, encoding="utf-8") as ck_fp:
            for line in ck_fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    done_pages[int(rec["page"])] = rec
                except Exception:
                    continue

    todo = [(str(path), i, dpi) for i in range(total_pages) if (i + 1) not in done_pages]
    if max_pages is not None and len(todo) > max_pages:
        todo = todo[:max_pages]
    print(f"[pdf_ocr] {stem}: total={total_pages} already_done={len(done_pages)} batch={len(todo)}", flush=True)

    t0 = time.time()
    workers = min(4, max(2, os.cpu_count() or 2))
    if todo:
        with open(ckpt, "a", encoding="utf-8") as fp, ProcessPoolExecutor(
            max_workers=workers, initializer=_init_ocr_worker
        ) as ex:
            futures = {ex.submit(_ocr_single_page, arg): arg[1] for arg in todo}
            completed = 0
            for fut in as_completed(futures):
                pidx, text, imgs = fut.result()
                rec = {"page": pidx + 1, "images": imgs, "text": text}
                done_pages[pidx + 1] = rec
                fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fp.flush()
                completed += 1
                if completed % 20 == 0 or completed == len(todo):
                    elapsed = time.time() - t0
                    rate = completed / elapsed if elapsed > 0 else 0
                    print(f"  [ocr {stem}] {len(done_pages)}/{total_pages} ({rate:.2f} pages/s)", flush=True)

    if len(done_pages) < total_pages:
        print(f"[pdf_ocr] PARTIAL {stem}: {len(done_pages)}/{total_pages} elapsed={time.time()-t0:.1f}s", flush=True)
        return {
            "file": path.name, "title": title, "mode": "pdf_rapidocr_partial",
            "units": total_pages, "done_pages": len(done_pages), "cjk_chars": 0,
        }

    sections = [f"# {title}", ""]
    image_refs = 0
    for pno in range(1, total_pages + 1):
        rec = done_pages.get(pno, {"text": "", "images": 0})
        image_refs += rec.get("images", 0)
        sections.append(f"\n## Page {pno}\n")
        if rec.get("text"):
            sections.append(rec["text"])
    full_md = "\n".join(sections) + "\n"
    out_md.write_text(full_md, encoding="utf-8")
    cjk = count_cjk(full_md)
    preview = re.sub(r"\s+", " ", done_pages.get(min(20, total_pages), {}).get("text", ""))[:240]
    print(f"[pdf_ocr] DONE {stem}: pages={total_pages} cjk={cjk} elapsed={time.time()-t0:.1f}s", flush=True)
    return {
        "file": path.name,
        "title": title,
        "mode": "pdf_rapidocr",
        "units": total_pages,
        "total_chars": len(full_md),
        "cjk_chars": cjk,
        "avg_cjk_per_unit": round(cjk / total_pages, 1) if total_pages else 0,
        "image_refs": image_refs,
        "output_md": f"research/books_text/{stem}.md",
        "preview": preview,
    }


def main() -> None:
    import argparse

    BOOKS_TEXT.mkdir(parents=True, exist_ok=True)
    ap = argparse.ArgumentParser(description="Extract Wyckoff reference book corpus")
    ap.add_argument("--only", default=None, help="Comma-separated book stems")
    ap.add_argument("--max-pages", type=int, default=None, help="Max OCR pages per batch")
    args = ap.parse_args()
    only = set(args.only.split(",")) if args.only else None
    max_pages = args.max_pages
    existing = {}
    if MANIFEST_OUT.exists():
        try:
            with open(MANIFEST_OUT, encoding="utf-8") as fp:
                for item in json.load(fp):
                    existing[item["file"]] = item
        except Exception:
            existing = {}

    for fn, title, mode in BOOKS:
        stem = Path(fn).stem
        if only is not None and stem not in only:
            continue
        p = BOOKS_RAW / fn
        if not p.exists():
            print(f"[MISS] {fn}", flush=True)
            continue
        if mode == "epub":
            existing[fn] = extract_epub(p, title)
        elif mode == "pdf_text":
            existing[fn] = extract_pdf_text(p, title)
        else:
            existing[fn] = extract_pdf_ocr(p, title, dpi=120, max_pages=max_pages)

    manifest = [existing[fn] for fn, _, _ in BOOKS if fn in existing]
    with open(MANIFEST_OUT, "w", encoding="utf-8") as fp:
        json.dump(manifest, fp, ensure_ascii=False, indent=2)
    total_cjk = sum(x.get("cjk_chars", 0) for x in manifest)
    print(f"[DONE] Manifest updated ({len(manifest)} books). Total CJK chars={total_cjk:,}.", flush=True)


if __name__ == "__main__":
    main()

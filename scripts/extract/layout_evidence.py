"""Image-page classification and in-PDF evidence for layout OCR outputs."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pymupdf

KEY = "QuasiLayout"
SCHEMA = "quasi.ocr.layout/0.2"
PROFILE = "mineru25-pro-2605-layout/1"
_FULL_PAGE_IMAGE_COVERAGE = 0.70
_SKEW_SPAN_MIN_CHARS = 4
_SKEW_SIN_LOW = 1e-4
_SKEW_SIN_HIGH = 0.1


def has_visible_text(page) -> bool:
    return any(
        span["type"] in (0, 1) and span["opacity"] > 0 and span["chars"]
        for span in page.get_texttrace()
    )


def needs_layout_ocr(page) -> bool:
    # Classify by image and text-layer geometry rather than font names: ABBYY
    # scans can name their invisible text font TimesNewRomanPSMT, while
    # born-digital pages with local figures carry crisp axis-aligned prose.
    if not page.get_images():
        return False
    visible_chars = 0
    invisible_chars = 0
    for span in page.get_texttrace():
        count = len(span["chars"])
        if not count:
            continue
        if span["type"] in (0, 1) and span["opacity"] > 0:
            visible_chars += count
            if count >= _SKEW_SPAN_MIN_CHARS:
                dx, dy = abs(span["dir"][0]), abs(span["dir"][1])
                if ((dx > 0.99 and _SKEW_SIN_LOW < dy < _SKEW_SIN_HIGH)
                        or (dy > 0.99 and _SKEW_SIN_LOW < dx < _SKEW_SIN_HIGH)):
                    return True
        elif span["type"] == 3:
            invisible_chars += count
    if visible_chars == 0 or invisible_chars > visible_chars:
        return True
    page_area = page.rect.width * page.rect.height
    if page_area > 0:
        for info in page.get_image_info():
            clipped = pymupdf.Rect(info["bbox"]) & page.rect
            if not clipped.is_empty and (clipped.width * clipped.height) / page_area >= _FULL_PAGE_IMAGE_COVERAGE:
                return True
    return False


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def text_sha256(document) -> str:
    digest = hashlib.sha256()
    for page in document:
        data = page.get_text().encode("utf-8")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def stamp(document, *, source_sha256: str, grouped_pages: int, paragraphs: int,
          review: dict | None = None) -> None:
    evidence = {
        "schema_version": SCHEMA,
        "profile": PROFILE,
        "source_sha256": source_sha256,
        "pages": len(document),
        "image_pages": sum(needs_layout_ocr(page) for page in document),
        "grouped_pages": grouped_pages,
        "paragraphs": paragraphs,
        "text_sha256": text_sha256(document),
    }
    if review is not None:
        evidence["review"] = review
    document.xref_set_key(document.pdf_catalog(), KEY, pymupdf.get_pdf_str(json.dumps(evidence)))


def inspect(path: Path, *, source_sha256: str | None = None, review: dict | None = None) -> dict:
    """Read exact PDF evidence; a recovery filename alone never proves layout."""
    with pymupdf.open(path) as document:
        image_pages = sum(needs_layout_ocr(page) for page in document)
        kind, raw = document.xref_get_key(document.pdf_catalog(), KEY)
        try:
            evidence = json.loads(raw) if kind == "string" else None
        except (TypeError, ValueError):
            evidence = None
        prepared = (
            isinstance(evidence, dict)
            and evidence.get("schema_version") == SCHEMA
            and evidence.get("profile") == PROFILE
            and isinstance(evidence.get("source_sha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", evidence["source_sha256"]) is not None
            and (source_sha256 is None or evidence["source_sha256"] == source_sha256)
            and (review is None or evidence.get("review") == review)
            and evidence.get("pages") == len(document)
            and evidence.get("image_pages") == image_pages
            and type(evidence.get("grouped_pages")) is int
            and type(evidence.get("paragraphs")) is int
            and 0 <= evidence["grouped_pages"] <= image_pages
            and evidence["paragraphs"] >= evidence["grouped_pages"]
            and (image_pages == 0 or evidence["grouped_pages"] > 0)
            and evidence.get("text_sha256") == text_sha256(document)
        )
        return {"pages": len(document), "image_pages": image_pages, "prepared": bool(prepared)}

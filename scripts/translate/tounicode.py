#!/usr/bin/env python3
"""Rebuild broken /ToUnicode CMaps in BabelDOC-produced bilingual PDFs.

BabelDOC subsets its CJK fonts as Identity-H CID fonts, where the CID *is* the
original font's glyph id. On runs above a handful of translated pages it emits a
ToUnicode CMap with only a couple of dozen entries instead of one per glyph, so
the pages render perfectly but copy/paste and in-PDF search return mojibake —
the reader falls back to reading the raw CID as a codepoint.

Both quasi translate backends hit this: Immersive Translate's PDF pipeline uses
the same BabelDOC font stack.

Because the subset keeps original glyph ids, the map is recoverable from the
cached original TTF: scan its cmap for glyph id -> codepoint and write the full
CMap back. Every rebuild is cross-checked against the entries BabelDOC did get
right, and a font that disagrees is left untouched rather than corrupted.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from pathlib import Path

import pymupdf

# BabelDOC's own font cache; both backends download into it.
FONT_DIR = Path(
    os.environ.get("QUASI_BABELDOC_FONT_DIR", Path.home() / ".cache" / "babeldoc" / "fonts"),
)

# Priority order: a glyph shared by several codepoints (一 U+4E00 and the Kangxi
# radical ⼀ U+2F00 are one glyph) must resolve to the one a reader expects.
CODEPOINT_RANGES = (
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0x3400, 0x4DBF),  # CJK Extension A
    (0x0020, 0x024F),  # Latin
    (0x2000, 0x206F),  # General punctuation
    (0x3000, 0x303F),  # CJK punctuation
    (0xFF00, 0xFFEF),  # Fullwidth forms
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
)

_CMAP_HEAD = b"""/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CMapName /Adobe-Identity-UCS def
/CMapType 2 def
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
1 begincodespacerange
<0000> <FFFF>
endcodespacerange
"""
_CMAP_TAIL = b"""endcmap
CMapName currentdict /CMap defineresource pop
end
end
"""


def _normalise(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_font_file(base_font: str, font_dir: Path = FONT_DIR) -> Path | None:
    """Match a PDF BaseFont ("Source Han Serif CN Regular") to a cached TTF."""
    # Subset prefixes look like "ABCDEF+Name"; BabelDOC does not add one, but a
    # re-saved PDF might.
    wanted = _normalise(base_font.lstrip("/").split("+")[-1])
    if not wanted or not font_dir.is_dir():
        return None
    for path in sorted(font_dir.glob("*.[to]tf")):
        stem = _normalise(path.stem)
        # LXGW ships as "LXGWWenKaiGB-Regular.1.520.ttf" — version suffix, same font.
        if stem == wanted or stem.startswith(wanted):
            return path
    return None


def build_gid_map(font_file: Path, max_gid: int) -> dict[int, int]:
    font = pymupdf.Font(fontfile=str(font_file))
    gid_to_cp: dict[int, int] = {}
    for low, high in CODEPOINT_RANGES:
        for codepoint in range(low, high + 1):
            gid = font.has_glyph(codepoint)
            if gid and gid <= max_gid:
                gid_to_cp.setdefault(gid, codepoint)
    return gid_to_cp


def build_cmap(gid_to_cp: dict[int, int]) -> bytes:
    """Serialise a glyph-id -> codepoint map as a ToUnicode CMap stream."""
    entries = sorted(gid_to_cp.items())
    chunks = [_CMAP_HEAD]
    # bfchar blocks are capped at 100 entries by the PDF spec.
    for start in range(0, len(entries), 100):
        block = entries[start : start + 100]
        chunks.append(b"%d beginbfchar\n" % len(block))
        for gid, codepoint in block:
            encoded = chr(codepoint).encode("utf-16-be").hex().upper().encode("ascii")
            chunks.append(b"<%04X> <%s>\n" % (gid, encoded))
        chunks.append(b"endbfchar\n")
    chunks.append(_CMAP_TAIL)
    return b"".join(chunks)


def _existing_entries(doc: pymupdf.Document, tounicode_xref: int) -> list[tuple[int, int]]:
    native = pymupdf.mupdf
    pdf = native.pdf_document_from_fz_document(doc.this)
    reference = native.pdf_new_indirect(pdf, tounicode_xref, 0)
    cmap = native.pdf_load_embedded_cmap(pdf, reference)
    return [(gid, codepoint) for gid in range(0x10000)
            if (codepoint := native.pdf_lookup_cmap(cmap, gid)) >= 0]


def disagreements(existing: list[tuple[int, int]], gid_to_cp: dict[int, int]) -> int:
    """Count entries BabelDOC wrote that our rebuild contradicts."""
    return sum(
        1
        for gid, codepoint in existing
        # gid 0 is .notdef (mapped to U+FFFF); absent gids are additions, not conflicts.
        if gid and gid in gid_to_cp and gid_to_cp[gid] != codepoint
    )


def agreed_map(font_files: list[Path]) -> dict[int, int]:
    """Glyph-id map valid for every font sharing one CMap: agreeing entries only.

    BabelDOC points Bold and Regular at a single ToUnicode stream, and their glyph
    orders are not identical, so one font's map would mis-decode the other's text.
    """
    maps = [build_gid_map(path, max_gid=0xFFFF) for path in font_files]
    first, rest = maps[0], maps[1:]
    if not rest:
        return first
    return {
        gid: codepoint
        for gid, codepoint in first.items()
        if all(other.get(gid) == codepoint for other in rest)
    }


def repair_pdf(pdf_path: Path, *, font_dir: Path = FONT_DIR) -> dict[str, int]:
    """Rewrite every recoverable ToUnicode CMap in place. Returns font -> entries."""
    doc = pymupdf.open(str(pdf_path))
    repaired: dict[str, int] = {}
    try:
        # Group first: a shared stream must satisfy every font that points at it.
        streams: dict[int, dict[str, Path | None]] = {}
        references: dict[int, list[int]] = {}
        for xref in range(1, doc.xref_length()):
            if doc.xref_get_key(xref, "Subtype")[1] != "/Type0":
                continue
            kind, value = doc.xref_get_key(xref, "ToUnicode")
            if kind != "xref":
                continue
            tounicode_xref = int(value.split()[0])
            base_font = doc.xref_get_key(xref, "BaseFont")[1].lstrip("/")
            streams.setdefault(tounicode_xref, {})[base_font] = find_font_file(base_font, font_dir)
            references.setdefault(tounicode_xref, []).append(xref)

        for tounicode_xref, fonts in streams.items():
            existing = _existing_entries(doc, tounicode_xref)
            font_files = sorted({path for path in fonts.values() if path is not None})
            if font_files:
                gid_to_cp = agreed_map(font_files)
                if disagreements(existing, gid_to_cp):
                    print(
                        f"tounicode: skipping {', '.join(fonts)} — rebuild contradicts existing entries",
                        file=sys.stderr,
                    )
                elif len(gid_to_cp) > len(existing):
                    doc.update_stream(tounicode_xref, build_cmap(gid_to_cp))
                    existing = list(gid_to_cp.items())
                    for name in fonts:
                        repaired[name] = len(gid_to_cp)
            aliases = {}
            for gid, codepoint in existing:
                if 0xF900 <= codepoint <= 0xFAFF:
                    canonical = ord(unicodedata.normalize("NFC", chr(codepoint)))
                    if canonical != codepoint:
                        aliases[gid] = canonical
            if aliases:
                replacement = doc.get_new_xref()
                doc.update_object(replacement, f"<< /UseCMap {tounicode_xref} 0 R >>")
                doc.update_stream(replacement, build_cmap(aliases))
                for font_xref in references[tounicode_xref]:
                    doc.xref_set_key(font_xref, "ToUnicode", f"{replacement} 0 R")
                for name in fonts:
                    repaired[name] = repaired.get(name, 0) + len(aliases)
        if repaired:
            doc.saveIncr()
    finally:
        doc.close()
    return repaired


def demo() -> None:
    """Self-check: the CMap round-trips and the guard catches bad numbering."""
    cmap = build_cmap({0x2248: 0x4E00, 0x264B: 0x5206})
    assert b"2 beginbfchar" in cmap
    assert b"<2248> <4E00>" in cmap
    assert cmap.startswith(b"/CIDInit") and cmap.rstrip().endswith(b"end")
    assert build_cmap({i: 0x4E00 + i for i in range(1, 151)}).count(b"beginbfchar") == 2

    good = [(0, 0xFFFF), (0x2248, 0x4E00), (0x264B, 0x5206)]
    assert disagreements(good, {0x2248: 0x4E00, 0x264B: 0x5206}) == 0
    assert disagreements(good, {0x2248: 0x4E8C}) == 1
    assert disagreements(good, {}) == 0  # nothing to contradict
    assert _normalise("/Source Han Serif CN Regular") == "sourcehanserifcnregular"
    print("ok")


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv == ["--self-check"]:
        demo()
        raise SystemExit(0)
    if not argv:
        print("usage: tounicode.py FILE.pdf [FILE.pdf ...] | --self-check", file=sys.stderr)
        raise SystemExit(2)
    for target in argv:
        result = repair_pdf(Path(target))
        summary = ", ".join(f"{name}={count}" for name, count in result.items()) or "nothing to fix"
        print(f"{target}: {summary}")

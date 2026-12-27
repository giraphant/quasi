import hashlib
import sys
from pathlib import Path

import pymupdf

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

from translate import tounicode


def make_alias_pdf(path, *, cached=False):
    font = pymupdf.Font('cjk')
    text = '油料 重量 不过 X'
    aliases = {ord('料'): ord('料'), ord('量'): ord('量'), ord('不'): ord('不')}
    mapping = {font.has_glyph(ord(char)): aliases.get(ord(char), ord(char))
               for char in text if char != 'X'}
    cmap = tounicode.build_cmap(mapping)[:-len(tounicode._CMAP_TAIL)]
    extra = '0059' if cached else '00660069'
    cmap += f'1 beginbfchar\n<{font.has_glyph(ord("X")):04X}> <{extra}>\nendbfchar\n'.encode()
    cmap += tounicode._CMAP_TAIL
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=140)
        font_xref = page.insert_font(fontname='AliasTest', fontbuffer=font.buffer)
        page.insert_text((30, 70), text, fontname='AliasTest', fontsize=18)
        base_name = doc.xref_get_key(font_xref, 'BaseFont')[1].lstrip('/')
        cmap_xref = doc.get_new_xref()
        doc.update_object(cmap_xref, '<<>>')
        doc.update_stream(cmap_xref, cmap)
        doc.xref_set_key(font_xref, 'ToUnicode', f'{cmap_xref} 0 R')
        doc.save(path)
    font_dir = path.parent/'fonts'
    font_dir.mkdir()
    if cached:
        (font_dir/(base_name+'.ttf')).write_bytes(font.buffer)
    return font_dir


def test_existing_entries_decode_ranges_not_range_endpoints():
    with pymupdf.open() as doc:
        doc.new_page()
        xref = doc.get_new_xref()
        doc.update_object(xref, '<<>>')
        doc.update_stream(xref, tounicode._CMAP_HEAD + b'1 beginbfrange\n<0007> <0008> <4E00>\nendbfrange\n1 beginbfchar\n<0009> <F9BE>\nendbfchar\n' + tounicode._CMAP_TAIL)
        assert dict(tounicode._existing_entries(doc, xref)) == {7: 0x4E00, 8: 0x4E01, 9: 0xF9BE}


def test_canonical_aliases_search_without_font_cache_and_preserve_other_mappings(tmp_path):
    path = tmp_path/'aliases.pdf'
    font_dir = make_alias_pdf(path)
    with pymupdf.open(path) as doc:
        assert doc[0].get_text().strip() == '油料 重量 不过 fi'
        assert not doc[0].search_for('重量')
        pixels = doc[0].get_pixmap(dpi=200, alpha=False).samples
    assert tounicode.repair_pdf(path, font_dir=font_dir)
    with pymupdf.open(path) as doc:
        assert doc[0].get_text().strip() == '油料 重量 不过 fi'
        for query in ('油料', '重量', '不过'):
            assert len(doc[0].search_for(query)) == 1
        assert doc[0].get_pixmap(dpi=200, alpha=False).samples == pixels
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert tounicode.repair_pdf(path, font_dir=font_dir) == {}
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_canonical_aliases_do_not_relax_genuine_font_disagreement(tmp_path, capsys):
    path = tmp_path/'contradiction.pdf'
    font_dir = make_alias_pdf(path, cached=True)
    assert tounicode.repair_pdf(path, font_dir=font_dir)
    assert 'contradicts existing entries' in capsys.readouterr().err
    with pymupdf.open(path) as doc:
        assert doc[0].get_text().strip() == '油料 重量 不过 Y'


def test_build_cmap_serializes_astral_canonical_ideograph_as_utf16():
    assert b'<0001> <D850DEEE>' in tounicode.build_cmap({1: 0x242EE})

import math
import sys

import pymupdf as fitz
import pytest

from test_ocr_mineru import block, engine
from test_source_selection import selection
from test_translate_cli import commit, observe_kwargs


def _small_pixmap(gray: int = 220) -> fitz.Pixmap:
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 4, 4), False)
    pix.clear_with(gray)
    return pix


def test_born_digital_page_with_local_figure_skips_ocr_and_layout_gate(tmp_path, monkeypatch):
    source = tmp_path / "sources" / "strict-translation.pdf"
    source.parent.mkdir(parents=True)
    text = "Born-digital prose with an embedded figure must never be stripped or rasterized."
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.insert_image(fitz.Rect(80, 120, 320, 280), pixmap=_small_pixmap(), keep_proportion=False)
        page.insert_textbox(fitz.Rect(40, 300, 360, 520), text, fontsize=12)
        doc.save(source)

    with fitz.open(source) as doc:
        assert not engine.layout_evidence.needs_layout_ocr(doc[0])
    assert engine.layout_evidence.inspect(source)["image_pages"] == 0

    observed = commit.observe(**observe_kwargs(tmp_path, source=source))
    assert observed["status"] == "succeeded" and observed["signal"] == "missing"

    output = tmp_path / "layout.pdf"
    monkeypatch.setattr(engine.subprocess, "run", lambda *a, **k: pytest.fail("born-digital figure page must not call MinerU"))
    monkeypatch.setattr(sys, "argv", ["ocr_mineru.py", str(source), str(output), "--layout"])
    assert engine.main() == 0

    with fitz.open(source) as before, fitz.open(output) as after:
        assert before[0].get_pixmap(dpi=engine.RENDER_DPI, alpha=False).samples == after[0].get_pixmap(dpi=engine.RENDER_DPI, alpha=False).samples
        assert " ".join(after[0].get_text().split()) == text
        assert any(span["type"] == 0 for span in after[0].get_texttrace())
    assert engine.layout_evidence.inspect(output)["prepared"]
    assert selection.prepare_selection(output, tmp_path / "missing-rec.json", tmp_path / "sel") is None


@pytest.mark.parametrize("render_mode", [0, 1, 2])
def test_full_background_visible_text_page_requires_ocr_and_preserves_pixels(tmp_path, render_mode):
    source, output = tmp_path / "scan-bg.pdf", tmp_path / "layout.pdf"
    text = "Visible prose over a full-page background scan must survive OCR without going blank."
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.insert_image(page.rect, pixmap=_small_pixmap(), keep_proportion=False)
        page.insert_textbox(fitz.Rect(40, 60, 360, 200), text, fontsize=12, render_mode=render_mode)
        doc.save(source)

    with fitz.open(source) as doc:
        assert engine.layout_evidence.needs_layout_ocr(doc[0])
        assert engine.layout_evidence.has_visible_text(doc[0])

    engine.write_output(source, output, [[block(text, bbox=[.1, .1, .9, .35])]], layout=True, model=engine.MODEL)
    with fitz.open(source) as before, fitz.open(output) as after:
        expected = before[0].get_pixmap(dpi=engine.RENDER_DPI, alpha=False)
        actual = after[0].get_pixmap(dpi=engine.RENDER_DPI, alpha=False)
        assert expected.width == actual.width and expected.height == actual.height
        assert expected.samples == actual.samples
        assert " ".join(after[0].get_text().split()) == text
        assert all(span["type"] == 3 for span in after[0].get_texttrace())
    assert engine.layout_evidence.inspect(output)["prepared"]


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_visible_text_preservation_handles_rotated_cropped_pages(tmp_path, rotation):
    source, output = tmp_path / "rot-crop.pdf", tmp_path / "layout.pdf"
    text = "Rotated cropped visible prose must stay aligned pixel-for-pixel."
    with fitz.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.set_cropbox(fitz.Rect(20, 30, 280, 370))
        page.set_rotation(rotation)
        page.insert_image(page.rect, pixmap=_small_pixmap(), keep_proportion=False)
        page.insert_textbox(fitz.Rect(30, 40, 220, 180), text, fontsize=12)
        doc.save(source)

    engine.write_output(source, output, [[block(text, bbox=[.1, .1, .9, .6])]], layout=True, model=engine.MODEL)
    with fitz.open(source) as before, fitz.open(output) as after:
        expected = before[0].get_pixmap(dpi=engine.RENDER_DPI, alpha=False, annots=False)
        actual = after[0].get_pixmap(dpi=engine.RENDER_DPI, alpha=False, annots=False)
        assert expected.width == actual.width and expected.height == actual.height
        assert expected.samples == actual.samples
        assert after[0].rotation == rotation
        assert after[0].cropbox == before[0].cropbox


def test_clearscan_skewed_prose_requires_ocr_while_curved_logo_and_diagram_labels_do_not(tmp_path):
    with fitz.open() as doc:
        skew_page = doc.new_page(width=400, height=600)
        skew_page.insert_image(fitz.Rect(10, 10, 20, 20), pixmap=_small_pixmap())
        theta = math.radians(0.25)
        morph = (fitz.Point(40, 100), fitz.Matrix(math.cos(theta), math.sin(theta), -math.sin(theta), math.cos(theta), 0, 0))
        skew_page.insert_text((40, 100), "ClearScan skewed line text", fontsize=12, morph=morph)

        logo_page = doc.new_page(width=400, height=600)
        logo_page.insert_image(fitz.Rect(10, 10, 60, 60), pixmap=_small_pixmap())
        logo_page.insert_textbox(fitz.Rect(40, 100, 360, 200), "Normal publisher body paragraph.", fontsize=12)
        logo_page.insert_text((30, 30), "A", fontsize=10, morph=(fitz.Point(30, 30), fitz.Matrix(math.cos(0.05), math.sin(0.05), -math.sin(0.05), math.cos(0.05), 0, 0)))

        diag_page = doc.new_page(width=400, height=600)
        diag_page.insert_image(fitz.Rect(80, 60, 320, 220), pixmap=_small_pixmap())
        diag_page.insert_textbox(fitz.Rect(40, 250, 360, 400), "Publisher prose beneath a diagram.", fontsize=12)
        diag_theta = math.radians(25)
        diag_morph = (fitz.Point(100, 100), fitz.Matrix(math.cos(diag_theta), math.sin(diag_theta), -math.sin(diag_theta), math.cos(diag_theta), 0, 0))
        diag_page.insert_text((100, 100), "Diagram Axis Label", fontsize=10, morph=diag_morph)

        assert engine.layout_evidence.needs_layout_ocr(doc[0])
        assert not engine.layout_evidence.needs_layout_ocr(doc[1])
        assert not engine.layout_evidence.needs_layout_ocr(doc[2])


def test_jstor_scan_with_visible_footer_vs_born_digital_with_tiny_hidden_tag(tmp_path):
    with fitz.open() as doc:
        jstor = doc.new_page(width=400, height=600)
        jstor.insert_image(fitz.Rect(10, 10, 200, 200), pixmap=_small_pixmap())
        jstor.insert_text((20, 580), "Downloaded from JSTOR", fontsize=8, render_mode=0)
        jstor.insert_textbox(fitz.Rect(40, 60, 360, 500), "Scanned article body words. " * 20, fontsize=10, render_mode=3)

        native = doc.new_page(width=400, height=600)
        native.insert_image(fitz.Rect(10, 10, 50, 50), pixmap=_small_pixmap())
        native.insert_textbox(fitz.Rect(40, 60, 360, 500), "Native journal prose words. " * 20, fontsize=10, render_mode=0)
        native.insert_text((20, 20), "hidden-doi", fontsize=8, render_mode=3)

        assert engine.layout_evidence.needs_layout_ocr(doc[0])
        assert not engine.layout_evidence.needs_layout_ocr(doc[1])


def test_mixed_born_digital_cover_and_scan_body_only_ocrs_scan_page(tmp_path):
    source, output, recognition = tmp_path / "mixed.pdf", tmp_path / "layout.pdf", tmp_path / "rec.json"
    cover_text = "Born-digital cover page with publisher logo."
    scan_text = "Scanned body paragraph on page two."
    with fitz.open() as doc:
        p1 = doc.new_page(width=400, height=600)
        p1.insert_image(fitz.Rect(20, 20, 80, 60), pixmap=_small_pixmap())
        p1.insert_textbox(fitz.Rect(40, 100, 360, 240), cover_text, fontsize=12)

        p2 = doc.new_page(width=400, height=600)
        p2.insert_image(p2.rect, pixmap=_small_pixmap(), keep_proportion=False)
        p2.insert_textbox(fitz.Rect(40, 60, 360, 240), "old scanner text", fontsize=12, render_mode=3)
        doc.save(source)

    rows = [[], [block(scan_text, bbox=[.1, .1, .9, .4])]]
    engine.write_output(source, output, rows, layout=True, model=engine.MODEL)
    engine.save_recognition(recognition, engine.layout_evidence.file_sha256(source), rows)

    info = engine.layout_evidence.inspect(output)
    assert info["prepared"] and info["image_pages"] == 1
    with fitz.open(output) as doc:
        assert " ".join(doc[0].get_text().split()) == cover_text
        assert any(span["type"] == 0 for span in doc[0].get_texttrace())
        assert " ".join(doc[1].get_text().split()) == scan_text
        assert all(span["type"] == 3 for span in doc[1].get_texttrace())
    assert selection.read_bound_recognition(output, recognition) == rows

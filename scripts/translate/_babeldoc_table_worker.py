#!/usr/bin/env python3
"""Python 3.12 worker executed inside uvx with BabelDOC==0.7.1 for table export/render."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path


def _make_translator_classes():
    from babeldoc.translator.translator import BaseTranslator

    class _TableBridgeTranslator(BaseTranslator):
        name = "cli-table"

        def __init__(self, lang_in: str, lang_out: str):
            super().__init__(lang_in, lang_out, ignore_cache=True)
            self.model = "cli"

        def do_llm_translate(self, text, rate_limit_params=None):
            raise NotImplementedError("cli backend uses direct paragraph translation")

        def get_formular_placeholder(self, placeholder_id: int | str):
            return (
                "{v" + str(placeholder_id) + "}",
                f"{{\\s*v\\s*{placeholder_id}\\s*}}",
            )

        def get_rich_text_left_placeholder(self, placeholder_id: int | str):
            return (
                f"<style id='{placeholder_id}'>",
                f"<\\s*style\\s*id\\s*=\\s*'\\s*{placeholder_id}\\s*'\\s*>",
            )

        def get_rich_text_right_placeholder(self, placeholder_id: int | str):
            return "</style>", r"<\s*\/\s*style\s*>"

    class CollectorTranslator(_TableBridgeTranslator):
        name = "cli-collect"

        def __init__(self, lang_in: str, lang_out: str):
            super().__init__(lang_in, lang_out)
            self.calls: list[str] = []
            self.unique_order: list[str] = []
            self._seen: set[str] = set()

        def do_translate(self, text: str, rate_limit_params=None) -> str:
            self.calls.append(text)
            if text not in self._seen:
                self._seen.add(text)
                self.unique_order.append(text)
            return text

    class LookupTranslator(_TableBridgeTranslator):
        name = "cli-lookup"

        def __init__(self, lang_in: str, lang_out: str, mapping: dict[str, str]):
            super().__init__(lang_in, lang_out)
            self.mapping = mapping
            self.hits = 0
            self.misses: list[str] = []

        def do_translate(self, text: str, rate_limit_params=None) -> str:
            if text in self.mapping:
                self.hits += 1
                return self.mapping[text]
            self.misses.append(text)
            raise KeyError(f"translation table lookup miss: {text[:120]!r}")

    return CollectorTranslator, LookupTranslator


def _run_babeldoc(input_pdf: Path, output_dir: Path, translator, lang_out: str):
    from babeldoc.docvision.base_doclayout import DocLayoutModel
    from babeldoc.format.pdf import high_level
    from babeldoc.format.pdf.translation_config import (
        TranslationConfig,
        WatermarkOutputMode,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    doc_layout_model = DocLayoutModel.load_onnx()
    config = TranslationConfig(
        translator=translator,
        input_file=str(input_pdf),
        lang_in="auto",
        lang_out=lang_out,
        doc_layout_model=doc_layout_model,
        output_dir=str(output_dir),
        no_mono=True,
        no_dual=False,
        use_alternating_pages_dual=True,
        watermark_output_mode=WatermarkOutputMode.NoWatermark,
        auto_enable_ocr_workaround=True,
        auto_extract_glossary=False,
        save_auto_extracted_glossary=False,
        pool_max_workers=1,
        qps=100,
        use_rich_pbar=False,
    )
    return high_level.translate(config)


def cmd_export(args: argparse.Namespace) -> None:
    CollectorTranslator, _ = _make_translator_classes()
    work_dir = Path(args.work_dir)
    if work_dir.exists():
        shutil.rmtree(work_dir)
    t0 = time.perf_counter()
    collector = CollectorTranslator("auto", args.lang_out)
    _run_babeldoc(Path(args.input_pdf), work_dir / "pass1", collector, args.lang_out)
    elapsed = time.perf_counter() - t0
    payload = {
        "total_calls": len(collector.calls),
        "unique_segments": collector.unique_order,
        "elapsed_seconds": round(elapsed, 3),
    }
    out = Path(args.raw_segments_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _restore_original_cropboxes(dual_pdf: Path, source_pdf: Path) -> None:
    import pymupdf

    with pymupdf.open(dual_pdf) as dual, pymupdf.open(source_pdf) as source:
        if len(dual) != 2 * len(source):
            raise ValueError("alternating PDF page count does not match source")
        changed = False
        for index, page in enumerate(source):
            original = dual[2 * index]
            if original.mediabox != page.mediabox or original.rotation != page.rotation:
                raise ValueError(f"original page {index + 1} geometry does not match source")
            if original.cropbox != page.cropbox:
                original.set_cropbox(page.cropbox)
                changed = True
        if changed:
            dual.saveIncr()


def cmd_render(args: argparse.Namespace) -> None:
    _, LookupTranslator = _make_translator_classes()
    mapping = json.loads(Path(args.mapping_json).read_text(encoding="utf-8"))
    if not isinstance(mapping, dict):
        raise ValueError("mapping JSON must be an object")

    work_dir = Path(args.work_dir)
    out_dir = work_dir / "pass2"
    if out_dir.exists():
        shutil.rmtree(out_dir)

    t0 = time.perf_counter()
    lookup = LookupTranslator("auto", args.lang_out, mapping)
    result = _run_babeldoc(Path(args.input_pdf), out_dir, lookup, args.lang_out)
    elapsed = time.perf_counter() - t0

    if lookup.misses:
        raise RuntimeError(f"lookup misses during render: {len(lookup.misses)}")

    dual_pdf = result.no_watermark_dual_pdf_path or result.dual_pdf_path
    if not dual_pdf or not Path(dual_pdf).exists():
        matches = sorted(path for path in out_dir.rglob("*dual.pdf") if path.is_file())
        if len(matches) != 1:
            raise RuntimeError(
                f"expected one dual PDF under {out_dir}, found {len(matches)}"
            )
        dual_pdf = matches[0]

    candidate_pdf = Path(args.candidate_pdf)
    candidate_pdf.parent.mkdir(parents=True, exist_ok=True)
    _restore_original_cropboxes(Path(dual_pdf), Path(args.input_pdf))
    shutil.move(str(dual_pdf), str(candidate_pdf))
    stats = {
        "hits": lookup.hits,
        "misses": len(lookup.misses),
        "elapsed_seconds": round(elapsed, 3),
    }
    print(json.dumps(stats, ensure_ascii=False), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--input-pdf", required=True)
    p_exp.add_argument("--work-dir", required=True)
    p_exp.add_argument("--lang-out", required=True)
    p_exp.add_argument("--raw-segments-json", required=True)

    p_ren = sub.add_parser("render")
    p_ren.add_argument("--input-pdf", required=True)
    p_ren.add_argument("--work-dir", required=True)
    p_ren.add_argument("--lang-out", required=True)
    p_ren.add_argument("--mapping-json", required=True)
    p_ren.add_argument("--candidate-pdf", required=True)

    args = parser.parse_args(argv)
    if args.command == "export":
        cmd_export(args)
    else:
        cmd_render(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

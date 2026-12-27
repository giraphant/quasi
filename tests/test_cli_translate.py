"""Tests for the two-pass `cli` translation backend (export, verify, replay)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

from translate import cli_translate  # noqa: E402
from translate import coverage  # noqa: E402
from translate import pdf2zh_translate as pdf2zh  # noqa: E402
from translate import translate as translate_cli  # noqa: E402
from translate import translate_commit as commit  # noqa: E402
from translate.immersive_translate import TranslationError  # noqa: E402


FULL = "行动的形状是什么样的 " * 12


def make_pdf(path: Path, pages: int = 4) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"Sample body page {index + 1} content.")
    doc.save(str(path))
    doc.close()
    return path


def fake_export_worker(raw_segments: list[str], *, total_calls: int | None = None):
    def run(subcommand: str, extra_args: list[str]) -> None:
        assert subcommand == "export"
        out_index = extra_args.index("--raw-segments-json") + 1
        out_path = Path(extra_args[out_index])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {
                    "total_calls": total_calls if total_calls is not None else len(raw_segments),
                    "unique_segments": raw_segments,
                    "elapsed_seconds": 0.1,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    return run


def test_cli_backend_requires_no_api_keys_and_fingerprints_engine(monkeypatch):
    assert translate_cli.missing_configuration("cli") == []
    fp_zh = translate_cli.backend_config_fingerprint("cli", "zh-CN")
    fp_zh_short = translate_cli.backend_config_fingerprint("cli", "zh")
    assert fp_zh == fp_zh_short

    monkeypatch.setattr(pdf2zh, "BABELDOC_SPEC", "BabelDOC==9.9.9")
    assert translate_cli.backend_config_fingerprint("cli", "zh") != fp_zh


def test_export_creates_batches_and_reuses_matching_table_without_clobbering_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = make_pdf(tmp_path / "sources" / "demo-paper.pdf", pages=4)
    segments = [
        "Title: Epistemic Authority",
        "Equation F(k) = {v1} exp(-{v2}k) holds.",
        "Second paragraph with <style id='0'>emphasis</style>.",
        "Conclusion sentence.",
    ]
    calls = 0

    def counting_worker(subcommand: str, extra_args: list[str]) -> None:
        nonlocal calls
        calls += 1
        fake_export_worker(segments, total_calls=6)(subcommand, extra_args)

    monkeypatch.setattr(cli_translate, "_run_worker", counting_worker)

    first = cli_translate.export_table(
        project_root=tmp_path,
        slug="demo-paper",
        source_file=source,
        target_language="zh-CN",
        max_items=2,
        max_chars=500,
    )
    assert first["status"] == "succeeded"
    assert first["reused"] is False
    assert first["target_language"] == "zh"
    assert first["unique_segments"] == 4
    assert first["total_calls"] == 6
    assert first["batch_count"] == 2
    assert calls == 1

    tdir = tmp_path / first["table_dir"]
    assert (tdir / "manifest.json").is_file()
    assert (tdir / "outline_sample.json").is_file()
    b1_in = json.loads((tdir / "batches" / "batch-001.in.json").read_text(encoding="utf-8"))
    assert b1_in["segments"][1]["placeholders"] == ["{v1}", "{v2}"]

    # Simulate an already-completed first batch; re-exporting same source must reuse & preserve it.
    b1_out = tdir / "batches" / "batch-001.out.json"
    b1_out.write_text(
        json.dumps(
            {
                "batch": 1,
                "translations": [
                    {"id": 1, "dst": "标题：认识论权威"},
                    {"id": 2, "dst": "公式 F(k) = {v1} exp(-{v2}k) 成立。"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    second = cli_translate.export_table(
        project_root=tmp_path,
        slug="demo-paper",
        source_file=source,
        target_language="zh",
        max_items=2,
        max_chars=500,
    )
    assert second["reused"] is True
    assert calls == 1
    assert b1_out.is_file()

    # Modifying the source PDF must invalidate stale batches and re-export.
    make_pdf(source, pages=5)
    third = cli_translate.export_table(
        project_root=tmp_path,
        slug="demo-paper",
        source_file=source,
        target_language="zh",
        max_items=2,
        max_chars=500,
    )
    assert third["reused"] is False
    assert calls == 2
    assert not b1_out.exists()


def test_verify_catches_missing_ids_and_placeholder_mismatches_per_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = make_pdf(tmp_path / "sources" / "verify-paper.pdf", pages=4)
    segments = [
        "Equation {v1} and {v2}.",
        "Styled <style id='0'>term</style> here.",
        "Final remark.",
    ]
    monkeypatch.setattr(cli_translate, "_run_worker", fake_export_worker(segments))
    exported = cli_translate.export_table(
        project_root=tmp_path,
        slug="verify-paper",
        source_file=source,
        target_language="zh",
        max_items=2,
    )
    tdir = tmp_path / exported["table_dir"]

    # Initially all batches are pending.
    pending_report, _ = cli_translate.verify_table(
        project_root=tmp_path,
        slug="verify-paper",
        target_language="zh",
    )
    assert pending_report["ok"] is False
    assert pending_report["pending_batches"] == [1, 2]

    # Write batch 1 with a dropped placeholder `{v2}` and dropped `</style>`.
    (tdir / "batches" / "batch-001.out.json").write_text(
        json.dumps(
            {
                "batch": 1,
                "translations": [
                    {"id": 1, "dst": "公式 {v1}。"},
                    {"id": 2, "dst": "带样式的 <style id='0'>术语。"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bad_report, _ = cli_translate.verify_table(
        project_root=tmp_path,
        slug="verify-paper",
        target_language="zh",
        batch=1,
    )
    assert bad_report["ok"] is False
    assert bad_report["failed_batches"] == [1]
    mismatches = bad_report["diagnostics"][0]["placeholder_mismatches"]
    assert [m["id"] for m in mismatches] == [1, 2]

    # Fix batch 1 and verify single batch passes even while batch 2 is still pending.
    (tdir / "batches" / "batch-001.out.json").write_text(
        json.dumps(
            {
                "batch": 1,
                "translations": [
                    {"id": 1, "dst": "公式 {v1} 与 {v2}。"},
                    {"id": 2, "dst": "带样式的 <style id='0'>术语</style>。"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    b1_ok, _ = cli_translate.verify_table(
        project_root=tmp_path,
        slug="verify-paper",
        target_language="zh",
        batch=1,
    )
    assert b1_ok["ok"] is True
    assert b1_ok["completed_batches"] == [1]

    # Complete batch 2 and verify full table + mapping collection.
    (tdir / "batches" / "batch-002.out.json").write_text(
        json.dumps(
            {
                "batch": 2,
                "translations": [{"id": 3, "dst": "结语。"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    full_ok, mapping = cli_translate.verify_table(
        project_root=tmp_path,
        slug="verify-paper",
        target_language="zh",
        source_file=source,
        collect_mapping=True,
    )
    assert full_ok["ok"] is True
    assert full_ok["completed_batches"] == [1, 2]
    assert mapping == {
        "Equation {v1} and {v2}.": "公式 {v1} 与 {v2}。",
        "Styled <style id='0'>term</style> here.": "带样式的 <style id='0'>术语</style>。",
        "Final remark.": "结语。",
    }


def test_cli_backend_refuses_incomplete_table_and_commits_complete_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = make_pdf(tmp_path / "sources" / "commit-paper.pdf", pages=4)
    source_sha = commit.sha256_file(source)
    segments = ["Paragraph one.", "Paragraph two."]

    rendered_mappings: list[dict[str, str]] = []

    def fake_worker(subcommand: str, extra_args: list[str]) -> None:
        if subcommand == "export":
            fake_export_worker(segments)(subcommand, extra_args)
            return
        assert subcommand == "render"
        mapping_path = Path(extra_args[extra_args.index("--mapping-json") + 1])
        candidate_path = Path(extra_args[extra_args.index("--candidate-pdf") + 1])
        rendered_mappings.append(json.loads(mapping_path.read_text(encoding="utf-8")))
        coverage.build_dual(candidate_path, [FULL] * 4)

    monkeypatch.setattr(cli_translate, "_run_worker", fake_worker)

    exported = cli_translate.export_table(
        project_root=tmp_path,
        slug="commit-paper",
        source_file=source,
        target_language="zh",
    )
    tdir = tmp_path / exported["table_dir"]

    # Running before batches are filled must fail loudly.
    with pytest.raises(TranslationError, match="incomplete or invalid"):
        cli_translate.translate_to_candidate(
            project_root=tmp_path,
            slug="commit-paper",
            source_pdf=source,
            candidate_pdf=tmp_path / "cand-fail.pdf",
            target_language="zh",
            work_dir=tmp_path / "work-fail",
            on_state=lambda *args: None,
        )

    # Fill the batch and run the full strict transaction via translate_commit.
    (tdir / "batches" / "batch-001.out.json").write_text(
        json.dumps(
            {
                "batch": 1,
                "translations": [
                    {"id": 1, "dst": "第一段。"},
                    {"id": 2, "dst": "第二段。"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    receipt = commit.run_transaction(
        project_root=tmp_path,
        slug="commit-paper",
        backend="cli",
        target_language="zh",
        source_file=source,
        expected_source_sha256=source_sha,
        toc_json=None,
        toc_page_side="original",
        attempt=1,
        config_fingerprint=translate_cli.backend_config_fingerprint("cli", "zh"),
        backend_runner=translate_cli.backend_runner(
            "cli", project_root=tmp_path, slug="commit-paper"
        ),
        add_toc=lambda **kwargs: 0,
        repair_tounicode=lambda path: {},
        check_coverage=coverage.check,
    )
    assert receipt["status"] == "succeeded"
    assert receipt["backend"] == "cli"
    assert (tmp_path / receipt["output_path"]).is_file()
    assert (tmp_path / receipt["manifest_path"]).is_file()
    assert rendered_mappings == [{"Paragraph one.": "第一段。", "Paragraph two.": "第二段。"}]


def test_strict_cli_observe_and_verify_subcommands_for_cli_backend(tmp_path: Path):
    source = make_pdf(tmp_path / "sources" / "cli-subcmd.pdf", pages=4)
    env = os.environ.copy()
    env["QUASI_TRANSLATE_BACKEND"] = "cli"

    obs = subprocess.run(
        [
            sys.executable,
            str(PLUGIN_ROOT / "scripts" / "translate" / "translate.py"),
            "observe",
            "cli-subcmd",
            "--source-file",
            str(source),
            "--target-language",
            "zh",
            "--mode",
            "initial",
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert obs.returncode == 0
    obs_receipt = json.loads(obs.stdout)
    assert obs_receipt["backend"] == "cli"
    assert obs_receipt["signal"] == "missing"

    ver = subprocess.run(
        [
            sys.executable,
            str(PLUGIN_ROOT / "scripts" / "translate" / "translate.py"),
            "verify",
            "cli-subcmd",
            "--target-language",
            "zh",
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert ver.returncode == 1
    ver_receipt = json.loads(ver.stdout)
    assert ver_receipt["status"] == "failed"
    assert ver_receipt["failure"]["code"] == "translation.table_missing"


def test_cli_restores_only_original_cropboxes_without_touching_translations(tmp_path):
    from translate import _babeldoc_table_worker as worker

    source = tmp_path / "source.pdf"
    dual = tmp_path / "dual.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=600)
        page.insert_text((40, 70), "Original words inside crop")
        page.set_cropbox(pymupdf.Rect(10, 20, 390, 580))
        doc.save(source)
    with pymupdf.open(source) as src, pymupdf.open() as doc:
        doc.insert_pdf(src)
        doc[0].set_cropbox(doc[0].mediabox)
        translated = doc.new_page(width=400, height=600)
        translated.insert_text((50, 80), "Translated page unchanged")
        doc.save(dual)
    with pymupdf.open(dual) as doc:
        translated_pixels = doc[1].get_pixmap().samples
        translated_text = doc[1].get_text()
    worker._restore_original_cropboxes(dual, source)
    with pymupdf.open(source) as src, pymupdf.open(dual) as doc:
        assert src[0].rect == doc[0].rect
        assert src[0].get_pixmap().samples == doc[0].get_pixmap().samples
        assert doc[1].get_pixmap().samples == translated_pixels
        assert doc[1].get_text() == translated_text


def test_cli_rejects_unexpected_original_geometry_before_crop_restoration(tmp_path):
    from translate import _babeldoc_table_worker as worker

    source = make_pdf(tmp_path / "source.pdf", pages=1)
    dual = make_pdf(tmp_path / "dual.pdf", pages=2)
    with pymupdf.open(dual) as doc:
        doc[0].set_mediabox(pymupdf.Rect(0, 0, 100, 100))
        doc.saveIncr()
    with pytest.raises(ValueError, match="geometry does not match"):
        worker._restore_original_cropboxes(dual, source)

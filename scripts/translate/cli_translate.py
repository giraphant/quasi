#!/usr/bin/env python3
"""Two-pass BabelDOC translation backend driven by an external interactive CLI translator.

Pass 1 (`export_table`) extracts unique translatable segments and chunks them into
source-bound batch JSON files under `processing/translations/{slug}-{lang}-table/`.
An interactive translator session (dispatched by the skill via connectors/rex.md)
fills each batch and validates with `verify_table`.
Pass 2 (`translate_to_candidate`) verifies the completed table against the exact
source SHA-256 and replays verified translations through BabelDOC to emit the
alternating bilingual candidate PDF for `translate_commit.run_transaction`.
"""

from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from translate.immersive_translate import TranslationError  # noqa: E402
from translate.pdf2zh_translate import BABELDOC_SPEC, PDF2ZH_PYTHON  # noqa: E402
from translate.translate_commit import (  # noqa: E402
    TranslateContractError,
    output_paths,
    project_relative,
    sha256_file,
    validate_language,
    validate_project_source,
    validate_slug,
)

TABLE_SCHEMA = "quasi.translation.table/0.1"
DEFAULT_MAX_BATCH_ITEMS = 35
DEFAULT_MAX_BATCH_CHARS = 8000
WORKER_SCRIPT = Path(__file__).resolve().with_name("_babeldoc_table_worker.py")

PLACEHOLDER_RE = re.compile(
    r"\{\s*v\s*\d+\s*\}|<\s*style\s+id\s*=\s*'\s*\d+\s*'\s*>|<\s*/\s*style\s*>"
)


def extract_placeholders(text: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", match.group(0)).strip()
        for match in PLACEHOLDER_RE.finditer(text)
    ]


def table_dir_for(*, project_root: Path, slug: str, target_language: str) -> Path:
    paths = output_paths(
        project_root=project_root,
        slug=slug,
        target_language=target_language,
    )
    output_dir = paths["output_dir"]
    stem = paths["stem"]
    assert isinstance(output_dir, Path) and isinstance(stem, str)
    return output_dir / f"{stem}-table"


def _provider_language(canonical: str) -> str:
    return "zh-CN" if canonical == "zh" else canonical


def build_worker_command(subcommand: str, extra_args: list[str]) -> list[str]:
    return [
        "uvx",
        "--python",
        PDF2ZH_PYTHON,
        "--with",
        BABELDOC_SPEC,
        "python",
        str(WORKER_SCRIPT),
        subcommand,
        *extra_args,
    ]


def _run_worker(subcommand: str, extra_args: list[str]) -> None:
    if shutil.which("uvx") is None:
        raise TranslationError(
            "uvx not found. Install uv (https://docs.astral.sh/uv/) to use the cli backend.",
        )
    cmd = build_worker_command(subcommand, extra_args)
    child_env = os.environ.copy()
    child_env.pop("PYTHONPATH", None)
    result = subprocess.run(cmd, check=False, env=child_env, stdout=sys.stderr)
    if result.returncode != 0:
        raise TranslationError(
            f"BabelDOC table worker ({subcommand}) exited {result.returncode}.",
        )


def chunk_segments(
    segments: list[dict[str, Any]],
    *,
    max_items: int = DEFAULT_MAX_BATCH_ITEMS,
    max_chars: int = DEFAULT_MAX_BATCH_CHARS,
) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    for segment in segments:
        length = len(segment["src"])
        if current and (len(current) >= max_items or current_chars + length > max_chars):
            batches.append(current)
            current = []
            current_chars = 0
        current.append(segment)
        current_chars += length
    if current:
        batches.append(current)
    return batches


def build_outline_sample(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sample: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    total_chars = 0

    def add(seg: dict[str, Any]) -> None:
        nonlocal total_chars
        sid = int(seg["id"])
        if sid in seen_ids:
            return
        seen_ids.add(sid)
        sample.append({"id": sid, "src": seg["src"]})
        total_chars += len(seg["src"])

    for seg in segments[:8]:
        add(seg)
    for seg in segments:
        if len(sample) >= 30 or total_chars >= 12000:
            break
        text = seg["src"].strip()
        if 8 <= len(text) <= 140:
            add(seg)
    return sample


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _existing_manifest_matches(
    table_dir: Path,
    *,
    slug: str,
    source_sha256: str,
    target_language: str,
) -> dict[str, Any] | None:
    manifest_path = table_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = _read_json(manifest_path)
    except Exception:
        return None
    if not isinstance(manifest, dict):
        return None
    if (
        manifest.get("schema_version") != TABLE_SCHEMA
        or manifest.get("slug") != slug
        or manifest.get("source_sha256") != source_sha256
        or manifest.get("target_language") != target_language
        or manifest.get("engine") != BABELDOC_SPEC
    ):
        return None
    batches = manifest.get("batches")
    if not isinstance(batches, list):
        return None
    for entry in batches:
        if not isinstance(entry, dict) or not isinstance(entry.get("input"), str):
            return None
        if not (table_dir / entry["input"]).is_file():
            return None
    return manifest


def export_table(
    *,
    project_root: Path,
    slug: str,
    source_file: Path,
    target_language: str,
    max_items: int = DEFAULT_MAX_BATCH_ITEMS,
    max_chars: int = DEFAULT_MAX_BATCH_CHARS,
) -> dict[str, Any]:
    root = project_root.expanduser().resolve()
    slug = validate_slug(slug)
    canonical_lang = validate_language(target_language)
    provider_lang = _provider_language(canonical_lang)
    source = validate_project_source(
        source_file,
        root,
        slug=slug,
        target_language=canonical_lang,
    )
    source_sha = sha256_file(source)
    tdir = table_dir_for(project_root=root, slug=slug, target_language=canonical_lang)

    existing = _existing_manifest_matches(
        tdir,
        slug=slug,
        source_sha256=source_sha,
        target_language=canonical_lang,
    )
    if existing is not None:
        return {
            "status": "succeeded",
            "reused": True,
            "slug": slug,
            "target_language": canonical_lang,
            "source_path": project_relative(source, root),
            "source_sha256": source_sha,
            "table_dir": project_relative(tdir, root),
            "manifest_path": project_relative(tdir / "manifest.json", root),
            "outline_sample_path": project_relative(tdir / "outline_sample.json", root),
            "glossary_path": project_relative(tdir / "glossary.json", root),
            "engine": BABELDOC_SPEC,
            "total_calls": existing["total_calls"],
            "unique_segments": existing["unique_segments"],
            "batch_count": existing["batch_count"],
        }

    with tempfile.TemporaryDirectory(prefix=f"quasi-cli-export-{slug}-") as tmp_root:
        tmp_path = Path(tmp_root)
        raw_json = tmp_path / "raw_segments.json"
        _run_worker(
            "export",
            [
                "--input-pdf",
                str(source),
                "--work-dir",
                str(tmp_path / "work"),
                "--lang-out",
                provider_lang,
                "--raw-segments-json",
                str(raw_json),
            ],
        )
        raw = _read_json(raw_json)

    unique_texts = raw.get("unique_segments")
    if not isinstance(unique_texts, list):
        raise TranslationError("BabelDOC export returned invalid segment list.")

    segments = [
        {
            "id": index,
            "src": str(text),
            "placeholders": extract_placeholders(str(text)),
        }
        for index, text in enumerate(unique_texts, start=1)
    ]
    batches = chunk_segments(segments, max_items=max_items, max_chars=max_chars)

    batches_dir = tdir / "batches"
    if batches_dir.exists():
        shutil.rmtree(batches_dir)
    batches_dir.mkdir(parents=True, exist_ok=True)

    batch_entries: list[dict[str, Any]] = []
    for index, batch in enumerate(batches, start=1):
        in_rel = f"batches/batch-{index:03d}.in.json"
        out_rel = f"batches/batch-{index:03d}.out.json"
        _write_json(
            tdir / in_rel,
            {
                "batch": index,
                "target_language": canonical_lang,
                "segments": batch,
            },
        )
        batch_entries.append(
            {
                "batch": index,
                "input": in_rel,
                "output": out_rel,
                "count": len(batch),
                "chars": sum(len(seg["src"]) for seg in batch),
                "placeholder_segments": sum(1 for seg in batch if seg["placeholders"]),
            }
        )

    outline = {
        "slug": slug,
        "target_language": canonical_lang,
        "source_path": project_relative(source, root),
        "samples": build_outline_sample(segments),
    }
    _write_json(tdir / "outline_sample.json", outline)

    manifest = {
        "schema_version": TABLE_SCHEMA,
        "slug": slug,
        "source_path": project_relative(source, root),
        "source_sha256": source_sha,
        "target_language": canonical_lang,
        "provider_target_language": provider_lang,
        "engine": BABELDOC_SPEC,
        "total_calls": int(raw.get("total_calls", len(segments))),
        "unique_segments": len(segments),
        "batch_count": len(batch_entries),
        "batches": batch_entries,
    }
    _write_json(tdir / "manifest.json", manifest)

    return {
        "status": "succeeded",
        "reused": False,
        "slug": slug,
        "target_language": canonical_lang,
        "source_path": manifest["source_path"],
        "source_sha256": source_sha,
        "table_dir": project_relative(tdir, root),
        "manifest_path": project_relative(tdir / "manifest.json", root),
        "outline_sample_path": project_relative(tdir / "outline_sample.json", root),
        "glossary_path": project_relative(tdir / "glossary.json", root),
        "engine": BABELDOC_SPEC,
        "total_calls": manifest["total_calls"],
        "unique_segments": manifest["unique_segments"],
        "batch_count": manifest["batch_count"],
    }


def _verify_one_batch(
    in_path: Path,
    out_path: Path,
    batch_number: int,
) -> tuple[dict[str, Any], dict[str, str]]:
    in_data = _read_json(in_path)
    segments = in_data.get("segments")
    if not isinstance(segments, list):
        raise TranslateContractError(
            "translation.table_invalid",
            f"batch {batch_number} input has no segments list: {in_path}",
        )
    seg_by_id = {int(seg["id"]): seg for seg in segments}
    if not out_path.is_file():
        return (
            {
                "batch": batch_number,
                "status": "pending",
                "expected_count": len(seg_by_id),
                "output": out_path.name,
            },
            {},
        )

    try:
        out_data = _read_json(out_path)
    except Exception as exc:
        return (
            {
                "batch": batch_number,
                "status": "failed",
                "error": f"invalid JSON in {out_path.name}: {exc}",
            },
            {},
        )

    items = out_data.get("translations") if isinstance(out_data, dict) else None
    if not isinstance(items, list):
        return (
            {
                "batch": batch_number,
                "status": "failed",
                "error": f"{out_path.name} must contain a top-level 'translations' list",
            },
            {},
        )

    dst_by_id: dict[int, str] = {}
    duplicate_ids: list[int] = []
    invalid_items: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or "id" not in item or "dst" not in item:
            invalid_items.append(f"item[{index}] missing id or dst")
            continue
        try:
            sid = int(item["id"])
        except (TypeError, ValueError):
            invalid_items.append(f"item[{index}] non-integer id")
            continue
        if sid in dst_by_id:
            duplicate_ids.append(sid)
        dst_by_id[sid] = str(item["dst"])

    missing_ids = sorted(set(seg_by_id) - set(dst_by_id))
    extra_ids = sorted(set(dst_by_id) - set(seg_by_id))
    empty_ids = sorted(sid for sid, dst in dst_by_id.items() if not dst.strip())
    placeholder_mismatches: list[dict[str, Any]] = []
    for sid, seg in seg_by_id.items():
        if sid not in dst_by_id:
            continue
        expected = collections.Counter(seg.get("placeholders") or extract_placeholders(seg["src"]))
        actual = collections.Counter(extract_placeholders(dst_by_id[sid]))
        if expected != actual:
            placeholder_mismatches.append(
                {
                    "id": sid,
                    "expected": list(expected.elements()),
                    "actual": list(actual.elements()),
                }
            )

    if invalid_items or duplicate_ids or missing_ids or extra_ids or empty_ids or placeholder_mismatches:
        return (
            {
                "batch": batch_number,
                "status": "failed",
                "expected_count": len(seg_by_id),
                "translated_count": len(dst_by_id),
                "invalid_items": invalid_items,
                "duplicate_ids": sorted(set(duplicate_ids)),
                "missing_ids": missing_ids,
                "extra_ids": extra_ids,
                "empty_ids": empty_ids,
                "placeholder_mismatches": placeholder_mismatches,
            },
            {},
        )

    mapping = {seg["src"]: dst_by_id[sid] for sid, seg in seg_by_id.items()}
    return (
        {
            "batch": batch_number,
            "status": "passed",
            "expected_count": len(seg_by_id),
            "translated_count": len(dst_by_id),
        },
        mapping,
    )


def verify_table(
    *,
    project_root: Path,
    slug: str,
    target_language: str,
    source_file: Path | None = None,
    batch: int | None = None,
    collect_mapping: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    root = project_root.expanduser().resolve()
    slug = validate_slug(slug)
    canonical_lang = validate_language(target_language)
    tdir = table_dir_for(project_root=root, slug=slug, target_language=canonical_lang)
    manifest_path = tdir / "manifest.json"
    if not manifest_path.is_file():
        raise TranslateContractError(
            "translation.table_missing",
            f"translation table not found: {project_relative(manifest_path, root)}; "
            f"run `quasi translate export {slug} --source-file ... --target-language {canonical_lang} --json` first",
        )
    try:
        manifest = _read_json(manifest_path)
    except Exception as exc:
        raise TranslateContractError(
            "translation.table_invalid",
            f"invalid table manifest: {exc}",
        ) from exc

    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != TABLE_SCHEMA
        or manifest.get("slug") != slug
        or manifest.get("target_language") != canonical_lang
    ):
        raise TranslateContractError(
            "translation.table_invalid",
            "table manifest does not match requested slug or target language",
        )
    if manifest.get("engine") != BABELDOC_SPEC:
        raise TranslateContractError(
            "translation.table_engine_mismatch",
            f"table engine {manifest.get('engine')!r} does not match configured {BABELDOC_SPEC!r}; re-run export",
        )

    if source_file is not None:
        source = validate_project_source(
            source_file,
            root,
            slug=slug,
            target_language=canonical_lang,
        )
        source_sha = sha256_file(source)
        if manifest.get("source_sha256") != source_sha:
            raise TranslateContractError(
                "translation.table_source_mismatch",
                "translation table source_sha256 does not match the current source PDF; re-run export",
            )

    entries = manifest.get("batches")
    if not isinstance(entries, list):
        raise TranslateContractError(
            "translation.table_invalid",
            "table manifest missing batches list",
        )

    if batch is not None:
        selected = [entry for entry in entries if int(entry.get("batch", -1)) == batch]
        if not selected:
            raise TranslateContractError(
                "translation.table_batch_missing",
                f"batch {batch} not found in table manifest (total batches: {len(entries)})",
            )
    else:
        selected = entries

    passed: list[int] = []
    pending: list[int] = []
    failed: list[int] = []
    diagnostics: list[dict[str, Any]] = []
    merged_mapping: dict[str, str] = {}

    for entry in selected:
        bnum = int(entry["batch"])
        in_path = tdir / entry["input"]
        out_path = tdir / entry["output"]
        if not in_path.is_file():
            raise TranslateContractError(
                "translation.table_invalid",
                f"missing batch input file: {project_relative(in_path, root)}",
            )
        diag, batch_map = _verify_one_batch(in_path, out_path, bnum)
        status = diag["status"]
        if status == "passed":
            passed.append(bnum)
            if collect_mapping:
                merged_mapping.update(batch_map)
        elif status == "pending":
            pending.append(bnum)
            diagnostics.append(diag)
        else:
            failed.append(bnum)
            diagnostics.append(diag)

    ok = not pending and not failed
    report = {
        "status": "succeeded" if ok else "failed",
        "ok": ok,
        "slug": slug,
        "target_language": canonical_lang,
        "source_path": manifest.get("source_path"),
        "source_sha256": manifest.get("source_sha256"),
        "table_dir": project_relative(tdir, root),
        "engine": manifest.get("engine"),
        "checked_batches": [int(entry["batch"]) for entry in selected],
        "batch_count": len(entries),
        "completed_batches": passed,
        "pending_batches": pending,
        "failed_batches": failed,
        "diagnostics": diagnostics,
    }
    return report, merged_mapping


def translate_to_candidate(
    *,
    project_root: Path,
    slug: str,
    source_pdf: Path,
    candidate_pdf: Path,
    target_language: str,
    work_dir: Path,
    on_state,
) -> dict[str, object]:
    """Verify the completed table for this exact source and replay it via BabelDOC."""
    canonical_lang = validate_language(target_language)
    provider_lang = _provider_language(canonical_lang)
    try:
        report, mapping = verify_table(
            project_root=project_root,
            slug=slug,
            target_language=canonical_lang,
            source_file=source_pdf,
            collect_mapping=True,
        )
    except TranslateContractError as exc:
        raise TranslationError(f"{exc.code}: {exc}") from exc

    if not report["ok"]:
        raise TranslationError(
            "cli translation table is incomplete or invalid: "
            f"pending_batches={report['pending_batches']}, "
            f"failed_batches={report['failed_batches']}. "
            f"Run `quasi translate verify {slug} --target-language {canonical_lang} --json` for details.",
        )

    work_dir.mkdir(parents=True, exist_ok=False)
    mapping_path = work_dir / "mapping.json"
    _write_json(mapping_path, mapping)

    on_state("backend_running", None)
    _run_worker(
        "render",
        [
            "--input-pdf",
            str(source_pdf),
            "--work-dir",
            str(work_dir / "babeldoc"),
            "--lang-out",
            provider_lang,
            "--mapping-json",
            str(mapping_path),
            "--candidate-pdf",
            str(candidate_pdf),
        ],
    )
    return {"task_id": None}

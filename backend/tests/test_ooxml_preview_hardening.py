"""Focused tests for OOXML decompression hardening in document_preview_service."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.exceptions import ValidationError
from app.services.document_preview_service import (
    MAX_OOXML_ARCHIVE_ENTRIES,
    MAX_OOXML_ENTRY_BYTES,
    MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES,
    _read_ooxml_entry_bounded,
    _validate_ooxml_archive,
    build_file_preview,
)
from app.services.file_generation_service import GeneratedFileSpec, file_generation_service


def _write_zip(path: Path, entries: list[tuple[str, bytes]], *, compress: int = zipfile.ZIP_DEFLATED) -> None:
    with zipfile.ZipFile(str(path), mode="w", compression=compress) as zf:
        for name, data in entries:
            zf.writestr(name, data)


def test_ooxml_rejects_oversized_xml_entry(tmp_path):
    p = tmp_path / "big_slide.pptx"
    oversized = b"<x>" + (b"A" * (MAX_OOXML_ENTRY_BYTES + 10)) + b"</x>"
    _write_zip(p, [("ppt/slides/slide1.xml", oversized)])
    with pytest.raises(ValidationError, match="per-entry"):
        build_file_preview(
            p,
            original_name="big_slide.pptx",
            mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )


def test_ooxml_rejects_excessive_total_uncompressed_size(tmp_path):
    p = tmp_path / "huge_total.xlsx"
    # Build archive with 6 distinct entries each slightly under 5 MB (total > 25 MB)
    # Use stored/incompressible-ish bytes? Actually use deterministic pseudo-random bytes so ratio stays low!
    import random
    rng = random.Random(42)
    chunk_size = MAX_OOXML_ENTRY_BYTES - 1024
    # 6 entries * ~5 MB = ~30 MB > 25 MB aggregate limit
    # To keep test fast, monkeypatch MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES below aggregate
    entries = [(f"xl/worksheets/sheet{i}.xml", f"<w>{'abcdefghij' * 100}</w>".encode()) for i in range(1, 7)]
    _write_zip(p, entries, compress=zipfile.ZIP_STORED)
    with patch("app.services.document_preview_service.MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES", 2000):
        with pytest.raises(ValidationError, match="total uncompressed"):
            build_file_preview(
                p,
                original_name="huge_total.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )


def test_ooxml_rejects_suspicious_compression_ratio(tmp_path):
    p = tmp_path / "ratio_bomb.pptx"
    # 200 KB of repeated 'A' compresses to < 1 KB -> ratio > 200x (> 100.0 limit)
    payload = b"A" * (200 * 1024)
    _write_zip(p, [("ppt/slides/slide1.xml", payload)], compress=zipfile.ZIP_DEFLATED)
    with pytest.raises(ValidationError, match="compression ratio"):
        build_file_preview(
            p,
            original_name="ratio_bomb.pptx",
            mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )


def test_ooxml_rejects_malformed_archive_metadata(tmp_path):
    # 1. Empty archive
    empty = tmp_path / "empty.xlsx"
    _write_zip(empty, [])
    with pytest.raises(ValidationError, match="empty"):
        build_file_preview(
            empty,
            original_name="empty.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # 2. Traversal path metadata inside OOXML archive
    trav = tmp_path / "trav.pptx"
    _write_zip(trav, [("../evil.xml", b"<x/>")])
    with pytest.raises(ValidationError, match="unsafe entry metadata"):
        build_file_preview(
            trav,
            original_name="trav.pptx",
            mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )

    # 3. Excessive entry count
    many = tmp_path / "many.docx"
    _write_zip(many, [(f"word/part{i}.xml", b"<x/>") for i in range(MAX_OOXML_ARCHIVE_ENTRIES + 2)])
    with pytest.raises(ValidationError, match="entry count"):
        build_file_preview(
            many,
            original_name="many.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    # 4. Negative file_size / compress_size=0 spoofed metadata
    class _FakeInfo:
        filename = "ppt/slides/slide1.xml"
        file_size = -10
        compress_size = 5

    class _FakeZip:
        def infolist(self):
            return [_FakeInfo()]

    with pytest.raises(ValidationError, match="malformed entry size metadata"):
        _validate_ooxml_archive(_FakeZip(), label="PPTX")

    class _ZeroCompInfo:
        filename = "ppt/slides/slide1.xml"
        file_size = 100 * 1024
        compress_size = 0

    class _FakeZeroZip:
        def infolist(self):
            return [_ZeroCompInfo()]

    with pytest.raises(ValidationError, match="compression ratio"):
        _validate_ooxml_archive(_FakeZeroZip(), label="PPTX")


def test_bounded_read_stops_on_lying_header(tmp_path):
    p = tmp_path / "lying.pptx"
    real_data = b"X" * 2048
    _write_zip(p, [("ppt/slides/slide1.xml", real_data)], compress=zipfile.ZIP_DEFLATED)
    with zipfile.ZipFile(str(p), mode="r") as zf:
        info = zf.getinfo("ppt/slides/slide1.xml")
        info.file_size = 100  # Lie about smaller header size -> CRC/size mismatch rejected cleanly
        with pytest.raises(ValidationError, match="corrupted or mismatched"):
            _read_ooxml_entry_bounded(zf, "ppt/slides/slide1.xml", label="PPTX", max_bytes=1024)

    # Also verify a stream reporting 2048 bytes against a smaller max_bytes limit is rejected
    with zipfile.ZipFile(str(p), mode="r") as zf:
        with pytest.raises(ValidationError, match="maximum allowed preview size"):
            _read_ooxml_entry_bounded(zf, "ppt/slides/slide1.xml", label="PPTX", max_bytes=1024)


def test_valid_docx_pptx_xlsx_near_limits_preview_without_extracting(tmp_path):
    work_dir = tmp_path / "preview_work"
    work_dir.mkdir()

    # Large valid DOCX, PPTX (30 slides), and XLSX (400 rows)
    large_md = "\n\n".join(f"## Heading {i}\n\nParagraph content for section {i}." for i in range(1, 35))
    _, _, _, docx_bytes, _, _ = file_generation_service.render_bytes(
        GeneratedFileSpec(filename="valid.docx", title="Valid DOCX", content=large_md)
    )
    _, _, _, pptx_bytes, _, _ = file_generation_service.render_bytes(
        GeneratedFileSpec(
            filename="valid.pptx",
            title="Valid Deck",
            slides=[{"title": f"Slide {i}", "bullets": [f"Item {i}A", f"Item {i}B"]} for i in range(1, 31)],
        )
    )
    _, _, _, xlsx_bytes, _, _ = file_generation_service.render_bytes(
        GeneratedFileSpec(
            filename="valid.xlsx",
            title="Valid Sheet",
            columns=["ID", "Name", "Amount"],
            rows=[[i, f"Item {i}", i * 10] for i in range(1, 401)],
        )
    )

    f_docx = work_dir / "valid.docx"
    f_pptx = work_dir / "valid.pptx"
    f_xlsx = work_dir / "valid.xlsx"
    f_docx.write_bytes(docx_bytes)
    f_pptx.write_bytes(pptx_bytes)
    f_xlsx.write_bytes(xlsx_bytes)

    before_entries = set(p.name for p in work_dir.iterdir())

    pv_docx = build_file_preview(
        f_docx,
        original_name="valid.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    pv_pptx = build_file_preview(
        f_pptx,
        original_name="valid.pptx",
        mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    pv_xlsx = build_file_preview(
        f_xlsx,
        original_name="valid.xlsx",
        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    after_entries = set(p.name for p in work_dir.iterdir())
    assert before_entries == after_entries, "Preview must never extract entries to disk"
    assert pv_docx["kind"] == "docx" and pv_docx["paragraph_count"] > 30
    assert pv_pptx["kind"] == "pptx" and pv_pptx["slide_count"] == 30
    assert pv_xlsx["kind"] == "xlsx" and pv_xlsx["sheets"][0]["total_rows"] == 400
    assert pv_xlsx["sheets"][0]["truncated"] is True

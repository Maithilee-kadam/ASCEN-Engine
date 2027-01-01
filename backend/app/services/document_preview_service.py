"""Safe, read-only document & archive preview extractor for ASCEN Engine.

Produces structured JSON preview payloads for every supported file format so the
frontend can render safe previews WITHOUT executing HTML/JavaScript, extracting
ZIP archives to disk, or exposing server filesystem paths.

Uses ``defusedxml.ElementTree`` for all OOXML XML parsing (XXE / entity-bomb safe).
"""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as DefusedET
from docx import Document as DocxDocument
from pypdf import PdfReader

from app.core.exceptions import ValidationError

MAX_PREVIEW_CHARS = 50_000
MAX_PREVIEW_CSV_ROWS = 200
MAX_PREVIEW_XLSX_ROWS = 150
MAX_PREVIEW_XLSX_COLS = 30
MAX_PREVIEW_XLSX_SHEETS = 10
MAX_PREVIEW_SLIDES = 40
MAX_PREVIEW_DOCX_BLOCKS = 250
MAX_PREVIEW_ZIP_ENTRIES = 300
MAX_PREVIEW_PDF_TEXT_CHARS = 8_000

# OOXML decompression safety limits (applied before calling defusedxml)
MAX_OOXML_ARCHIVE_ENTRIES = 500
MAX_OOXML_ENTRY_BYTES = 5 * 1024 * 1024          # 5 MB per XML entry
MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES = 25 * 1024 * 1024  # 25 MB aggregate across archive
MAX_OOXML_COMPRESSION_RATIO = 100.0
MIN_RATIO_CHECK_UNCOMPRESSED_BYTES = 64 * 1024   # Ignore tiny XML files with high deflate ratios


def _validate_ooxml_archive(zf: zipfile.ZipFile, *, label: str) -> None:
    """Checks ZIP metadata, entry count, aggregate size, and compression ratios before reading."""
    infos = zf.infolist()
    if len(infos) == 0:
        raise ValidationError(f"The {label} archive is empty.")
    if len(infos) > MAX_OOXML_ARCHIVE_ENTRIES:
        raise ValidationError(
            f"The {label} archive exceeds the maximum allowed entry count ({MAX_OOXML_ARCHIVE_ENTRIES})."
        )
    total_uncompressed = 0
    for info in infos:
        # Reject malformed/negative sizes or suspicious path metadata
        if info.file_size < 0 or info.compress_size < 0:
            raise ValidationError(f"The {label} archive contains malformed entry size metadata.")
        name = (info.filename or "").replace("\\", "/")
        if not name or "\x00" in name or name.startswith("/") or ".." in name.split("/"):
            raise ValidationError(f"The {label} archive contains unsafe entry metadata.")
        if info.file_size > MAX_OOXML_ENTRY_BYTES:
            raise ValidationError(
                f"The {label} archive contains an entry exceeding the per-entry preview size limit."
            )
        total_uncompressed += info.file_size
        if total_uncompressed > MAX_OOXML_TOTAL_UNCOMPRESSED_BYTES:
            raise ValidationError(
                f"The {label} archive exceeds the total uncompressed preview size limit."
            )
        if info.file_size >= MIN_RATIO_CHECK_UNCOMPRESSED_BYTES:
            if info.compress_size == 0:
                raise ValidationError(
                    f"The {label} archive contains a suspicious compression ratio."
                )
            ratio = info.file_size / info.compress_size
            if ratio > MAX_OOXML_COMPRESSION_RATIO:
                raise ValidationError(
                    f"The {label} archive contains an entry with a suspicious compression ratio."
                )


def _read_ooxml_entry_bounded(
    zf: zipfile.ZipFile,
    entry_name: str,
    *,
    label: str,
    max_bytes: int = MAX_OOXML_ENTRY_BYTES,
) -> bytes:
    """Reads a single archive entry with a strict byte ceiling before XML parsing."""
    try:
        info = zf.getinfo(entry_name)
    except KeyError:
        raise ValidationError(f"The {label} archive is missing required entry metadata.")
    if info.file_size < 0 or info.compress_size < 0:
        raise ValidationError(f"The {label} archive contains malformed entry size metadata.")
    if info.file_size > max_bytes:
        raise ValidationError(
            f"The {label} XML entry exceeds the maximum allowed preview size."
        )
    if info.file_size >= MIN_RATIO_CHECK_UNCOMPRESSED_BYTES:
        if info.compress_size == 0 or (info.file_size / info.compress_size) > MAX_OOXML_COMPRESSION_RATIO:
            raise ValidationError(
                f"The {label} archive contains an entry with a suspicious compression ratio."
            )
    # Read at most max_bytes + 1 directly from the stream (defends against lying headers)
    try:
        with zf.open(info, mode="r") as stream:
            data = stream.read(max_bytes + 1)
    except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
        raise ValidationError(
            f"The {label} archive contains a corrupted or mismatched XML entry."
        )
    if len(data) > max_bytes:
        raise ValidationError(
            f"The {label} XML entry expanded beyond the maximum allowed preview size."
        )
    return data

_EXT_LANG_MAP: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".json": "json",
    ".html": "html",
    ".css": "css",
    ".md": "markdown",
    ".txt": "text",
}


def _col_ref_to_index(cell_ref: str) -> int:
    """Converts Excel cell reference like 'AB12' into 0-based column index."""
    letters = []
    for ch in cell_ref:
        if ch.isalpha():
            letters.append(ch.upper())
        else:
            break
    if not letters:
        return 0
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - 64)
    return max(idx - 1, 0)


def _preview_pdf(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    reader = PdfReader(io.BytesIO(raw))
    page_count = len(reader.pages)
    chunks: list[str] = []
    total = 0
    for idx, page in enumerate(reader.pages[:10], start=1):
        txt = (page.extract_text() or "").strip()
        if not txt:
            continue
        remaining = MAX_PREVIEW_PDF_TEXT_CHARS - total
        if remaining <= 0:
            break
        snippet = txt[:remaining]
        chunks.append(f"--- Page {idx} ---\n{snippet}")
        total += len(snippet)
    title = ""
    try:
        if reader.metadata and reader.metadata.title:
            title = str(reader.metadata.title)
    except Exception:
        title = ""
    return {
        "kind": "pdf",
        "page_count": page_count,
        "title": title or path.name,
        "text_excerpt": "\n\n".join(chunks),
        "truncated": page_count > 10 or total >= MAX_PREVIEW_PDF_TEXT_CHARS,
    }


def _preview_docx(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(str(path), mode="r") as zf:
        _validate_ooxml_archive(zf, label="DOCX")
    doc = DocxDocument(str(path))
    blocks: list[dict[str, Any]] = []
    paragraph_count = len(doc.paragraphs)
    table_count = len(doc.tables)
    truncated = False

    # Walk document body XML in order so headings, paragraphs, and tables stay interleaved
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    para_map = {p._p: p for p in doc.paragraphs}
    table_map = {t._tbl: t for t in doc.tables}

    for child in doc.element.body:
        if len(blocks) >= MAX_PREVIEW_DOCX_BLOCKS:
            truncated = True
            break
        if child.tag == f"{w_ns}p":
            p = para_map.get(child)
            if p is None:
                continue
            text = (p.text or "").strip()
            if not text:
                continue
            style_name = (p.style.name or "").lower() if p.style else ""
            if style_name.startswith("heading"):
                level = 1
                for digit in ("1", "2", "3", "4", "5", "6"):
                    if digit in style_name:
                        level = int(digit)
                        break
                blocks.append({"type": "heading", "level": level, "text": text})
            elif "list bullet" in style_name:
                blocks.append({"type": "bullet", "text": text})
            elif "list number" in style_name:
                blocks.append({"type": "number", "text": text})
            else:
                blocks.append({"type": "paragraph", "text": text})
        elif child.tag == f"{w_ns}tbl":
            tbl = table_map.get(child)
            if tbl is None:
                continue
            rows_data: list[list[str]] = []
            for r in tbl.rows[:50]:
                rows_data.append([(c.text or "").strip() for c in r.cells[:20]])
            if rows_data:
                blocks.append({
                    "type": "table",
                    "rows": rows_data,
                    "truncated": len(tbl.rows) > 50,
                })

    return {
        "kind": "docx",
        "paragraph_count": paragraph_count,
        "table_count": table_count,
        "blocks": blocks,
        "truncated": truncated,
    }


def _preview_pptx(path: Path) -> dict[str, Any]:
    slides_out: list[dict[str, Any]] = []
    with zipfile.ZipFile(str(path), mode="r") as zf:
        _validate_ooxml_archive(zf, label="PPTX")
        slide_names = sorted(
            [
                n for n in zf.namelist()
                if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            ],
            key=lambda n: int("".join(ch for ch in Path(n).stem if ch.isdigit()) or "0"),
        )
        total_slides = len(slide_names)
        truncated = total_slides > MAX_PREVIEW_SLIDES

        for idx, sname in enumerate(slide_names[:MAX_PREVIEW_SLIDES], start=1):
            raw_xml = _read_ooxml_entry_bounded(zf, sname, label="PPTX")
            root = DefusedET.fromstring(raw_xml)
            text_groups: list[list[str]] = []
            # Walk each shape (<p:sp>) to keep title separate from body bullets
            for elem in root.iter():
                if elem.tag.endswith("}sp"):
                    paras: list[str] = []
                    for p in elem.iter():
                        if p.tag.endswith("}p"):
                            runs = [
                                (t.text or "")
                                for t in p.iter()
                                if t.tag.endswith("}t") and t.text
                            ]
                            joined = "".join(runs).strip()
                            if joined:
                                paras.append(joined)
                    if paras:
                        text_groups.append(paras)
            title = text_groups[0][0] if text_groups else f"Slide {idx}"
            subtitle = ""
            bullets: list[str] = []
            for g_idx, grp in enumerate(text_groups):
                # Skip footer lines containing only "ASCEN Engine" or "Slide X of Y"
                if all(
                    ln.startswith("ASCEN Engine") or (ln.startswith("Slide ") and " of " in ln)
                    for ln in grp
                ):
                    continue
                if g_idx == 0:
                    if len(grp) > 1:
                        bullets.extend(grp[1:])
                elif len(grp) == 1 and not subtitle and not bullets and len(text_groups) >= 3:
                    subtitle = grp[0]
                else:
                    bullets.extend(grp)
            slides_out.append({
                "number": idx,
                "title": title,
                "subtitle": subtitle,
                "bullets": bullets[:30],
            })

    return {
        "kind": "pptx",
        "slide_count": total_slides,
        "slides": slides_out,
        "truncated": truncated,
    }


def _preview_xlsx(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(str(path), mode="r") as zf:
        _validate_ooxml_archive(zf, label="XLSX")
        names = set(zf.namelist())
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = DefusedET.fromstring(
                _read_ooxml_entry_bounded(zf, "xl/sharedStrings.xml", label="XLSX")
            )
            for si in ss_root:
                if si.tag.endswith("}si"):
                    parts = [
                        (t.text or "")
                        for t in si.iter()
                        if t.tag.endswith("}t") and t.text
                    ]
                    shared_strings.append("".join(parts))

        # Read sheet names from workbook.xml + rels
        sheet_infos: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            wb_root = DefusedET.fromstring(
                _read_ooxml_entry_bounded(zf, "xl/workbook.xml", label="XLSX")
            )
            rels_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rels_root = DefusedET.fromstring(
                    _read_ooxml_entry_bounded(zf, "xl/_rels/workbook.xml.rels", label="XLSX")
                )
                for rel in rels_root:
                    rid = rel.attrib.get("Id")
                    target = rel.attrib.get("Target", "")
                    if rid and target:
                        clean_t = target.lstrip("/")
                        if not clean_t.startswith("xl/"):
                            clean_t = f"xl/{clean_t}"
                        rels_map[rid] = clean_t
            r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            for idx, elem in enumerate(wb_root.iter(), start=1):
                if elem.tag.endswith("}sheet"):
                    sname = elem.attrib.get("name") or f"Sheet{idx}"
                    rid = elem.attrib.get(r_ns, "")
                    target = rels_map.get(rid) or f"xl/worksheets/sheet{len(sheet_infos) + 1}.xml"
                    if target in names:
                        sheet_infos.append((sname, target))

        if not sheet_infos:
            ws_paths = sorted(
                n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
            sheet_infos = [(f"Sheet{i}", wp) for i, wp in enumerate(ws_paths, start=1)]

        sheets_out: list[dict[str, Any]] = []
        for sname, ws_path in sheet_infos[:MAX_PREVIEW_XLSX_SHEETS]:
            ws_root = DefusedET.fromstring(
                _read_ooxml_entry_bounded(zf, ws_path, label="XLSX")
            )
            raw_rows: list[list[str]] = []
            total_rows = 0
            max_col = 0
            for row_el in ws_root.iter():
                if not row_el.tag.endswith("}row"):
                    continue
                total_rows += 1
                if len(raw_rows) >= MAX_PREVIEW_XLSX_ROWS + 1:
                    continue
                cells_dict: dict[int, str] = {}
                next_col = 0
                for c_el in row_el:
                    if not c_el.tag.endswith("}c"):
                        continue
                    ref = c_el.attrib.get("r", "")
                    col_idx = _col_ref_to_index(ref) if ref else next_col
                    next_col = col_idx + 1
                    if col_idx >= MAX_PREVIEW_XLSX_COLS:
                        continue
                    c_type = c_el.attrib.get("t", "")
                    val_text = ""
                    formula_text = ""
                    for child in c_el:
                        if child.tag.endswith("}v") and child.text is not None:
                            if c_type == "s":
                                try:
                                    s_idx = int(child.text)
                                    val_text = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                                except ValueError:
                                    val_text = ""
                            elif c_type == "b":
                                val_text = "TRUE" if child.text == "1" else "FALSE"
                            else:
                                val_text = child.text
                        elif child.tag.endswith("}f") and child.text:
                            formula_text = f"={child.text}"
                        elif child.tag.endswith("}is"):
                            val_text = "".join(
                                (t.text or "") for t in child.iter() if t.tag.endswith("}t") and t.text
                            )
                    cells_dict[col_idx] = val_text if val_text != "" else formula_text
                    max_col = max(max_col, col_idx + 1)
                row_vals = [cells_dict.get(i, "") for i in range(max_col)]
                raw_rows.append(row_vals)

            # Pad rows uniformly
            norm_cols = max_col or 1
            padded = [r + [""] * (norm_cols - len(r)) for r in raw_rows]
            columns = padded[0] if padded else []
            data_rows = padded[1:MAX_PREVIEW_XLSX_ROWS + 1] if len(padded) > 1 else []
            sheets_out.append({
                "name": sname,
                "columns": columns,
                "rows": data_rows,
                "total_rows": max(total_rows - 1, 0) if columns else total_rows,
                "truncated": total_rows > MAX_PREVIEW_XLSX_ROWS + 1 or max_col >= MAX_PREVIEW_XLSX_COLS,
            })

    return {
        "kind": "xlsx",
        "sheet_count": len(sheet_infos),
        "sheet_names": [s[0] for s in sheet_infos],
        "sheets": sheets_out,
        "truncated": len(sheet_infos) > MAX_PREVIEW_XLSX_SHEETS,
    }


def _preview_csv(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    reader = csv.reader(io.StringIO(raw))
    all_rows: list[list[str]] = []
    total_rows = 0
    for row in reader:
        total_rows += 1
        if len(all_rows) < MAX_PREVIEW_CSV_ROWS + 1:
            all_rows.append([str(c) for c in row[:50]])
    columns = all_rows[0] if all_rows else []
    data_rows = all_rows[1:] if len(all_rows) > 1 else []
    return {
        "kind": "csv",
        "columns": columns,
        "rows": data_rows,
        "total_rows": max(total_rows - 1, 0) if columns else total_rows,
        "truncated": total_rows > MAX_PREVIEW_CSV_ROWS + 1,
    }


def _preview_zip(path: Path) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    total_uncompressed = 0
    with zipfile.ZipFile(str(path), mode="r") as zf:
        infos = zf.infolist()
        for info in infos[:MAX_PREVIEW_ZIP_ENTRIES]:
            clean_name = info.filename.replace("\\", "/")
            total_uncompressed += info.file_size
            entries.append({
                "path": clean_name,
                "size_bytes": int(info.file_size),
                "compressed_bytes": int(info.compress_size),
                "ext": Path(clean_name).suffix.lower(),
                "is_dir": info.is_dir(),
            })
        truncated = len(infos) > MAX_PREVIEW_ZIP_ENTRIES
        total_count = len(infos)
    return {
        "kind": "zip",
        "file_count": sum(1 for e in entries if not e["is_dir"]) if not truncated else total_count,
        "total_entries": total_count,
        "uncompressed_bytes": total_uncompressed,
        "entries": entries,
        "truncated": truncated,
    }


def _preview_text(path: Path, ext: str) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    truncated = len(raw) > MAX_PREVIEW_CHARS
    text = raw[:MAX_PREVIEW_CHARS]
    kind = "markdown" if ext == ".md" else ("text" if ext == ".txt" else "code")
    return {
        "kind": kind,
        "language": _EXT_LANG_MAP.get(ext, "text"),
        "text": text,
        "total_chars": len(raw),
        "truncated": truncated,
    }


def build_file_preview(path: Path, *, original_name: str, mime_type: str) -> dict[str, Any]:
    """Builds a safe, structured JSON preview payload for an existing user-owned file."""
    ext = Path(original_name or path.name).suffix.lower()
    if not path.exists() or not path.is_file():
        raise ValidationError("Stored file could not be read for preview.")
    try:
        if ext == ".pdf":
            return _preview_pdf(path)
        if ext == ".docx":
            return _preview_docx(path)
        if ext == ".pptx":
            return _preview_pptx(path)
        if ext == ".xlsx":
            return _preview_xlsx(path)
        if ext == ".csv":
            return _preview_csv(path)
        if ext == ".zip":
            return _preview_zip(path)
        if ext in (".txt", ".md", ".json", ".py", ".js", ".html", ".css", ".yaml", ".yml", ".toml", ".xml", ".sql"):
            return _preview_text(path, ext)
        return {
            "kind": "unsupported",
            "message": f"Inline preview is not available for {ext or mime_type}. Use Download to open this file.",
        }
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"Could not generate preview for {ext or 'file'}: {type(exc).__name__}")

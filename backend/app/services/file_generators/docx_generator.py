"""Word (.docx) generator built on the already-installed ``python-docx`` library."""

from __future__ import annotations

import io
import re
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_INLINE_TOKEN_RE = re.compile(r"(\*\*(.+?)\*\*|__(.+?)__|\*(?!\s)(.+?)(?<!\s)\*|`([^`]+)`)")


def _clean_xml(text: Any) -> str:
    return _ILLEGAL_XML_RE.sub("", str(text if text is not None else ""))


def _set_cell_shading(cell: Any, fill_hex: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    tc_pr.append(shd)


def _set_paragraph_shading(paragraph: Any, fill_hex: str, border_left_hex: str | None = None) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:val="clear" w:color="auto" w:fill="{fill_hex}"/>')
    p_pr.append(shd)
    if border_left_hex:
        p_bdr = parse_xml(
            f'<w:pBdr {nsdecls("w")}>'
            f'<w:left w:val="single" w:sz="18" w:space="8" w:color="{border_left_hex}"/>'
            f'</w:pBdr>'
        )
        p_pr.append(p_bdr)


def _add_bottom_border(paragraph: Any, color_hex: str = "CBD5E1") -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = parse_xml(
        f'<w:pBdr {nsdecls("w")}>'
        f'<w:bottom w:val="single" w:sz="6" w:space="4" w:color="{color_hex}"/>'
        f'</w:pBdr>'
    )
    p_pr.append(p_bdr)


def _append_inline_runs(paragraph: Any, text: str, base_size: float = 10.5) -> None:
    safe_text = _clean_xml(text)
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(safe_text):
        if m.start() > pos:
            r = paragraph.add_run(safe_text[pos : m.start()])
            r.font.size = Pt(base_size)
        bold_txt = m.group(2) or m.group(3)
        italic_txt = m.group(4)
        code_txt = m.group(5)
        if bold_txt is not None:
            r = paragraph.add_run(bold_txt)
            r.bold = True
            r.font.size = Pt(base_size)
        elif italic_txt is not None:
            r = paragraph.add_run(italic_txt)
            r.italic = True
            r.font.size = Pt(base_size)
        elif code_txt is not None:
            r = paragraph.add_run(code_txt)
            r.font.name = "Consolas"
            r.font.size = Pt(max(base_size - 1.0, 8.5))
            r.font.color.rgb = RGBColor(0x43, 0x38, 0xCA)
        pos = m.end()
    if pos < len(safe_text):
        r = paragraph.add_run(safe_text[pos:])
        r.font.size = Pt(base_size)


def _add_table(doc: Document, rows: list[list[str]]) -> None:
    if not rows:
        return
    num_cols = max(len(r) for r in rows)
    if num_cols <= 0:
        return
    table = doc.add_table(rows=len(rows), cols=num_cols)
    table.style = "Table Grid"
    for r_idx, row_vals in enumerate(rows):
        row = table.rows[r_idx]
        for c_idx in range(num_cols):
            val = str(row_vals[c_idx]) if c_idx < len(row_vals) else ""
            cell = row.cells[c_idx]
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after = Pt(2)
            if r_idx == 0:
                _set_cell_shading(cell, "1E2A68")
                run = p.add_run(val)
                run.bold = True
                run.font.size = Pt(9.5)
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            else:
                if r_idx % 2 == 0:
                    _set_cell_shading(cell, "F1F5F9")
                _append_inline_runs(p, val, base_size=9.5)
    # Force subtle horizontal spacing after table
    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_after = Pt(4)


def build_docx_bytes(content: str, *, title: str = "", subtitle: str = "") -> tuple[bytes, dict[str, Any]]:
    """Builds a clean, formatted ``.docx`` file from Markdown or plain text."""
    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.8)
        section.bottom_margin = Inches(0.75)
        section.left_margin = Inches(0.85)
        section.right_margin = Inches(0.85)

    # Configure base Normal style
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor(0x1E, 0x29, 0x3B)

    lines = (content or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    inferred_title = (title or "").strip()

    # If caller didn't pass title, use first # heading if present
    start_idx = 0
    if not inferred_title:
        for idx, raw in enumerate(lines):
            if not raw.strip():
                continue
            hm = re.match(r"^#\s+(.*)$", raw.strip())
            if hm:
                inferred_title = hm.group(1).strip()
                start_idx = idx + 1
            break

    if inferred_title:
        inferred_title = _clean_xml(inferred_title)
        title_p = doc.add_paragraph()
        title_p.paragraph_format.space_after = Pt(4 if subtitle else 10)
        run = title_p.add_run(inferred_title)
        run.bold = True
        run.font.size = Pt(22)
        run.font.color.rgb = RGBColor(0x1E, 0x2A, 0x68)
        _add_bottom_border(title_p, "4F46E5")

    if subtitle:
        sub_p = doc.add_paragraph()
        sub_p.paragraph_format.space_after = Pt(12)
        srun = sub_p.add_run(subtitle.strip())
        srun.italic = True
        srun.font.size = Pt(11.5)
        srun.font.color.rgb = RGBColor(0x47, 0x55, 0x69)

    paragraph_count = 0
    table_count = 0
    i = start_idx

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()

        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            cp = doc.add_paragraph()
            cp.paragraph_format.space_before = Pt(4)
            cp.paragraph_format.space_after = Pt(6)
            cp.paragraph_format.left_indent = Inches(0.15)
            _set_paragraph_shading(cp, "F1F5F9", border_left_hex="6366F1")
            crun = cp.add_run(_clean_xml("\n".join(code_lines)))
            crun.font.name = "Consolas"
            crun.font.size = Pt(9.0)
            crun.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)
            paragraph_count += 1
            continue

        if not stripped:
            i += 1
            continue

        if re.match(r"^([-*_])\1{2,}$", stripped):
            hp = doc.add_paragraph()
            _add_bottom_border(hp, "CBD5E1")
            i += 1
            continue

        hm = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if hm:
            lvl = min(len(hm.group(1)), 4)
            h = doc.add_heading(level=lvl)
            h.paragraph_format.space_before = Pt(10 if lvl <= 2 else 7)
            h.paragraph_format.space_after = Pt(4)
            hrun = h.add_run(_clean_xml(re.sub(r"\*\*|__|`|\*", "", hm.group(2).strip())))
            hrun.font.color.rgb = RGBColor(0x1E, 0x2A, 0x68) if lvl <= 2 else RGBColor(0x33, 0x41, 0x55)
            paragraph_count += 1
            i += 1
            continue

        if "|" in stripped and i + 1 < len(lines) and re.match(r"^\|?\s*:?-{2,}", lines[i + 1].strip()):
            def _split_row(row_str: str) -> list[str]:
                s = row_str.strip().strip("|")
                return [c.strip() for c in s.split("|")]

            rows = [_split_row(stripped)]
            i += 2
            while i < len(lines) and "|" in lines[i].strip() and lines[i].strip():
                rows.append(_split_row(lines[i]))
                i += 1
            _add_table(doc, rows)
            table_count += 1
            continue

        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            qp = doc.add_paragraph()
            qp.paragraph_format.left_indent = Inches(0.25)
            qp.paragraph_format.space_before = Pt(4)
            qp.paragraph_format.space_after = Pt(6)
            _set_paragraph_shading(qp, "F8FAFC", border_left_hex="818CF8")
            _append_inline_runs(qp, " ".join(q_lines), base_size=10.0)
            paragraph_count += 1
            continue

        bm = re.match(r"^[-*+]\s+(.*)$", stripped)
        if bm:
            bp = doc.add_paragraph(style="List Bullet")
            bp.paragraph_format.space_after = Pt(2)
            _append_inline_runs(bp, bm.group(1).strip())
            paragraph_count += 1
            i += 1
            continue

        nm = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if nm:
            np = doc.add_paragraph(style="List Number")
            np.paragraph_format.space_after = Pt(2)
            _append_inline_runs(np, nm.group(1).strip())
            paragraph_count += 1
            i += 1
            continue

        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(6)
        _append_inline_runs(p, stripped)
        paragraph_count += 1
        i += 1

    # Add subtle footer with page field
    footer = doc.sections[0].footer
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    frun = fp.add_run("Generated by ASCEN Engine  |  Page ")
    frun.font.size = Pt(8.5)
    frun.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), "PAGE")
    fp._p.append(fld)

    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    return data, {
        "title": inferred_title or "Document",
        "paragraph_count": paragraph_count,
        "table_count": table_count,
    }

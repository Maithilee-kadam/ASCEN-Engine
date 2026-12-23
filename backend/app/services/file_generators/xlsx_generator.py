"""Pure-Python, zero-dependency OOXML Excel (.xlsx) generator.

Creates valid SpreadsheetML archives readable by Microsoft Excel, LibreOffice
Calc, Google Sheets, and ``openpyxl``. Supports:
- Multiple worksheets
- Shared string table with XML-safe escaping (strips illegal XML control chars)
- Proper numeric, boolean, string, and formula cell types
- Bold dark-indigo styled header row, thin cell borders, alternating striping
- Auto-calculated column widths, frozen header row, and AutoFilter
"""

from __future__ import annotations

import io
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SHEET_NAME_INVALID_RE = re.compile(r"[:\\/?*\[\]]")

# Dangerous formula functions that should never be emitted (DDE/external execution)
_UNSAFE_FORMULA_RE = re.compile(r"(WEBSERVICE|HYPERLINK|CALL|EXEC|SYSTEM|DDE|RTD|CMD|SHELL)\s*\(", re.IGNORECASE)


def _clean_xml_text(value: Any) -> str:
    text = str(value if value is not None else "")
    return _ILLEGAL_XML_RE.sub("", text)


def _xml_attr(value: Any) -> str:
    return xml_escape(_clean_xml_text(value), {'"': "&quot;", "'": "&apos;"})


def _col_letter(col_index: int) -> str:
    """Converts 1-indexed column number to Excel column letters (1 -> A, 27 -> AA)."""
    out = []
    n = col_index
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _sanitize_sheet_name(name: str, fallback: str, used: set[str]) -> str:
    cleaned = _SHEET_NAME_INVALID_RE.sub("_", _clean_xml_text(name or fallback)).strip()
    cleaned = cleaned.strip("'")[:31] or fallback
    candidate = cleaned
    counter = 2
    while candidate.lower() in used:
        suffix = f"_{counter}"
        candidate = f"{cleaned[: 31 - len(suffix)]}{suffix}"
        counter += 1
    used.add(candidate.lower())
    return candidate


def _styles_xml() -> str:
    # style 0: default body
    # style 1: header (bold white text on indigo fill, centered/left, thin border)
    # style 2: body normal with thin border
    # style 3: body striped with thin border
    # style 4: bold summary/formula row with soft tint
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="3">
    <font><sz val="10"/><color rgb="FF1E293B"/><name val="Calibri"/></font>
    <font><b/><sz val="10.5"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
    <font><b/><sz val="10"/><color rgb="FF1E2A68"/><name val="Calibri"/></font>
  </fonts>
  <fills count="5">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E2A68"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE0E7FF"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFCBD5E1"/></left>
      <right style="thin"><color rgb="FFCBD5E1"/></right>
      <top style="thin"><color rgb="FFCBD5E1"/></top>
      <bottom style="thin"><color rgb="FFCBD5E1"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="5">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center" wrapText="1"/>
    </xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="2" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment vertical="center"/>
    </xf>
  </cellXfs>
  <cellStyles count="1">
    <cellStyle name="Normal" xfId="0" builtinId="0"/>
  </cellStyles>
</styleSheet>"""


class _SharedStrings:
    def __init__(self) -> None:
        self._items: list[str] = []
        self._index: dict[str, int] = {}

    def intern(self, text: str) -> int:
        cleaned = _clean_xml_text(text)
        existing = self._index.get(cleaned)
        if existing is not None:
            return existing
        idx = len(self._items)
        self._items.append(cleaned)
        self._index[cleaned] = idx
        return idx

    def to_xml(self) -> str:
        parts = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'count="{len(self._items)}" uniqueCount="{len(self._items)}">',
        ]
        for s in self._items:
            preserve = ' xml:space="preserve"' if (s.startswith(" ") or s.endswith(" ") or "\n" in s) else ""
            parts.append(f"<si><t{preserve}>{xml_escape(s)}</t></si>")
        parts.append("</sst>")
        return "".join(parts)


def _normalize_sheets(
    sheets: list[dict[str, Any]] | None,
    columns: list[str] | None,
    rows: list[list[Any]] | None,
) -> list[dict[str, Any]]:
    if sheets:
        normalized: list[dict[str, Any]] = []
        for idx, s in enumerate(sheets, start=1):
            if not isinstance(s, dict):
                continue
            normalized.append(
                {
                    "name": str(s.get("name") or f"Sheet{idx}"),
                    "columns": list(s.get("columns") or s.get("headers") or []),
                    "rows": list(s.get("rows") or s.get("data") or []),
                }
            )
        if normalized:
            return normalized
    return [{"name": "Sheet1", "columns": list(columns or []), "rows": list(rows or [])}]


def _build_worksheet_xml(
    columns: list[str],
    rows: list[list[Any]],
    shared: _SharedStrings,
) -> tuple[str, int]:
    all_rows: list[tuple[bool, list[Any]]] = []
    if columns:
        all_rows.append((True, list(columns)))
    for r in rows:
        if isinstance(r, dict) and columns:
            all_rows.append((False, [r.get(c, "") for c in columns]))
        elif isinstance(r, (list, tuple)):
            all_rows.append((False, list(r)))
        else:
            all_rows.append((False, [r]))

    num_cols = max((len(vals) for _, vals in all_rows), default=1)
    num_cols = max(num_cols, 1)
    col_widths = [12.0] * num_cols

    row_xml_parts: list[str] = []
    has_header = bool(columns)

    for r_num, (is_header, vals) in enumerate(all_rows, start=1):
        row_h = ' ht="24" customHeight="1"' if is_header else ' ht="19" customHeight="1"'
        cells_xml: list[str] = []
        for c_idx, raw_val in enumerate(vals, start=1):
            ref = f"{_col_letter(c_idx)}{r_num}"
            is_formula_dict = isinstance(raw_val, dict) and "formula" in raw_val
            if is_formula_dict:
                formula = _clean_xml_text(raw_val["formula"]).lstrip("=").strip()
                style_idx = 4
                if formula and not _UNSAFE_FORMULA_RE.search(formula):
                    cells_xml.append(f'<c r="{ref}" s="{style_idx}"><f>{xml_escape(formula)}</f></c>')
                else:
                    s_id = shared.intern(f"={formula}")
                    cells_xml.append(f'<c r="{ref}" t="s" s="{style_idx}"><v>{s_id}</v></c>')
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], 14.0)
                continue

            if is_header:
                style_idx = 1
                txt = _clean_xml_text(raw_val)
                s_id = shared.intern(txt)
                cells_xml.append(f'<c r="{ref}" t="s" s="{style_idx}"><v>{s_id}</v></c>')
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], min(48.0, len(txt) + 5.0))
                continue

            style_idx = 3 if (r_num % 2 == 1) else 2
            if raw_val is None or raw_val == "":
                cells_xml.append(f'<c r="{ref}" s="{style_idx}"/>')
            elif isinstance(raw_val, bool):
                cells_xml.append(f'<c r="{ref}" t="b" s="{style_idx}"><v>{1 if raw_val else 0}</v></c>')
            elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                val_str = str(raw_val)
                if val_str.lower() in ("nan", "inf", "-inf"):
                    s_id = shared.intern(val_str)
                    cells_xml.append(f'<c r="{ref}" t="s" s="{style_idx}"><v>{s_id}</v></c>')
                else:
                    cells_xml.append(f'<c r="{ref}" s="{style_idx}"><v>{val_str}</v></c>')
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], min(48.0, len(val_str) + 4.0))
            else:
                txt = _clean_xml_text(raw_val)
                # Explicit safe formula support ONLY when prefixed with '=' and safe function
                if (
                    txt.startswith("=")
                    and len(txt) > 1
                    and not _UNSAFE_FORMULA_RE.search(txt)
                    and re.match(r"^=[A-Za-z0-9_(),:\s+\-*/.\"'$<>!=&]+$", txt)
                ):
                    cells_xml.append(f'<c r="{ref}" s="4"><f>{xml_escape(txt[1:])}</f></c>')
                else:
                    # Guard against spreadsheet formula injection for untrusted text starting with +, -, @
                    s_id = shared.intern(txt)
                    cells_xml.append(f'<c r="{ref}" t="s" s="{style_idx}"><v>{s_id}</v></c>')
                col_widths[c_idx - 1] = max(col_widths[c_idx - 1], min(48.0, len(txt) + 4.0))

        row_xml_parts.append(f'<row r="{r_num}"{row_h}>{"".join(cells_xml)}</row>')

    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w:.1f}" customWidth="1"/>'
        for i, w in enumerate(col_widths, start=1)
    )
    last_ref = f"{_col_letter(num_cols)}{max(len(all_rows), 1)}"
    sheet_views = (
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        if has_header and len(all_rows) > 1
        else '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'
    )
    auto_filter = (
        f'<autoFilter ref="A1:{last_ref}"/>'
        if has_header and len(all_rows) > 1
        else ""
    )

    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<dimension ref="A1:{last_ref}"/>'
        f"{sheet_views}"
        '<sheetFormatPr defaultRowHeight="18"/>'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        f"{auto_filter}"
        "</worksheet>"
    )
    return xml, len(rows)


def build_xlsx_bytes(
    *,
    sheets: list[dict[str, Any]] | None = None,
    columns: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    title: str = "Workbook",
) -> tuple[bytes, dict[str, Any]]:
    """Generates a valid OOXML ``.xlsx`` workbook in memory."""
    norm_sheets = _normalize_sheets(sheets, columns, rows)
    shared = _SharedStrings()
    used_names: set[str] = set()

    sheet_entries: list[tuple[str, str]] = []
    total_rows = 0
    for idx, spec in enumerate(norm_sheets, start=1):
        sname = _sanitize_sheet_name(spec["name"], f"Sheet{idx}", used_names)
        ws_xml, row_count = _build_worksheet_xml(spec["columns"], spec["rows"], shared)
        sheet_entries.append((sname, ws_xml))
        total_rows += row_count

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    for i in range(1, len(sheet_entries) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )

    wb_sheets = "".join(
        f'<sheet name="{_xml_attr(sname)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (sname, _) in enumerate(sheet_entries, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets>"
        "</workbook>"
    )

    wb_rels_items = [
        f'<Relationship Id="rId{i}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheet_entries) + 1)
    ]
    styles_rid = len(sheet_entries) + 1
    ss_rid = len(sheet_entries) + 2
    wb_rels_items.append(
        f'<Relationship Id="rId{styles_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    wb_rels_items.append(
        f'<Relationship Id="rId{ss_rid}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
        'Target="sharedStrings.xml"/>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels_items)
        + "</Relationships>"
    )

    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{xml_escape(_clean_xml_text(title or 'Workbook'))}</dc:title>"
        "<dc:creator>ASCEN Engine</dc:creator>"
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>ASCEN Engine</Application>"
        "</Properties>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types).encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("docProps/core.xml", core_xml.encode("utf-8"))
        zf.writestr("docProps/app.xml", app_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels.encode("utf-8"))
        zf.writestr("xl/styles.xml", _styles_xml().encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", shared.to_xml().encode("utf-8"))
        for i, (_, ws_xml) in enumerate(sheet_entries, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", ws_xml.encode("utf-8"))

    return buf.getvalue(), {
        "sheet_count": len(sheet_entries),
        "sheet_names": [s[0] for s in sheet_entries],
        "row_count": total_rows,
    }

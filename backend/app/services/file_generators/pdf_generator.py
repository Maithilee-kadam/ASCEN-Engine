"""Pure-Python, zero-dependency PDF 1.4 generator.

Produces valid, compressed (FlateDecode), multi-page PDF documents readable by
standard PDF viewers and verifiable via ``pypdf.PdfReader``. Supports:
- Title banner, subtitle, and running header/footer (Page X of Y)
- Markdown headings (#, ##, ###)
- Paragraphs with word wrapping and inline bold/code normalization
- Bullet and numbered lists
- Fenced code blocks in shaded Courier monospace boxes
- Markdown tables with shaded header rows and cell borders
- Horizontal dividers and blockquotes
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass
from typing import Any

# US Letter dimensions in points (72 pt/in)
PAGE_WIDTH = 612.0
PAGE_HEIGHT = 792.0
MARGIN_LEFT = 52.0
MARGIN_RIGHT = 52.0
MARGIN_TOP = 58.0
MARGIN_BOTTOM = 54.0
CONTENT_WIDTH = PAGE_WIDTH - MARGIN_LEFT - MARGIN_RIGHT

# Approximate average character width factor for standard Type1 fonts (Helvetica/Courier)
_CHAR_WIDTH_HELVETICA = 0.505
_CHAR_WIDTH_HELVETICA_BOLD = 0.545
_CHAR_WIDTH_HELVETICA_OBLIQUE = 0.505
_CHAR_WIDTH_COURIER = 0.600

_INLINE_RUN_RE = re.compile(
    r"(\[([^\]]+)\]\(([^)]+)\)|\*\*(.+?)\*\*|__(.+?)__|\*(?!\s)(.+?)(?<!\s)\*|`([^`]+)`)"
)

# Map common Unicode punctuation/symbols to PDF WinAnsiEncoding / ASCII equivalents
_UNICODE_REPLACEMENTS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u2013": "-",
        "\u2014": "--",
        "\u2015": "--",
        "\u2026": "...",
        "\u2022": "-",
        "\u25cf": "-",
        "\u25aa": "-",
        "\u2192": "->",
        "\u2190": "<-",
        "\u2194": "<->",
        "\u2264": "<=",
        "\u2265": ">=",
        "\u2260": "!=",
        "\u00d7": "x",
        "\u00f7": "/",
        "\u00a0": " ",
        "\u200b": "",
        "\ufeff": "",
        "\t": "    ",
    }
)


def _normalize_pdf_text(text: str) -> str:
    cleaned = (text or "").translate(_UNICODE_REPLACEMENTS)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    # Encode as cp1252 (matches WinAnsiEncoding for standard Type1 fonts), replacing unsupported glyphs
    return cleaned.encode("cp1252", errors="replace").decode("cp1252")


def _pdf_escape(text: str) -> str:
    raw = _normalize_pdf_text(text).encode("cp1252", errors="replace")
    out = bytearray()
    for b in raw:
        if b in (ord("\\"), ord("("), ord(")")):
            out.append(ord("\\"))
            out.append(b)
        elif b < 32:
            out.append(32)
        elif b >= 127:
            out.extend(f"\\{b:03o}".encode("ascii"))
        else:
            out.append(b)
    return out.decode("ascii")


def _strip_inline_md(text: str) -> str:
    s = text or ""
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"__(.+?)__", r"\1", s)
    s = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return s.strip()


def _estimate_width(text: str, font_size: float, font_key: str = "F1") -> float:
    factor = _CHAR_WIDTH_HELVETICA
    if font_key in ("F2", "F5"):
        factor = _CHAR_WIDTH_HELVETICA_BOLD
    elif font_key == "F3":
        factor = _CHAR_WIDTH_COURIER
    elif font_key == "F4":
        factor = _CHAR_WIDTH_HELVETICA_OBLIQUE
    return len(text) * font_size * factor


def _parse_inline_runs(text: str, base_font: str = "F1") -> list[tuple[str, str]]:
    """Parses inline Markdown (**bold**, *italic*, `code`, [label](url)) into (segment, font_key) runs."""
    raw = text or ""
    runs: list[tuple[str, str]] = []
    pos = 0
    for m in _INLINE_RUN_RE.finditer(raw):
        if m.start() > pos:
            runs.append((raw[pos : m.start()], base_font))
        link_label, link_url = m.group(2), m.group(3)
        bold_txt = m.group(4) or m.group(5)
        italic_txt = m.group(6)
        code_txt = m.group(7)
        if link_label is not None and link_url is not None:
            runs.append((f"{link_label} ({link_url})", base_font))
        elif bold_txt is not None:
            runs.append((bold_txt, "F2"))
        elif italic_txt is not None:
            runs.append((italic_txt, "F4"))
        elif code_txt is not None:
            runs.append((code_txt, "F3"))
        pos = m.end()
    if pos < len(raw):
        runs.append((raw[pos:], base_font))
    return runs or [("", base_font)]


def _wrap_styled_runs(
    text: str,
    max_width: float,
    font_size: float,
    base_font: str = "F1",
) -> list[list[tuple[str, str]]]:
    """Wraps inline styled runs cleanly across lines while preserving bold/italic/code fonts."""
    raw_runs = _parse_inline_runs(text, base_font=base_font)
    # Break runs into (token, font_key, is_space) pieces so spaces don't lead wrapped lines
    tokens: list[tuple[str, str, bool]] = []
    for seg, fkey in raw_runs:
        norm = _normalize_pdf_text(seg)
        parts = re.split(r"(\s+)", norm)
        for p in parts:
            if not p:
                continue
            tokens.append((p, fkey, p.isspace()))

    lines: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    cur_w = 0.0

    def _flush() -> None:
        nonlocal current, cur_w
        while current and current[-1][0].isspace():
            current.pop()
        if current:
            lines.append(current)
        current = []
        cur_w = 0.0

    for tok, fkey, is_sp in tokens:
        if is_sp and not current:
            continue
        tok_size = font_size - 0.8 if fkey == "F3" and font_size >= 9.0 else font_size
        tw = _estimate_width(" " if is_sp else tok, tok_size, fkey)
        if not is_sp and cur_w + tw > max_width and current:
            _flush()
        if not is_sp and tw > max_width:
            max_chars = max(8, int(max_width / max(tok_size * _CHAR_WIDTH_COURIER, 1.0)))
            rem = tok
            while len(rem) > max_chars:
                current.append((rem[:max_chars], fkey))
                _flush()
                rem = rem[max_chars:]
            if rem:
                current.append((rem, fkey))
                cur_w = _estimate_width(rem, tok_size, fkey)
        else:
            val = " " if is_sp else tok
            current.append((val, fkey))
            cur_w += tw

    _flush()
    return lines or [[("", base_font)]]


def _wrap_text(text: str, max_width: float, font_size: float, font_key: str = "F1") -> list[str]:
    cleaned = _normalize_pdf_text(text)
    if not cleaned:
        return [""]
    words = cleaned.split(" ")
    lines: list[str] = []
    current = ""
    max_chars_hard = max(8, int(max_width / max(font_size * (_CHAR_WIDTH_COURIER if font_key == "F3" else _CHAR_WIDTH_HELVETICA), 1.0)))

    for word in words:
        candidate = word if not current else f"{current} {word}"
        if _estimate_width(candidate, font_size, font_key) <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            if _estimate_width(word, font_size, font_key) > max_width:
                # Hard-break very long tokens (URLs, identifiers)
                remaining = word
                while len(remaining) > max_chars_hard:
                    lines.append(remaining[:max_chars_hard])
                    remaining = remaining[max_chars_hard:]
                current = remaining
            else:
                current = word
    if current:
        lines.append(current)
    return lines or [""]


@dataclass
class _PdfBlock:
    kind: str  # h1 | h2 | h3 | h4 | p | bullet | number | code | table | quote | hr
    text: str = ""
    items: list[Any] | None = None
    index: int = 0
    level: int = 0


def _parse_markdown_blocks(content: str) -> list[_PdfBlock]:
    blocks: list[_PdfBlock] = []
    lines = (content or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    i = 0
    num_counter = 0

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()

        # Fenced code block
        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            blocks.append(_PdfBlock(kind="code", text="\n".join(code_lines)))
            num_counter = 0
            continue

        # Blank line
        if not stripped:
            num_counter = 0
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^([-*_])\1{2,}$", stripped):
            blocks.append(_PdfBlock(kind="hr"))
            num_counter = 0
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if hm:
            lvl = min(len(hm.group(1)), 4)
            blocks.append(_PdfBlock(kind=f"h{lvl}", text=_strip_inline_md(hm.group(2))))
            num_counter = 0
            i += 1
            continue

        # Markdown table
        if "|" in stripped and i + 1 < len(lines) and re.match(r"^\|?\s*:?-{2,}", lines[i + 1].strip()):
            def _split_row(row_str: str) -> list[str]:
                s = row_str.strip()
                if s.startswith("|"):
                    s = s[1:]
                if s.endswith("|"):
                    s = s[:-1]
                return [_strip_inline_md(c.strip()) for c in s.split("|")]

            table_rows: list[list[str]] = [_split_row(stripped)]
            i += 2  # skip separator row
            while i < len(lines) and "|" in lines[i].strip() and lines[i].strip():
                table_rows.append(_split_row(lines[i]))
                i += 1
            blocks.append(_PdfBlock(kind="table", items=table_rows))
            num_counter = 0
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(_strip_inline_md(lines[i].strip().lstrip(">").strip()))
                i += 1
            blocks.append(_PdfBlock(kind="quote", text=" ".join(q_lines)))
            num_counter = 0
            continue

        # Bullet list item (supports nested indentation)
        bm = re.match(r"^(\s*)[-*+]\s+(.*)$", raw)
        if bm:
            indent_lvl = min(len(bm.group(1).replace("\t", "    ")) // 2, 3)
            blocks.append(_PdfBlock(kind="bullet", text=bm.group(2).strip(), level=indent_lvl))
            num_counter = 0
            i += 1
            continue

        # Numbered list item
        nm = re.match(r"^(\s*)(\d+)[.)]\s+(.*)$", raw)
        if nm:
            indent_lvl = min(len(nm.group(1).replace("\t", "    ")) // 2, 3)
            num_counter += 1
            blocks.append(_PdfBlock(kind="number", text=nm.group(3).strip(), index=num_counter, level=indent_lvl))
            i += 1
            continue

        # Paragraph (collect consecutive plain lines while keeping inline markdown formatting)
        para_lines: list[str] = [stripped]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if (
                not nxt
                or nxt.startswith(("#", "```", ">", "- ", "* ", "+ "))
                or re.match(r"^\d+[.)]\s+", nxt)
                or re.match(r"^([-*_])\1{2,}$", nxt)
                or ("|" in nxt and i + 1 < len(lines) and re.match(r"^\|?\s*:?-{2,}", lines[i + 1].strip()))
            ):
                break
            para_lines.append(nxt)
            i += 1
        blocks.append(_PdfBlock(kind="p", text=" ".join(para_lines)))

    return blocks


class _PdfLayoutEngine:
    def __init__(self, title: str, subtitle: str = "") -> None:
        self.title = title.strip()
        self.subtitle = subtitle.strip()
        self.pages: list[list[str]] = []
        self.commands: list[str] = []
        self.y = PAGE_HEIGHT - MARGIN_TOP
        self._new_page()

    def _new_page(self) -> None:
        if self.commands:
            self.pages.append(self.commands)
        self.commands = []
        self.y = PAGE_HEIGHT - MARGIN_TOP

    def _ensure_space(self, needed: float) -> None:
        if self.y - needed < MARGIN_BOTTOM:
            self._new_page()

    def _draw_text(
        self,
        text: str,
        x: float,
        y: float,
        font_key: str = "F1",
        size: float = 10.5,
        color: tuple[float, float, float] = (0.11, 0.14, 0.20),
    ) -> None:
        r, g, b = color
        esc = _pdf_escape(text)
        self.commands.append(
            f"BT /{font_key} {size:.2f} Tf {r:.3f} {g:.3f} {b:.3f} rg "
            f"1 0 0 1 {x:.2f} {y:.2f} Tm ({esc}) Tj ET"
        )

    def _draw_styled_line(
        self,
        runs: list[tuple[str, str]],
        x: float,
        y: float,
        size: float = 10.2,
        color: tuple[float, float, float] = (0.11, 0.14, 0.20),
    ) -> None:
        # Merge adjacent runs that share the same font_key so PDF text extraction keeps exact single spacing
        merged: list[tuple[str, str]] = []
        for seg, fkey in runs:
            if not seg:
                continue
            if merged and merged[-1][1] == fkey:
                merged[-1] = (merged[-1][0] + seg, fkey)
            else:
                merged.append((seg, fkey))

        cur_x = x
        for seg, fkey in merged:
            seg_size = size - 0.8 if fkey == "F3" and size >= 9.0 else size
            seg_color = (0.26, 0.22, 0.72) if fkey == "F3" else color
            self._draw_text(seg, cur_x, y, font_key=fkey, size=seg_size, color=seg_color)
            cur_x += _estimate_width(seg, seg_size, fkey)

    def _draw_rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        fill: tuple[float, float, float] | None = None,
        stroke: tuple[float, float, float] | None = None,
        line_width: float = 0.6,
    ) -> None:
        parts: list[str] = ["q"]
        if fill is not None:
            parts.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg")
        if stroke is not None:
            parts.append(f"{stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG {line_width:.2f} w")
        parts.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re")
        if fill is not None and stroke is not None:
            parts.append("B")
        elif fill is not None:
            parts.append("f")
        else:
            parts.append("S")
        parts.append("Q")
        self.commands.append(" ".join(parts))

    def _draw_line(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        color: tuple[float, float, float] = (0.82, 0.85, 0.90),
        width: float = 0.75,
    ) -> None:
        self.commands.append(
            f"q {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.2f} w "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q"
        )

    def render_title_banner(self) -> None:
        if not self.title:
            return
        title_lines = _wrap_text(self.title, CONTENT_WIDTH - 24, 20.0, "F2")
        sub_lines = _wrap_text(self.subtitle, CONTENT_WIDTH - 24, 11.0, "F1") if self.subtitle else []
        banner_h = 24.0 + len(title_lines) * 26.0 + (len(sub_lines) * 16.0 + 6.0 if sub_lines else 0.0)
        self._ensure_space(banner_h + 18.0)
        banner_y = self.y - banner_h
        # Soft deep indigo header banner with accent strip
        self._draw_rect(MARGIN_LEFT, banner_y, CONTENT_WIDTH, banner_h, fill=(0.12, 0.16, 0.36))
        self._draw_rect(MARGIN_LEFT, banner_y, 6.0, banner_h, fill=(0.35, 0.50, 0.98))
        ty = self.y - 26.0
        for line in title_lines:
            self._draw_text(line, MARGIN_LEFT + 18.0, ty, font_key="F2", size=20.0, color=(1.0, 1.0, 1.0))
            ty -= 26.0
        if sub_lines:
            ty -= 2.0
            for line in sub_lines:
                self._draw_text(line, MARGIN_LEFT + 18.0, ty, font_key="F1", size=11.0, color=(0.82, 0.87, 0.98))
                ty -= 16.0
        self.y = banner_y - 20.0

    def render_block(self, block: _PdfBlock) -> None:
        if block.kind == "hr":
            self._ensure_space(16.0)
            self._draw_line(MARGIN_LEFT, self.y - 6.0, MARGIN_LEFT + CONTENT_WIDTH, self.y - 6.0)
            self.y -= 16.0
            return

        if block.kind in ("h1", "h2", "h3", "h4"):
            cfg = {
                "h1": (16.0, 22.0, 14.0, 6.0, True),
                "h2": (13.0, 18.0, 12.0, 4.0, True),
                "h3": (11.2, 15.5, 9.0, 3.0, False),
                "h4": (10.3, 14.2, 7.0, 2.0, False),
            }[block.kind]
            size, lead, space_before, space_after, rule = cfg
            lines = _wrap_text(block.text, CONTENT_WIDTH, size, "F2")
            self._ensure_space(space_before + len(lines) * lead + 18.0)
            self.y -= space_before
            color = (0.12, 0.17, 0.38) if block.kind in ("h1", "h2") else (0.22, 0.28, 0.42)
            for line in lines:
                self._draw_text(line, MARGIN_LEFT, self.y - size, font_key="F2", size=size, color=color)
                self.y -= lead
            if rule:
                self._draw_line(
                    MARGIN_LEFT,
                    self.y + 2.0,
                    MARGIN_LEFT + CONTENT_WIDTH,
                    self.y + 2.0,
                    color=(0.76, 0.81, 0.95) if block.kind == "h1" else (0.87, 0.89, 0.93),
                    width=1.0 if block.kind == "h1" else 0.6,
                )
            self.y -= space_after
            return

        if block.kind == "p":
            size, lead = 10.2, 14.8
            styled_lines = _wrap_styled_runs(block.text, CONTENT_WIDTH, size, base_font="F1")
            for runs in styled_lines:
                self._ensure_space(lead)
                self._draw_styled_line(runs, MARGIN_LEFT, self.y - size, size=size)
                self.y -= lead
            self.y -= 6.0
            return

        if block.kind in ("bullet", "number"):
            size, lead = 10.0, 14.4
            nested_offset = float(block.level) * 14.0
            marker = "-" if block.kind == "bullet" else f"{block.index}."
            if block.kind == "bullet" and block.level > 0:
                marker = "o" if block.level == 1 else "-"
            indent = 16.0 + nested_offset
            styled_lines = _wrap_styled_runs(block.text, CONTENT_WIDTH - indent, size, base_font="F1")
            self._ensure_space(lead)
            for idx, runs in enumerate(styled_lines):
                if idx > 0:
                    self._ensure_space(lead)
                if idx == 0:
                    self._draw_text(
                        marker,
                        MARGIN_LEFT + 3.0 + nested_offset,
                        self.y - size,
                        font_key="F2",
                        size=size,
                        color=(0.24, 0.38, 0.85),
                    )
                self._draw_styled_line(runs, MARGIN_LEFT + indent, self.y - size, size=size)
                self.y -= lead
            self.y -= 2.5
            return

        if block.kind == "quote":
            size, lead = 9.8, 14.2
            lines = _wrap_text(block.text, CONTENT_WIDTH - 20.0, size, "F1")
            box_h = len(lines) * lead + 12.0
            self._ensure_space(box_h + 6.0)
            self._draw_rect(
                MARGIN_LEFT,
                self.y - box_h,
                CONTENT_WIDTH,
                box_h,
                fill=(0.95, 0.96, 0.99),
            )
            self._draw_rect(MARGIN_LEFT, self.y - box_h, 3.5, box_h, fill=(0.39, 0.42, 0.90))
            qy = self.y - 6.0
            for line in lines:
                self._draw_text(line, MARGIN_LEFT + 12.0, qy - size, font_key="F1", size=size, color=(0.22, 0.27, 0.36))
                qy -= lead
            self.y -= box_h + 8.0
            return

        if block.kind == "code":
            size, lead = 8.4, 11.8
            raw_lines = (block.text or "").split("\n")
            wrapped: list[str] = []
            max_chars = max(20, int((CONTENT_WIDTH - 20.0) / (size * _CHAR_WIDTH_COURIER)))
            for rl in raw_lines:
                norm = _normalize_pdf_text(rl)
                if len(norm) <= max_chars:
                    wrapped.append(norm)
                else:
                    while len(norm) > max_chars:
                        wrapped.append(norm[:max_chars])
                        norm = norm[max_chars:]
                    if norm:
                        wrapped.append(norm)
            if not wrapped:
                return
            # Paginate long code blocks safely
            idx = 0
            while idx < len(wrapped):
                available = self.y - MARGIN_BOTTOM - 20.0
                max_fit = max(1, int(available / lead))
                if max_fit < 2 and self.y < PAGE_HEIGHT - MARGIN_TOP - 10.0:
                    self._new_page()
                    available = self.y - MARGIN_BOTTOM - 20.0
                    max_fit = max(1, int(available / lead))
                chunk = wrapped[idx : idx + max_fit]
                idx += len(chunk)
                box_h = len(chunk) * lead + 12.0
                self._draw_rect(
                    MARGIN_LEFT,
                    self.y - box_h,
                    CONTENT_WIDTH,
                    box_h,
                    fill=(0.94, 0.95, 0.97),
                    stroke=(0.82, 0.85, 0.90),
                    line_width=0.5,
                )
                cy = self.y - 6.0
                for cline in chunk:
                    self._draw_text(cline, MARGIN_LEFT + 10.0, cy - size, font_key="F3", size=size, color=(0.12, 0.16, 0.24))
                    cy -= lead
                self.y -= box_h + 8.0
            return

        if block.kind == "table" and block.items:
            rows: list[list[str]] = block.items
            num_cols = max(len(r) for r in rows)
            if num_cols <= 0:
                return
            col_w = CONTENT_WIDTH / num_cols
            size, lead = 8.6, 11.8
            pad_x, pad_y = 5.0, 4.5
            header_row = rows[0] + [""] * (num_cols - len(rows[0]))

            def _draw_table_row(row_vals: list[str], is_header: bool, is_even: bool) -> None:
                font_key = "F2" if is_header else "F1"
                wrapped_cells = [
                    _wrap_text(str(cell), max(12.0, col_w - 2 * pad_x), size, font_key)
                    for cell in row_vals
                ]
                max_lines = max(len(c) for c in wrapped_cells)
                row_h = max_lines * lead + 2 * pad_y
                ry = self.y - row_h
                bg = (
                    (0.14, 0.20, 0.42)
                    if is_header
                    else ((0.96, 0.97, 0.99) if is_even else (1.0, 1.0, 1.0))
                )
                fg = (1.0, 1.0, 1.0) if is_header else (0.14, 0.18, 0.25)
                for c_idx in range(num_cols):
                    cx = MARGIN_LEFT + c_idx * col_w
                    self._draw_rect(cx, ry, col_w, row_h, fill=bg, stroke=(0.80, 0.83, 0.89), line_width=0.5)
                    ty = self.y - pad_y
                    for line in wrapped_cells[c_idx]:
                        self._draw_text(line, cx + pad_x, ty - size, font_key=font_key, size=size, color=fg)
                        ty -= lead
                self.y = ry

            for r_idx, row in enumerate(rows):
                padded = row + [""] * (num_cols - len(row))
                font_key = "F2" if r_idx == 0 else "F1"
                wrapped_cells = [
                    _wrap_text(str(cell), max(12.0, col_w - 2 * pad_x), size, font_key)
                    for cell in padded
                ]
                row_h = max(len(c) for c in wrapped_cells) * lead + 2 * pad_y
                if self.y - row_h < MARGIN_BOTTOM:
                    self._new_page()
                    # Repeat table header on continuation pages for multi-page tables
                    if r_idx > 0:
                        _draw_table_row(header_row, is_header=True, is_even=False)
                _draw_table_row(padded, is_header=(r_idx == 0), is_even=(r_idx % 2 == 0))
            self.y -= 10.0

    def finalize_pages(self) -> list[bytes]:
        if self.commands:
            self.pages.append(self.commands)
        total = len(self.pages)
        streams: list[bytes] = []
        for idx, cmds in enumerate(self.pages, start=1):
            extra: list[str] = []
            # Subtle running header on subsequent pages
            if idx > 1 and self.title:
                short_title = _normalize_pdf_text(self.title)[:70]
                extra.append(
                    f"q 0.86 0.88 0.92 RG 0.5 w {MARGIN_LEFT:.2f} {PAGE_HEIGHT - 40:.2f} m "
                    f"{PAGE_WIDTH - MARGIN_RIGHT:.2f} {PAGE_HEIGHT - 40:.2f} l S Q"
                )
                extra.append(
                    f"BT /F1 8.0 Tf 0.42 0.46 0.54 rg 1 0 0 1 {MARGIN_LEFT:.2f} {PAGE_HEIGHT - 34:.2f} Tm "
                    f"({_pdf_escape(short_title)}) Tj ET"
                )
            # Footer with page numbering
            extra.append(
                f"q 0.86 0.88 0.92 RG 0.5 w {MARGIN_LEFT:.2f} 38.00 m "
                f"{PAGE_WIDTH - MARGIN_RIGHT:.2f} 38.00 l S Q"
            )
            footer_left = "Generated by ASCEN Engine"
            footer_right = f"Page {idx} of {total}"
            extra.append(
                f"BT /F1 8.0 Tf 0.45 0.49 0.56 rg 1 0 0 1 {MARGIN_LEFT:.2f} 25.00 Tm "
                f"({_pdf_escape(footer_left)}) Tj ET"
            )
            right_x = PAGE_WIDTH - MARGIN_RIGHT - _estimate_width(footer_right, 8.0, "F1")
            extra.append(
                f"BT /F1 8.0 Tf 0.45 0.49 0.56 rg 1 0 0 1 {right_x:.2f} 25.00 Tm "
                f"({_pdf_escape(footer_right)}) Tj ET"
            )
            full_stream = "\n".join(cmds + extra).encode("ascii", errors="replace")
            streams.append(full_stream)
        return streams


def _assemble_pdf(page_streams: list[bytes], title: str) -> bytes:
    """Assembles a valid PDF 1.4 binary with FlateDecode streams and exact xref offsets."""
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    # 1: Catalog (placeholder, updated after Pages object ID is known)
    catalog_id = add_obj(b"")
    # 2: Pages (placeholder)
    pages_id = add_obj(b"")
    # 3-6: Standard Type1 fonts (Regular, Bold, Monospace, Italic)
    f1_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    f2_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    f3_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")
    f4_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>")
    # 7: Info metadata
    info_id = add_obj(
        f"<< /Title ({_pdf_escape(title or 'Document')}) /Producer (ASCEN Engine PDF Generator) >>".encode("ascii")
    )

    page_ids: list[int] = []
    for raw_stream in page_streams:
        compressed = zlib.compress(raw_stream, level=6)
        content_body = (
            f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + compressed
            + b"\nendstream"
        )
        content_id = add_obj(content_body)
        page_body = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 {PAGE_WIDTH:.0f} {PAGE_HEIGHT:.0f}] "
            f"/Resources << /Font << /F1 {f1_id} 0 R /F2 {f2_id} 0 R /F3 {f3_id} 0 R /F4 {f4_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        page_ids.append(add_obj(page_body))

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    buf = bytearray()
    buf.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


def build_pdf_bytes(content: str, *, title: str = "", subtitle: str = "") -> tuple[bytes, dict[str, Any]]:
    """Generates a real multi-page PDF document from Markdown or plain text.

    Returns ``(pdf_bytes, metadata)``.
    """
    text = (content or "").strip()
    inferred_title = (title or "").strip()

    blocks = _parse_markdown_blocks(text)
    if not inferred_title and blocks and blocks[0].kind == "h1":
        inferred_title = blocks[0].text
        blocks = blocks[1:]
    if not inferred_title:
        inferred_title = "Document"

    engine = _PdfLayoutEngine(title=inferred_title, subtitle=subtitle)
    engine.render_title_banner()

    if not blocks:
        blocks = [_PdfBlock(kind="p", text=text or "(Empty document)")]

    for blk in blocks:
        engine.render_block(blk)

    streams = engine.finalize_pages()
    pdf_bytes = _assemble_pdf(streams, inferred_title)
    return pdf_bytes, {"page_count": len(streams), "title": inferred_title}

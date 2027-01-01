"""Pure-Python, zero-dependency OOXML PowerPoint (.pptx) generator.

Creates valid 16:9 widescreen PresentationML archives readable by Microsoft
PowerPoint, LibreOffice Impress, Google Slides, and ``python-pptx``.
"""

from __future__ import annotations

import io
import re
import zipfile
from typing import Any
from xml.sax.saxutils import escape as xml_escape

# 16:9 Widescreen slide size in EMUs (13.333 in x 7.5 in)
SLIDE_W = 12192000
SLIDE_H = 6858000

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean(value: Any) -> str:
    return _ILLEGAL_XML_RE.sub("", str(value if value is not None else ""))


def _xml_text(value: Any) -> str:
    return xml_escape(_clean(value))


def _theme_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="ASCEN Theme">
  <a:themeElements>
    <a:clrScheme name="ASCEN">
      <a:dk1><a:srgbClr val="0F172A"/></a:dk1>
      <a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>
      <a:dk2><a:srgbClr val="1E2A68"/></a:dk2>
      <a:lt2><a:srgbClr val="F1F5F9"/></a:lt2>
      <a:accent1><a:srgbClr val="4F46E5"/></a:accent1>
      <a:accent2><a:srgbClr val="3B82F6"/></a:accent2>
      <a:accent3><a:srgbClr val="0EA5E9"/></a:accent3>
      <a:accent4><a:srgbClr val="8B5CF6"/></a:accent4>
      <a:accent5><a:srgbClr val="10B981"/></a:accent5>
      <a:accent6><a:srgbClr val="F59E0B"/></a:accent6>
      <a:hlink><a:srgbClr val="2563EB"/></a:hlink>
      <a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink>
    </a:clrScheme>
    <a:fontScheme name="ASCEN">
      <a:majorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>
      <a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>
    </a:fontScheme>
    <a:fmtScheme name="ASCEN">
      <a:fillStyleLst>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
      </a:fillStyleLst>
      <a:lnStyleLst>
        <a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>
        <a:ln w="19050"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>
        <a:ln w="25400"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>
      </a:lnStyleLst>
      <a:effectStyleLst>
        <a:effectStyle><a:effectLst/></a:effectStyle>
        <a:effectStyle><a:effectLst/></a:effectStyle>
        <a:effectStyle><a:effectLst/></a:effectStyle>
      </a:effectStyleLst>
      <a:bgFillStyleLst>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
        <a:solidFill><a:schemeClr val="phClr"/></a:solidFill>
      </a:bgFillStyleLst>
    </a:fmtScheme>
  </a:themeElements>
</a:theme>"""


def _slide_master_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
             xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
             xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld>
    <p:bg><p:bgRef idx="1001"><a:schemeClr val="lt1"/></p:bgRef></p:bg>
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
    </p:spTree>
  </p:cSld>
  <p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
  <p:sldLayoutIdLst>
    <p:sldLayoutId id="2147483649" r:id="rId1"/>
  </p:sldLayoutIdLst>
  <p:txStyles>
    <p:titleStyle/>
    <p:bodyStyle/>
    <p:otherStyle/>
  </p:txStyles>
</p:sldMaster>"""


def _slide_layout_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
             xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
             xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
             type="blank" preserve="1">
  <p:cSld name="Blank">
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>
    </p:spTree>
  </p:cSld>
  <p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sldLayout>"""


def _rect_shape(
    sp_id: int,
    name: str,
    x: int,
    y: int,
    cx: int,
    cy: int,
    fill_hex: str,
) -> str:
    return (
        f'<p:sp>'
        f'<p:nvSpPr><p:cNvPr id="{sp_id}" name="{xml_escape(name)}"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr>'
        f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        f'<a:solidFill><a:srgbClr val="{fill_hex}"/></a:solidFill>'
        f'<a:ln><a:noFill/></a:ln>'
        f'</p:spPr>'
        f'</p:sp>'
    )


def _textbox_shape(
    sp_id: int,
    name: str,
    x: int,
    y: int,
    cx: int,
    cy: int,
    paragraphs: list[str],
    *,
    font_size_pt: float = 18.0,
    color_hex: str = "1E293B",
    bold: bool = False,
    align: str = "l",
    bullets: bool = False,
    space_after_pt: float = 10.0,
) -> str:
    sz = int(font_size_pt * 100)
    spc_aft = int(space_after_pt * 100)
    b_attr = ' b="1"' if bold else ""
    p_xml_list: list[str] = []
    for raw_p in paragraphs or [""]:
        text = _xml_text(raw_p)
        if bullets and text:
            p_pr = (
                f'<a:pPr algn="{align}" marL="342900" indent="-228600">'
                f'<a:spcAft><a:spcPts val="{spc_aft}"/></a:spcAft>'
                f'<a:buClr><a:srgbClr val="4F46E5"/></a:buClr>'
                f'<a:buChar char="&#x2022;"/>'
                f'</a:pPr>'
            )
        else:
            p_pr = (
                f'<a:pPr algn="{align}">'
                f'<a:spcAft><a:spcPts val="{spc_aft}"/></a:spcAft>'
                f'</a:pPr>'
            )
        p_xml_list.append(
            f"<a:p>{p_pr}"
            f'<a:r><a:rPr lang="en-US" sz="{sz}"{b_attr} dirty="0">'
            f'<a:solidFill><a:srgbClr val="{color_hex}"/></a:solidFill>'
            f'<a:latin typeface="Calibri"/>'
            f"</a:rPr><a:t>{text}</a:t></a:r>"
            f"</a:p>"
        )

    return (
        f'<p:sp>'
        f'<p:nvSpPr><p:cNvPr id="{sp_id}" name="{xml_escape(name)}"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr>'
        f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        f'<a:noFill/><a:ln><a:noFill/></a:ln>'
        f'</p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square" lIns="91440" rIns="91440" tIns="45720" bIns="45720"/>'
        f"<a:lstStyle/>{''.join(p_xml_list)}</p:txBody>"
        f"</p:sp>"
    )


def _build_title_slide_xml(title: str, subtitle: str, slide_num: int, total: int) -> str:
    shapes = [
        _rect_shape(2, "AccentLeft", 0, 0, 180000, SLIDE_H, "4F46E5"),
        _rect_shape(3, "AccentTopRight", 9800000, 0, 2392000, 120000, "38BDF8"),
        _textbox_shape(
            4, "Title", 780000, 1900000, 10600000, 1800000,
            [title or "Presentation"],
            font_size_pt=40, color_hex="FFFFFF", bold=True, space_after_pt=8,
        ),
        _rect_shape(5, "Divider", 780000, 3850000, 1900000, 55000, "818CF8"),
        _textbox_shape(
            6, "Subtitle", 780000, 4120000, 10000000, 1100000,
            [subtitle or "Generated by ASCEN Engine"],
            font_size_pt=20, color_hex="CBD5E1", bold=False, space_after_pt=4,
        ),
        _textbox_shape(
            7, "Footer", 780000, 6220000, 10600000, 350000,
            [f"ASCEN Engine  |  Slide {slide_num} of {total}"],
            font_size_pt=11, color_hex="94A3B8", space_after_pt=0,
        ),
    ]
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld>"
        '<p:bg><p:bgPr><a:solidFill><a:srgbClr val="0F172A"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
        "<p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        + "".join(shapes)
        + "</p:spTree></p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
        "</p:sld>"
    )


def _build_content_slide_xml(
    title: str,
    bullets: list[str],
    subtitle: str,
    slide_num: int,
    total: int,
) -> str:
    clean_bullets = [str(b).strip() for b in bullets if str(b).strip()]
    body_size = 18.0 if len(clean_bullets) <= 6 else (15.5 if len(clean_bullets) <= 9 else 13.5)
    shapes = [
        _rect_shape(2, "HeaderBar", 0, 0, SLIDE_W, 1180000, "1E2A68"),
        _rect_shape(3, "HeaderAccent", 0, 1180000, SLIDE_W, 55000, "4F46E5"),
        _textbox_shape(
            4, "SlideTitle", 680000, 260000, 10800000, 720000,
            [title or f"Slide {slide_num}"],
            font_size_pt=26, color_hex="FFFFFF", bold=True, space_after_pt=0,
        ),
    ]
    next_id = 5
    content_y = 1520000
    if subtitle:
        shapes.append(
            _textbox_shape(
                next_id, "SlideSubtitle", 680000, content_y, 10800000, 440000,
                [subtitle],
                font_size_pt=14, color_hex="475569", bold=True, space_after_pt=4,
            )
        )
        next_id += 1
        content_y += 460000

    shapes.append(
        _textbox_shape(
            next_id, "Body", 720000, content_y, 10750000, SLIDE_H - content_y - 780000,
            clean_bullets or [" "],
            font_size_pt=body_size, color_hex="1E293B", bullets=bool(clean_bullets), space_after_pt=11,
        )
    )
    next_id += 1
    shapes.append(_rect_shape(next_id, "FooterRule", 680000, 6220000, 10832000, 12000, "CBD5E1"))
    next_id += 1
    shapes.append(
        _textbox_shape(
            next_id, "FooterLeft", 680000, 6290000, 6000000, 320000,
            ["ASCEN Engine"],
            font_size_pt=10.5, color_hex="64748B", space_after_pt=0,
        )
    )
    next_id += 1
    shapes.append(
        _textbox_shape(
            next_id, "FooterRight", 9000000, 6290000, 2512000, 320000,
            [f"Slide {slide_num} of {total}"],
            font_size_pt=10.5, color_hex="64748B", align="r", space_after_pt=0,
        )
    )

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld>"
        '<p:bg><p:bgPr><a:solidFill><a:srgbClr val="F8FAFC"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
        "<p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        + "".join(shapes)
        + "</p:spTree></p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
        "</p:sld>"
    )


def _clean_md(text: str) -> str:
    return re.sub(r"\*\*|__|`|\*", "", (text or "").strip())


def _parse_markdown_slides(content: str, fallback_title: str) -> list[dict[str, Any]]:
    raw = (content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return [{"title": fallback_title or "Presentation", "subtitle": "Generated by ASCEN Engine", "bullets": []}]

    # Split on horizontal slide dividers (---) if present, otherwise on headings (# / ##)
    if re.search(r"^\s*---\s*$", raw, re.MULTILINE):
        chunks = [c.strip() for c in re.split(r"^\s*---\s*$", raw, flags=re.MULTILINE) if c.strip()]
    else:
        chunks = [c.strip() for c in re.split(r"(?=^#{1,2}\s+)", raw, flags=re.MULTILINE) if c.strip()]

    slides: list[dict[str, Any]] = []
    for chunk in chunks:
        lines = [ln.strip() for ln in chunk.split("\n") if ln.strip()]
        if not lines:
            continue
        title = fallback_title or "Slide"
        bullets: list[str] = []
        subtitle = ""
        for idx, ln in enumerate(lines):
            if idx == 0 and ln.startswith("#"):
                title = _clean_md(re.sub(r"^#+\s*", "", ln))
            elif ln.startswith(("- ", "* ", "+ ")):
                bullets.append(_clean_md(ln[2:]))
            elif re.match(r"^\d+[.)]\s+", ln):
                bullets.append(_clean_md(re.sub(r"^\d+[.)]\s+", "", ln)))
            elif idx == 1 and not bullets and len(ln) <= 120 and len(lines) > 2:
                subtitle = _clean_md(ln)
            else:
                bullets.append(_clean_md(ln))
        slides.append({"title": title, "subtitle": subtitle, "bullets": bullets})
    return slides or [{"title": fallback_title or "Presentation", "subtitle": "", "bullets": [raw[:300]]}]


def _split_overflowing_slides(slides: list[dict[str, Any]], max_bullets_per_slide: int = 8) -> list[dict[str, Any]]:
    """Splits content slides with too many bullets into clean continuation slides."""
    out: list[dict[str, Any]] = []
    for idx, s in enumerate(slides):
        bullets = list(s.get("bullets") or [])
        if idx == 0 or len(bullets) <= max_bullets_per_slide:
            out.append(s)
            continue
        for chunk_idx in range(0, len(bullets), max_bullets_per_slide):
            part = bullets[chunk_idx : chunk_idx + max_bullets_per_slide]
            title = s["title"] if chunk_idx == 0 else f"{s['title']} (cont.)"
            out.append(
                {
                    "title": title,
                    "subtitle": s.get("subtitle", "") if chunk_idx == 0 else "",
                    "bullets": part,
                }
            )
    return out


def build_pptx_bytes(
    *,
    slides: list[dict[str, Any]] | None = None,
    content: str = "",
    title: str = "Presentation",
    subtitle: str = "",
) -> tuple[bytes, dict[str, Any]]:
    """Generates a valid 16:9 widescreen OOXML ``.pptx`` presentation."""
    if slides:
        norm_slides: list[dict[str, Any]] = []
        for s in slides:
            if not isinstance(s, dict):
                continue
            bullets_raw = s.get("bullets") or s.get("points") or s.get("body") or []
            if isinstance(bullets_raw, str):
                bullets_raw = [ln.strip(" -*+") for ln in bullets_raw.splitlines() if ln.strip()]
            bullets_list = [_clean_md(str(b)) for b in bullets_raw if str(b).strip()]
            # Include compact table rows or code snippet lines cleanly when supplied on a slide
            table_rows = s.get("table")
            if isinstance(table_rows, list):
                for tr in table_rows[:12]:
                    if isinstance(tr, (list, tuple)):
                        bullets_list.append(" | ".join(_clean_md(str(c)) for c in tr))
            code_block = s.get("code")
            if isinstance(code_block, str) and code_block.strip():
                for cl in code_block.strip().splitlines()[:8]:
                    bullets_list.append(cl)
            norm_slides.append(
                {
                    "title": str(s.get("title") or title or "Slide").strip(),
                    "subtitle": str(s.get("subtitle") or "").strip(),
                    "bullets": bullets_list,
                }
            )
    else:
        norm_slides = _parse_markdown_slides(content, fallback_title=title)

    if not norm_slides:
        norm_slides = [{"title": title or "Presentation", "subtitle": subtitle, "bullets": []}]

    # Ensure first slide works cleanly as a title slide
    first = norm_slides[0]
    if subtitle and not first.get("subtitle"):
        first["subtitle"] = subtitle
    if len(norm_slides) == 1 and first.get("bullets"):
        norm_slides.insert(
            0,
            {
                "title": title or first["title"],
                "subtitle": subtitle or "Overview Presentation",
                "bullets": [],
            },
        )

    norm_slides = _split_overflowing_slides(norm_slides, max_bullets_per_slide=8)
    total = len(norm_slides)

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>',
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>',
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>',
        '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    for i in range(1, total + 1):
        content_types.append(
            f'<Override PartName="/ppt/slides/slide{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )

    sld_id_lst = "".join(
        f'<p:sldId id="{255 + i}" r:id="rId{i + 2}"/>'
        for i in range(1, total + 1)
    )
    presentation_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f"<p:sldIdLst>{sld_id_lst}</p:sldIdLst>"
        f'<p:sldSz cx="{SLIDE_W}" cy="{SLIDE_H}"/>'
        '<p:notesSz cx="6858000" cy="9144000"/>'
        "</p:presentation>"
    )

    pres_rels_items = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>',
    ]
    for i in range(1, total + 1):
        pres_rels_items.append(
            f'<Relationship Id="rId{i + 2}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            f'Target="slides/slide{i}.xml"/>'
        )
    pres_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(pres_rels_items)
        + "</Relationships>"
    )

    master_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>'
        "</Relationships>"
    )
    layout_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
        "</Relationships>"
    )
    slide_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        "</Relationships>"
    )

    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{_xml_text(title or first['title'])}</dc:title>"
        "<dc:creator>ASCEN Engine</dc:creator>"
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>ASCEN Engine</Application>"
        f"<Slides>{total}</Slides>"
        "</Properties>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types).encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("docProps/core.xml", core_xml.encode("utf-8"))
        zf.writestr("docProps/app.xml", app_xml.encode("utf-8"))
        zf.writestr("ppt/presentation.xml", presentation_xml.encode("utf-8"))
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels.encode("utf-8"))
        zf.writestr("ppt/theme/theme1.xml", _theme_xml().encode("utf-8"))
        zf.writestr("ppt/slideMasters/slideMaster1.xml", _slide_master_xml().encode("utf-8"))
        zf.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", master_rels.encode("utf-8"))
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", _slide_layout_xml().encode("utf-8"))
        zf.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", layout_rels.encode("utf-8"))
        for idx, s in enumerate(norm_slides, start=1):
            if idx == 1:
                xml_body = _build_title_slide_xml(
                    s["title"], s.get("subtitle") or subtitle or "Presentation Overview", idx, total
                )
            else:
                xml_body = _build_content_slide_xml(
                    s["title"], s.get("bullets") or [], s.get("subtitle") or "", idx, total
                )
            zf.writestr(f"ppt/slides/slide{idx}.xml", xml_body.encode("utf-8"))
            zf.writestr(f"ppt/slides/_rels/slide{idx}.xml.rels", slide_rels.encode("utf-8"))

    return buf.getvalue(), {
        "slide_count": total,
        "title": title or first["title"],
    }
